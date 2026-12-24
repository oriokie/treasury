"""Register a church in the control database.

    manage.py church_add kws "Kilimani SDA Church" --db-name treasury_kws \
        --host kws.example.org --host kws.oriokie.com --media-dir .

The church's database must already exist (creating databases is part of the
platform console, phase 6). Add --migrate to build the schema in it.

The church gets a licence with every module and no end date (how KWS runs),
unless --trial <plan> starts a trial of a plan instead.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from tenants import context, licensing, lookup
from tenants.models import Church, ChurchDomain, Plan


class Command(BaseCommand):
    help = "Register a church and the addresses it answers on."

    def add_arguments(self, parser):
        parser.add_argument("code")
        parser.add_argument("name")
        parser.add_argument("--db-name", required=True)
        parser.add_argument("--db-user", default="")
        parser.add_argument("--db-password", default="")
        parser.add_argument("--db-host", default="")
        parser.add_argument("--db-port", default="")
        parser.add_argument("--host", action="append", default=[],
                            help="An address the church answers on (repeat for aliases).")
        parser.add_argument("--media-dir", default="")
        parser.add_argument("--migrate", action="store_true")
        parser.add_argument("--trial", metavar="PLAN", default="",
                            help="Start a trial of this plan instead of an "
                                 "every-module licence with no end date.")

    def handle(self, code, name, **o):
        if not o["host"]:
            raise CommandError("Give at least one --host.")
        plan = None
        if o["trial"]:
            plan = Plan.objects.using("control").filter(code=o["trial"]).first()
            if plan is None:
                raise CommandError(f"No plan '{o['trial']}'.")
        church = Church(code=code, name=name, db_name=o["db_name"],
                        db_user=o["db_user"], db_password=o["db_password"],
                        db_host=o["db_host"], db_port=o["db_port"],
                        media_dir=o["media_dir"])
        try:
            church.full_clean()
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        with transaction.atomic(using="control"):
            church.save(using="control")
            for i, host in enumerate(o["host"]):
                ChurchDomain(church=church, host=host,
                             is_primary=(i == 0)).save(using="control")
            if plan is not None:
                licensing.start_trial(church, plan, by="church_add",
                                      reason=f"New church: trial of {plan.name}.")
            else:
                licensing.ensure_licence(church, by="church_add")
        lookup.clear()
        licensing.clear()
        self.stdout.write(f"Registered {church}.")
        if o["migrate"]:
            with context.use(church):
                call_command("migrate", interactive=False)
