"""The new-church wizard and what follows it: DNS, the web server helper, the
address check, the first backup and the treasurer's email."""
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, SimpleTestCase, override_settings
from django.utils import timezone

from console import onboarding, provision
from console.models import AuditEntry, PlatformSettings, ProvisionJob, SetupStep
from console.tests import PLATFORM, PlatformCase, make_staff, staff_client
from tenants import context
from tenants.models import Church


class WizardCase(PlatformCase):
    def step(self, job, key):
        return job.steps.using("control").get(key=key)

    def states(self, job):
        return {s.key: s.state for s in job.steps.using("control").all()}

    def save(self, **kw):
        ps = PlatformSettings.get()
        for k, v in kw.items():
            setattr(ps, k, v)
        ps.save(using="control")
        return ps

    def helper_runs(self):
        os.makedirs(self.queue, exist_ok=True)
        Path(self.queue, "alive").touch()


class WizardTests(WizardCase):
    def check(self, step, **data):
        return self.console.post("/console/churches/new/check/",
                                 dict(data, step=step)).json()["errors"]

    def test_each_step_reports_only_its_own_problems(self):
        self.assertEqual(self.check("church", church_name="Grace", code="grace"), {})
        self.assertEqual(set(self.check("church", code="admin")), {"church_name", "code"})
        self.assertIn("reserved", self.check("church", church_name="X", code="new")["code"])
        self.assertEqual(set(self.check("licence", licence="trial")), {"plan"})
        self.assertEqual(set(self.check("treasurer", treasurer_email="nope")),
                         {"treasurer_name", "treasurer_email"})
        self.assertEqual(self.console.post("/console/churches/new/check/",
                                           {"step": "other"}).status_code, 404)

    def test_the_page_names_every_plan_and_says_what_is_automatic(self):
        r = self.console.get("/console/churches/new/")
        self.assertContains(r, "30-day trial of Standard")
        self.assertContains(r, "You add it in Cloudflare")
        self.assertNotContains(r, 'data-step="database"')
        self.save(provision_backend="manual")
        self.assertContains(self.console.get("/console/churches/new/"),
                            'data-step="database"')

    def test_signed_out_people_cannot_check_or_act(self):
        for url in ("/console/churches/new/check/", "/console/jobs/1/email/link/"):
            self.assertEqual(Client(HTTP_HOST=PLATFORM).post(url).status_code, 302)


class DatabaseByHandTests(WizardCase):
    """A name typed by hand must never point a new church at someone's books."""

    def setUp(self):
        super().setUp()
        self.ps = self.save(provision_backend="manual")
        self.path = os.path.join(self.tmp, f"{self._testMethodName}.sqlite3")
        sqlite3.connect(self.path).close()
        open(self.path, "a").close()

    def post(self, name):
        return self.console.post("/console/churches/new/", {
            "church_name": "Hope", "code": "hope", "licence": "open", "db_name": name,
            "treasurer_name": "Y", "treasurer_email": "y@example.org"})

    def refused(self, name, why):
        self.assertContains(self.post(name), why)
        self.assertFalse(ProvisionJob.objects.using("control").exists())

    def test_an_empty_database_is_used(self):
        self.assertEqual(self.post(self.path).status_code, 302)
        job = ProvisionJob.objects.using("control").get()
        self.assertEqual(job.status, job.DONE, job.log)
        self.assertTrue(job.db_checked)

    def test_a_database_with_tables_is_refused(self):
        conn = sqlite3.connect(self.path)
        conn.execute("create table giving (id integer)")
        conn.commit()
        conn.close()
        self.refused(self.path, "already has 1 table")

    def test_another_churchs_database_is_refused(self):
        Church(code="kws", name="Kilimani", db_name=self.path).save(using="control")
        self.refused(self.path.upper(), "is the database of Kilimani")

    def test_the_platforms_own_database_is_refused(self):
        from django.db import connections
        name = str(connections.settings["control"]["NAME"])
        self.refused(name, "own databases")

    def test_a_missing_database_is_refused(self):
        self.refused(self.path + "-no", "no database with that name")

    def test_the_job_checks_again_before_building(self):
        """The database can gain tables between the form and the build."""
        conn = sqlite3.connect(self.path)
        conn.execute("create table giving (id integer)")
        conn.commit()
        conn.close()
        job = ProvisionJob.objects.using("control").create(
            code="hope", church_name="Hope", host="hope.example.test", licence="open",
            treasurer_name="Y", treasurer_email="y@example.org", db_name=self.path)
        self._run_now(job)
        job.refresh_from_db(using="control")
        self.assertEqual(job.status, job.FAILED)
        self.assertIn("already has 1 table", job.error)
        self.assertFalse(Church.objects.using("control").filter(code="hope").exists())

    def test_a_failed_set_up_can_be_retried_in_the_same_database(self):
        with mock.patch("console.seed.starter_data", side_effect=RuntimeError("disk full")):
            self.post(self.path)
        job = ProvisionJob.objects.using("control").get()
        self.assertEqual(job.status, job.FAILED)
        self.console.post(f"/console/jobs/{job.pk}/")
        job.refresh_from_db(using="control")
        self.assertEqual(job.status, job.DONE, job.log)


    def test_a_training_copy_uses_an_empty_database_only(self):
        self.save(provision_backend="sqlite")
        church, _ = self.new_church()
        self.save(provision_backend="manual")
        url = f"/console/churches/{church.code}/do/training_create/"
        r = self.console.post(url, {"not_in_licence": "1", "db_name": church.db_name},
                              follow=True)
        self.assertContains(r, "is the database of Grace SDA Church")
        self.console.post(url, {"not_in_licence": "1", "db_name": self.path})
        copy = Church.objects.using("control").get(code="training-grace")
        self.assertEqual((copy.db_name, copy.status), (self.path, Church.ACTIVE))


class OpeningTests(WizardCase):
    def test_the_email_waits_for_the_address(self):
        mail.outbox = []
        self.probe.return_value = (False, "No DNS record yet.")
        church, job = self.new_church()
        self.assertEqual(self.states(job), {
            "dns": "todo", "web": "todo", "live": "waiting", "backup": "done",
            "email": "waiting", "login": "waiting"})
        self.assertEqual(mail.outbox, [])
        r = self.console.get(f"/console/jobs/{job.pk}/")
        self.assertContains(r, "add_church_site.sh grace example.test")
        self.assertContains(r, "No DNS record yet.")
        self.assertContains(self.console.get("/console/"), "1 new church not open yet")
        r = self.console.post(f"/console/jobs/{job.pk}/live/check/", follow=True)
        self.assertContains(r, "No DNS record yet.")
        # run_jobs finds it open, and emails once
        self.probe.return_value = (True, "It opens.")
        onboarding.tick()
        onboarding.tick()
        self.assertEqual([m.to for m in mail.outbox], [["mary@grace.example"]])
        self.assertEqual(self.states(job), {
            "dns": "done", "web": "done", "live": "done", "backup": "done",
            "email": "done", "login": "waiting"})
        self.assertNotContains(self.console.get("/console/"), "not open yet")
        self.assertContains(self.console.get(f"/console/jobs/{job.pk}/"), "is open")
        with context.use(church):
            User.objects.update(last_login=timezone.now())
        onboarding.tick()
        self.assertEqual(self.step(job, "login").state, "done")

    def test_a_failed_email_can_be_sent_again(self):
        with mock.patch.object(provision, "send_setup_email", return_value=False):
            _, job = self.new_church()
        self.assertEqual(self.step(job, "email").state, "failed")
        mail.outbox = []
        self.console.post(f"/console/jobs/{job.pk}/email/retry/")
        self.assertEqual(self.step(job, "email").state, "done")
        self.assertEqual(len(mail.outbox), 1)

    def test_the_link_is_for_owners_audited_and_ends_with_the_first_sign_in(self):
        church, job = self.new_church()
        url = f"/console/jobs/{job.pk}/email/link/"
        helper = staff_client(make_staff("helper", owner=False))
        self.assertContains(helper.post(url, follow=True), "Only an owner")
        self.assertContains(self.console.post(url), "https://grace.example.test/")
        self.assertTrue(AuditEntry.objects.using("control").filter(
            action="church.setup_link_shown", church=church).exists())
        with context.use(church):
            User.objects.update(last_login=timezone.now())
        self.assertContains(self.console.post(url, follow=True), "signed in already")

    def test_a_closed_church_is_left_alone(self):
        self.probe.return_value = (False, "no")
        church, job = self.new_church()
        church.status = Church.SUSPENDED
        church.save(using="control")
        self.probe.reset_mock()
        onboarding.tick()
        self.probe.assert_not_called()

    def test_a_step_cut_off_by_a_restart_can_be_retried(self):
        _, job = self.new_church()
        SetupStep.objects.using("control").filter(job=job, key="backup").update(
            state="running", updated_at=timezone.now() - onboarding.STUCK * 2)
        onboarding.advance(job)
        self.assertEqual(self.step(job, "backup").state, "failed")
        self.console.post(f"/console/jobs/{job.pk}/backup/retry/")
        self.assertEqual(self.step(job, "backup").state, "done")

    def test_the_helper_is_asked_and_its_answer_is_read(self):
        self.probe.return_value = (False, "not yet")
        self.helper_runs()
        _, job = self.new_church()
        web = self.step(job, "web")
        self.assertEqual(web.state, "waiting")
        request = Path(self.queue, f"{web.pk}.req")
        self.assertEqual(request.read_text(), "grace.example.test\n")
        request.unlink()
        Path(self.queue, f"{web.pk}.err").write_text("grace is another website.\n")
        r = self.console.get(f"/console/jobs/{job.pk}/")
        self.assertContains(r, "another website")
        self.assertEqual(self.step(job, "web").state, "failed")
        self.console.post(f"/console/jobs/{job.pk}/web/retry/")
        self.assertTrue(request.exists())
        Path(self.queue, f"{web.pk}.ok").write_text("Done\n")
        onboarding.tick()
        self.assertEqual(self.step(job, "web").state, "done")

    def test_a_stopped_helper_falls_back_to_the_command(self):
        self.probe.return_value = (False, "not yet")
        self.helper_runs()
        _, job = self.new_church()
        old = time.time() - 3600
        os.utime(Path(self.queue, "alive"), (old, old))
        onboarding.tick()
        self.assertEqual(self.step(job, "web").state, "todo")

    def test_health_names_the_church_to_the_console_only_by_its_token(self):
        church, _ = self.new_church()
        r = self.church_client(church).get("/healthz/")
        self.assertEqual(r["X-Treasury-Site"], onboarding.site_token("grace"))
        self.assertNotEqual(onboarding.site_token("grace"), onboarding.site_token("hope"))


class CloudflareTests(WizardCase):
    def setUp(self):
        super().setUp()
        self.ps = self.save(cloudflare_token="tok", server_ip="203.0.113.10")
        self.records, self.calls = [], []
        test = self

        def call(api, method, path, body=None, **params):
            test.calls.append((method, path, body))
            if path == "/zones":
                return [{"id": "z1", "name": "example.test"}] \
                    if params["name"] == "example.test" else []
            return test.records if method == "GET" else {}
        patcher = mock.patch.object(onboarding.Cloudflare, "call", call)
        patcher.start()
        self.addCleanup(patcher.stop)

    def posts(self):
        return [c for c in self.calls if c[0] != "GET"]

    def test_the_record_is_added(self):
        _, job = self.new_church()
        self.assertEqual(self.step(job, "dns").state, "done")
        (_, path, body), = self.posts()
        self.assertEqual(path, "/zones/z1/dns_records")
        self.assertEqual((body["type"], body["name"], body["content"], body["proxied"]),
                         ("A", "grace.example.test", "203.0.113.10", True))

    def test_a_record_that_is_there_is_never_changed(self):
        self.records = [{"type": "A", "name": "grace.example.test", "content": "198.51.100.1"}]
        self.probe.return_value = (False, "no")
        _, job = self.new_church()
        step = self.step(job, "dns")
        self.assertEqual(step.state, "failed")
        self.assertIn("198.51.100.1", step.note)
        self.records[0]["content"] = "203.0.113.10"
        self.console.post(f"/console/jobs/{job.pk}/dns/retry/")
        self.assertEqual(self.step(job, "dns").state, "done")
        self.assertEqual(self.posts(), [])

    def test_settings_keep_the_token_hidden_and_test_the_connection(self):
        r = self.console.get("/console/settings/")
        self.assertNotContains(r, 'value="tok"')
        self.assertContains(self.console.post("/console/settings/", {"action": "test"}),
                            "can see example.test")
        r = self.console.post("/console/settings/", {"server_ip": "not-an-ip"}, follow=True)
        self.assertContains(r, "Nothing was saved")
        self.console.post("/console/settings/", {"server_ip": "203.0.113.11",
                                                 "cloudflare_token": ""})
        ps = PlatformSettings.get()
        self.assertEqual((ps.server_ip, ps.cloudflare_token), ("203.0.113.11", "tok"))


class SameServerTests(WizardCase):
    """Every church on the console's own server, set up with nothing by hand."""

    def setUp(self):
        super().setUp()
        self.ps = self.save(provision_backend="server", db_prefix="acct_ch8001_",
                            cpanel_user="acct")
        self.sql = self._patch(provision, "_server_sql")

    def ran(self):
        return [c.args[0] for c in self.sql.call_args_list]

    def test_a_database_is_made_under_the_prefix_and_cleared_after_a_failure(self):
        job = ProvisionJob(code="hope-hill", church_name="Hope", host="hope.example.test")
        lines = []
        db = provision.create_database(self.ps, job, lines.append)
        self.assertEqual(db["name"], "acct_ch8001_hope_hill")
        self.assertEqual(db["user"], "")
        job.log = "10:00:00 " + lines[0]
        self.assertEqual(provision.leftover_database(self.ps, job)["name"], db["name"])
        provision.discard_database(self.ps, db, lines.append)
        self.assertEqual(self.ran(), [
            "CREATE DATABASE `acct_ch8001_hope_hill` CHARACTER SET utf8mb4",
            "DROP DATABASE `acct_ch8001_hope_hill`"])
        job.log += "\n10:00:01 " + lines[1]
        self.assertIsNone(provision.leftover_database(self.ps, job))

    def test_only_databases_under_the_prefix_can_be_deleted(self):
        for name in ("acct_kws", "acct_ch8000_hope", "acct_ch8001_", "acct_ch8001_x`; drop"):
            with self.assertRaises(provision.ProvisionError):
                provision.drop_server_database(self.ps, name)
        kws = Church(code="kws", name="Kilimani", db_name="acct_kws")
        with self.assertRaisesMessage(provision.ProvisionError, "didn't create"):
            provision.drop_database(self.ps, kws)
        self.ps.db_prefix = ""
        with self.assertRaises(provision.ProvisionError):
            provision.create_server_database(self.ps, "hope")
        self.assertEqual(self.ran(), [])

    def test_the_wizard_has_nothing_left_to_do_by_hand(self):
        self.resolves.return_value = True           # one record named *
        self.helper_runs()
        self.save(last_jobs_run=timezone.now())
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend"):
            r = self.console.get("/console/churches/new/")
        self.assertContains(r, "Everything is automatic")
        self.assertNotContains(r, "Needs you")
        self.assertNotContains(r, "setup_same_server.sh")

    def test_one_dns_record_covers_every_church(self):
        self.resolves.return_value = True
        self.save(provision_backend="sqlite")
        self.probe.return_value = (False, "not yet")
        _, job = self.new_church()
        step = self.step(job, "dns")
        self.assertEqual(step.state, "done")
        self.assertIn("every address under example.test", step.note)

    def test_the_command_saves_the_settings_once_it_works(self):
        from django.core.management import CommandError, call_command
        args = dict(domain="example.test", db_prefix="acct_ch9_", server_ip="203.0.113.10")
        self.sql.side_effect = provision.ProvisionError("Treasury may not create databases")
        with self.assertRaisesMessage(CommandError, "may not create"):
            call_command("platform", "same-server", **args)
        self.assertEqual(PlatformSettings.get().db_prefix, "acct_ch8001_")
        self.sql.side_effect = None
        call_command("platform", "same-server", **args)
        ps = PlatformSettings.get()
        self.assertEqual((ps.db_prefix, ps.server_ip, ps.provision_backend),
                         ("acct_ch9_", "203.0.113.10", "server"))
        with self.assertRaisesMessage(CommandError, "not other.test"):
            call_command("platform", "same-server", **dict(args, domain="other.test"))


class CpanelSubdomainTests(WizardCase):
    def test_a_subdomain_that_exists_is_left_alone(self):
        ps = self.save(cpanel_host="h", cpanel_user="acct", cpanel_token="t")
        made = []

        def call(api, module, function, **params):
            if function == "list_domains":
                return {"main_domain": "example.test", "sub_domains": ["kws.example.test"]}
            made.append(params)
        with mock.patch.object(provision.CpanelAPI, "call", call):
            self.assertIn("already", onboarding.create_subdomain(ps, "kws.example.test"))
            self.assertEqual(made, [])
            onboarding.create_subdomain(ps, "hope.example.test")
        self.assertEqual(made, [{"domain": "hope", "rootdomain": "example.test",
                                 "dir": "public_html/hope"}])


class ServerScriptTests(SimpleTestCase):
    """The root scripts, run against stand-ins for the server's commands."""

    SCRIPT = Path(settings.BASE_DIR) / "deploy" / "add_church_site.sh"
    HELPER = Path(settings.BASE_DIR) / "deploy" / "site_helper.sh"

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory(prefix="site-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.home = self.dir / "home"
        self.log = self.dir / "log"
        self.fake("id", "echo 0")
        self.fake("getent", f"echo acct:x:1:1::{self.home}:/bin/bash")
        self.fake("runuser", 'shift 3; exec "$@"')
        if sys.platform == "darwin":
            # macOS lacks these Linux utilities. The test runs one helper
            # at a time with its own subprocess timeout and private queue.
            self.fake("flock")
            self.fake("timeout", 'shift; exec "$@"')
        for name in ("systemctl", "curl"):
            self.fake(name)
        self.fake("httpd")
        # cPanel's own scripts are called by full path: point them at a stand-in
        text = self.SCRIPT.read_text().replace("/usr/local/cpanel/", f"{self.dir}/cpanel/")
        self.script = self.dir / "add_church_site.sh"
        # Let the fake background AutoSSL logger finish before temp cleanup.
        self.script.write_text(text + "\nwait\n")
        for name in ("scripts/ensure_vhost_includes", "scripts/rebuildhttpdconf",
                     "scripts/restartsrv_httpd", "scripts/ea-nginx",
                     "bin/autossl_check", "bin/uapi"):
            path = self.dir / "cpanel" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'#!/bin/bash\necho "{path.name} $*" >> {self.log}\n')
            path.chmod(0o755)

    def fake(self, name, body="true"):
        path = self.bin / name
        path.write_text(f'#!/bin/bash\necho "{name} $*" >> {self.log}\n{body}\n')
        path.chmod(0o755)

    def env(self):
        return dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin",
                    TREASURY_USERDATA=str(self.dir / "userdata"),
                    TREASURY_LOCK_DIR=str(self.dir))

    def run_script(self, sub, port="8001"):
        return subprocess.run(["bash", str(self.script), sub, "example.test", "acct", port],
                              env=self.env(), capture_output=True, text=True, timeout=30)

    def conf(self, sub, kind="ssl", name="treasury.conf"):
        return self.dir / "userdata" / kind / "2_4" / "acct" / f"{sub}.example.test" / name

    def test_a_new_address_is_added_with_a_graceful_reload(self):
        r = self.run_script("hope")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("http://127.0.0.1:8001/", self.conf("hope").read_text())
        self.assertTrue(self.conf("hope", "std").exists())
        log = self.log.read_text()
        self.assertIn("restartsrv_httpd --graceful\n", log)
        # on cPanel, "systemctl reload httpd" is a full restart of every site
        self.assertNotRegex(log, r"systemctl \w+ httpd")
        self.assertNotIn("ensure_vhost_includes", log)
        self.assertLess(log.index("httpd -t"), log.index("restartsrv_httpd"))
        self.assertEqual(self.run_script("hope").returncode, 0)     # safe to run again

    def test_an_address_of_the_live_site_is_refused(self):
        live = self.conf("kws", name="by-hand.conf")
        live.parent.mkdir(parents=True)
        live.write_text("ProxyPass /.well-known !\nProxyPass / http://127.0.0.1:8000/\n")
        r = self.run_script("kws")
        self.assertEqual(r.returncode, 3)
        self.assertIn("already goes to http://127.0.0.1:8000/", r.stderr)
        self.assertFalse(self.conf("kws").exists())
        self.assertNotRegex(self.log.read_text(), "systemctl|restartsrv")

    def test_another_website_is_refused(self):
        page = self.home / "public_html" / "blog" / "index.php"
        page.parent.mkdir(parents=True)
        page.touch()
        r = self.run_script("blog")
        self.assertEqual(r.returncode, 3)
        self.assertIn("another website", r.stderr)

    def test_a_bad_apache_file_is_taken_out_and_not_loaded(self):
        self.fake("httpd", "echo broken >&2; exit 1")
        r = self.run_script("hope")
        self.assertEqual(r.returncode, 4)
        self.assertFalse(self.conf("hope").exists())
        self.assertNotRegex(self.log.read_text(), "systemctl|restartsrv")

    def helper(self, requests):
        queue = self.dir / "queue"
        queue.mkdir(exist_ok=True)
        for pk, text in requests.items():
            (queue / f"{pk}.req").write_text(text)
        config = self.dir / "config"
        config.write_text(f"QUEUE={queue}\nAPP_USER=app\nCPANEL_USER=acct\n"
                          f"ROOT_DOMAIN=example.test\nPORT=8001\n")
        # the helper sets its own PATH: put the stand-ins in front of it
        copy = self.dir / "site_helper.sh"
        copy.write_text(self.HELPER.read_text().replace("PATH=/usr/sbin", f"PATH={self.bin}:/usr/sbin"))
        r = subprocess.run(["bash", str(copy), str(config)], env=self.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return queue

    def test_the_helper_answers_each_request(self):
        queue = self.helper({"7": "hope.example.test\n"})
        self.assertTrue((queue / "alive").exists())
        self.assertIn("Done", (queue / "7.ok").read_text())
        self.assertFalse((queue / "7.req").exists())
        self.assertTrue(self.conf("hope").exists())

    def test_the_helper_trusts_nothing_in_the_queue(self):
        bad = ["evil.example.org", "a.b.example.test", "../x.example.test", "",
               "$(touch pwned).example.test", "example.test", "-x.example.test"]
        queue = self.helper({str(i): t + "\n" for i, t in enumerate(bad, 1)})
        # five at a time
        queue = self.helper({})
        for i in range(1, len(bad) + 1):
            self.assertIn("only adds addresses", (queue / f"{i}.err").read_text())
        self.assertFalse((self.dir / "userdata").exists())


class AppServiceTests(SimpleTestCase):
    """A release restarts the service of its own folder. Two copies of Treasury
    can share a server, and "treasury" may be the live one."""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory(prefix="svc-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.bin = self.dir / "bin"
        self.log = self.dir / "log"
        self.log.touch()
        for copy in ("live", "test", "spare"):
            (self.dir / copy / "deploy").mkdir(parents=True)
            for name in ("release.sh", "app_service.sh"):
                shutil.copy(Path(settings.BASE_DIR) / "deploy" / name, self.dir / copy / "deploy")
            (self.dir / copy / "VERSION").write_text("1.0.0")
        (self.dir / "link").symlink_to(self.dir / "test")
        units = "\n".join(
            f"Id={name}.service\nWorkingDirectory={folder}\nExecStart={{ path=x ; argv[]={run} ; }}\n"
            for name, folder, run in [
                ("treasury", self.dir / "live", "gunicorn config.wsgi"),
                ("mailer", self.dir / "test", "/usr/bin/mailer"),
                ("treasury-test", f"!{self.dir / 'link'}", "gunicorn config.wsgi"),
                ("other", "", "/usr/bin/other")])
        (self.dir / "units").write_text(units)
        self.bin.mkdir()
        if sys.platform == "darwin":
            # macOS realpath lacks the GNU -m and -e options. All fixtures
            # here are existing directories, including one symlink.
            realpath = self.bin / "realpath"
            realpath.write_text('#!/bin/bash\ncd -P -- "$2" && pwd -P\n')
            realpath.chmod(0o755)
        for name, body in {
                "systemctl": f'if [[ $1 == show ]]; then cat {self.dir}/units; '
                             f'else echo "systemctl $*" >> {self.log}; fi',
                "sudo": 'exec "$@"', "git": "true", "python": "true"}.items():
            (self.bin / name).write_text(f"#!/bin/bash\n{body}\n")
            (self.bin / name).chmod(0o755)

    def release(self, copy):
        r = subprocess.run(["bash", str(self.dir / copy / "deploy" / "release.sh")],
                           env=dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin"),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout, self.log.read_text()

    def test_the_test_copy_never_restarts_the_live_one(self):
        out, log = self.release("test")
        self.assertEqual(log, "systemctl restart treasury-test.service\n")
        self.assertIn("restarted treasury-test.service", out)

    def test_the_live_copy_restarts_itself(self):
        self.assertEqual(self.release("live")[1], "systemctl restart treasury.service\n")

    def test_a_copy_without_a_service_restarts_nothing(self):
        out, log = self.release("spare")
        self.assertEqual(log, "")
        self.assertIn("nothing was restarted", out)


class BackupFolderScriptTests(SimpleTestCase):
    """deploy/backup_folder.sh, run as the app's own user."""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory(prefix="bak-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.app = self.dir / "treasury-test"
        (self.app / "deploy").mkdir(parents=True)
        shutil.copy(Path(settings.BASE_DIR) / "deploy" / "backup_folder.sh", self.app / "deploy")
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.bin / "id").write_text("#!/bin/bash\necho 1000\n")
        (self.bin / "id").chmod(0o755)

    def run_script(self, env_file=""):
        (self.app / ".env").write_text(env_file)
        return subprocess.run(["bash", str(self.app / "deploy" / "backup_folder.sh")],
                              env=dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin"),
                              capture_output=True, text=True, timeout=30)

    def test_the_usual_folder_is_created_and_left_alone_after(self):
        folder = self.dir / "treasury-test_backups"
        for _ in range(2):
            r = self.run_script("GUNICORN_BIND=127.0.0.1:8001\n")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(str(folder), r.stdout)
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            (folder / "kept").touch()
        self.assertTrue((folder / "kept").exists())

    def test_the_chosen_folder_is_used(self):
        r = self.run_script(f'TREASURY_BACKUP_DIR="{self.dir}/chosen"\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.dir / "chosen").is_dir())
        self.assertFalse((self.dir / "treasury-test_backups").exists())

    def test_a_folder_that_cannot_be_created_is_explained(self):
        r = self.run_script(f"TREASURY_BACKUP_DIR={self.dir}/no/such\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"-m 700 {self.dir}/no/such", r.stderr)
