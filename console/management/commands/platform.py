"""Platform console tasks from the command line.

    manage.py platform staff-add edwin --name "Edwin Orioki" --email ... --owner
    manage.py platform staff-password edwin
    manage.py platform migrate-all [--church kws]     # a release: one church at a time
    manage.py platform usage                          # refresh every church's figures
    manage.py platform health [--alert]
    manage.py platform provision-pending              # churches waiting to be set up
    manage.py platform restore-test [--church kws] [--alert]   # monthly, from cron
    manage.py platform offsite-copy [--alert]          # nightly, after the backups
"""
import getpass

from django.core.management.base import BaseCommand, CommandError

from tenants import context


class Command(BaseCommand):
    help = "Platform console tasks: staff, releases, usage, health."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="cmd", required=True)
        p = sub.add_parser("staff-add")
        p.add_argument("username")
        p.add_argument("--name", default="")
        p.add_argument("--email", default="")
        p.add_argument("--owner", action="store_true")
        p.add_argument("--password", default="", help="Asked for when left out.")
        p = sub.add_parser("staff-password")
        p.add_argument("username")
        p.add_argument("--password", default="")
        p = sub.add_parser("migrate-all")
        p.add_argument("--church", action="append", default=[])
        sub.add_parser("usage")
        p = sub.add_parser("health")
        p.add_argument("--alert", action="store_true")
        sub.add_parser("provision-pending")
        p = sub.add_parser("same-server", help="Used by deploy/setup_same_server.sh: every "
                           "church on this server, under one domain.")
        p.add_argument("--domain", required=True)
        p.add_argument("--db-prefix", required=True)
        p.add_argument("--cpanel-user", default="")
        p.add_argument("--server-ip", default="")
        p = sub.add_parser("restore-test", help="Load one church's newest backup into "
                           "the scratch database and check it against the live books.")
        p.add_argument("--church", default="", help="A church's code (default: one at random).")
        p.add_argument("--alert", action="store_true",
                       help="Email the alert address if the test fails.")
        p = sub.add_parser("offsite-copy", help="Send the newest backup of every church "
                           "and of the list of churches to the off-server destination.")
        p.add_argument("--alert", action="store_true",
                       help="Email the alert address if the copy goes wrong.")
        p = sub.add_parser("build-template", help="Build the ready-built empty church "
                           "database from an empty database you created, so the first "
                           "new church is set up in seconds too.")
        p.add_argument("--db-name", required=True)
        p.add_argument("--db-user", default="")
        p.add_argument("--db-password", default="")
        p.add_argument("--db-host", default="")

    def handle(self, *args, **o):
        if not context.multi_church():
            raise CommandError("Multi-church mode is off.")
        getattr(self, "do_" + o["cmd"].replace("-", "_"))(o)

    def _password(self, o):
        password = o.get("password") or getpass.getpass("Password: ")
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError
        try:
            validate_password(password)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        return password

    def do_staff_add(self, o):
        from console.models import StaffUser
        if StaffUser.objects.using("control").filter(username=o["username"]).exists():
            raise CommandError("That username exists.")
        s = StaffUser(username=o["username"], full_name=o["name"] or o["username"],
                      email=o["email"], is_owner=o["owner"])
        s.set_password(self._password(o))
        s.save(using="control")
        from console.auth import audit
        audit("command line", "staff.added", None, s.username)
        self.stdout.write(f"Added {s.username}{' (owner)' if s.is_owner else ''}.")

    def do_staff_password(self, o):
        from console.models import StaffUser
        s = StaffUser.objects.using("control").filter(username=o["username"]).first()
        if s is None:
            raise CommandError("No such staff member.")
        s.set_password(self._password(o))
        s.session_epoch += 1
        s.locked_until, s.failed_logins = None, 0
        s.save(using="control")
        self.stdout.write("Password set; signed out everywhere.")

    def do_migrate_all(self, o):
        from console import ops
        good, bad = ops.migrate_all(by="command line", only=o["church"] or None)
        self.stdout.write(f"Updated: {', '.join(good) or 'none'}.")
        if bad:
            self.stdout.write(f"FAILED (held read-only): {', '.join(bad)}.")
            raise CommandError(f"{len(bad)} church(es) failed: see the console's Releases page.")

    def do_usage(self, o):
        from console import ops
        for u in ops.measure_all():
            self.stdout.write(f"{u.church.code}: {u.office_users} users, {u.members} members, "
                              f"{u.transactions_month} gifts this month"
                              + ("" if u.reachable else f" — {u.error}"))

    def do_health(self, o):
        from console import ops
        checks = ops.alert_if_unhealthy(force=True) if o["alert"] else ops.health()
        for c in checks:
            self.stdout.write(f"{'ok ' if c['ok'] else 'BAD'} {c['name']}: {c['detail']}")

    def do_restore_test(self, o):
        from console import restore_test
        try:
            church = restore_test.pick_church(o["church"] or None)
        except restore_test.RestoreTestError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"Test-restoring {church.code}'s newest backup...")
        result = restore_test.run(church)
        restore_test.record(result)
        if o["alert"] and not result.ok:
            from console import ops
            ops.alert_if_unhealthy(force=True)
        self.stdout.write(result.summary())
        if not result.ok:
            raise CommandError("The test restore failed.")

    def do_offsite_copy(self, o):
        from console import offsite_copy
        ok, detail = offsite_copy.run()
        if o["alert"] and not ok:
            from console import ops
            ops.alert_if_unhealthy(force=True)
        self.stdout.write(detail)
        if not ok:
            raise CommandError("The off-server copy went wrong.")

    def do_build_template(self, o):
        from django.core.management import call_command
        from console import schema_template
        from tenants.models import Church
        scratch = Church(code="template", name="template", db_name=o["db_name"],
                         db_user=o["db_user"], db_password=o["db_password"],
                         db_host=o["db_host"])
        with context.use(scratch):
            from django.db import connection
            with connection.cursor() as cur:
                tables = connection.introspection.table_names(cur)
            if tables and "django_migrations" not in tables:
                raise CommandError("That database has tables that aren't Treasury's.")
            from django.contrib.auth.models import User
            if "auth_user" in tables and User.objects.exists():
                raise CommandError("That database has users in it: give an empty one.")
            call_command("migrate", interactive=False, verbosity=0)
            if not schema_template.capture_current(self.stdout.write):
                raise CommandError("Could not save it.")
        self.stdout.write(f"Saved in {schema_template.folder()}. You can delete the "
                          f"scratch database now.")

    def do_same_server(self, o):
        from console import onboarding, provision
        from console.auth import audit
        from console.models import PlatformSettings
        ps = PlatformSettings.get()
        domain = o["domain"].strip().lower()
        if ps.product_domain and ps.product_domain.lower() != domain:
            raise CommandError(f"The console's Settings say churches are under "
                               f"{ps.product_domain}, not {domain}. Change it there first.")
        ps.product_domain, ps.db_prefix = domain, o["db_prefix"]
        ps.provision_backend = ps.BACKEND_SERVER
        ps.cpanel_user = o["cpanel_user"] or ps.cpanel_user
        try:
            ps.server_ip = onboarding.clean_ip(o["server_ip"]) or ps.server_ip
            name = provision.create_server_database(ps, "connection_test")
            provision.drop_server_database(ps, name)
        except (ValueError, provision.ProvisionError) as exc:
            raise CommandError(str(exc)) from exc
        ps.save(using="control")
        audit("command line", "platform.settings", None, "Churches on this server.")
        self.stdout.write(f"Treasury can create church databases ({ps.db_prefix}…).")

    def do_provision_pending(self, o):
        from console import provision
        self.stdout.write(f"{provision.run_pending(limit=20)} church(es) set up.")
