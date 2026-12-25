"""Multi-church routing: single-church mode changes nothing, and in
multi-church mode one church never reaches another's data."""
import os
import shutil
import sqlite3
import tempfile

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.db import connections
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, \
    TransactionTestCase, override_settings

from core.models import SiteConfig
from tenants import cache as tcache
from tenants import context, lookup
from tenants.models import Church, ChurchDomain
from tenants.router import ControlRouter


class SingleChurchModeTests(TestCase):
    """KWS today: the switch is off and nothing behaves differently."""

    def test_mode_is_off_by_default(self):
        self.assertFalse(context.multi_church())

    def test_pages_work_and_never_touch_the_control_database(self):
        u = User.objects.create_user("t", password="x", is_superuser=True)
        c = Client()
        c.force_login(u)
        r = c.get("/")
        self.assertIn(r.status_code, (200, 302))
        self.assertIsNone(r.wsgi_request.church)

    def test_cache_keys_are_djangos_own(self):
        self.assertEqual(tcache.make_key("k", "", 1), ":1:k")
        cache.set("plain", 5)
        self.assertEqual(cache.get("plain"), 5)

    def test_files_stay_directly_under_media_root(self):
        self.assertEqual(default_storage.location,
                         os.path.abspath(str(settings.MEDIA_ROOT)))
        self.assertEqual(default_storage.base_url, "/" + settings.MEDIA_URL.lstrip("/")
                         if settings.MEDIA_URL.startswith("/") else settings.MEDIA_URL)

    def test_queries_are_allowed_without_a_church(self):
        self.assertTrue(SiteConfig.get().pk)


class RouterTests(SimpleTestCase):
    def test_platform_tables_live_only_in_control(self):
        r = ControlRouter()
        self.assertEqual(r.db_for_read(Church), "control")
        self.assertIsNone(r.db_for_read(SiteConfig))
        self.assertTrue(r.allow_migrate("control", "tenants"))
        self.assertFalse(r.allow_migrate("control", "core"))
        self.assertFalse(r.allow_migrate("default", "tenants"))
        self.assertIsNone(r.allow_migrate("default", "core"))


class ChurchValidationTests(TestCase):
    databases = {"default", "control"}

    def _church(self, **kw):
        base = dict(code="alpha", name="Alpha", db_name="x")
        base.update(kw)
        return Church(**base)

    def test_bad_codes_and_media_folders_are_refused(self):
        from django.core.exceptions import ValidationError
        for kw in ({"code": "Bad Code"}, {"media_dir": "../etc"},
                   {"media_dir": "/abs"}, {"media_dir": "churches/beta"},
                   {"media_dir": "beta-uploads"}):
            with self.assertRaises(ValidationError, msg=kw):
                self._church(**kw).full_clean()

    def test_only_one_church_keeps_files_at_media_root(self):
        from django.core.exceptions import ValidationError
        self._church(media_dir=".").save(using="control")
        with self.assertRaises(ValidationError):
            self._church(code="beta", media_dir=".").full_clean()

    def test_database_password_is_stored_encrypted(self):
        ch = self._church(db_password="s3cret")
        ch.save(using="control")
        raw = connections["control"].cursor().execute(
            "SELECT db_password FROM tenants_church WHERE id=%s", [ch.pk]).fetchone()[0]
        self.assertNotIn("s3cret", raw)
        self.assertEqual(Church.objects.using("control").get(pk=ch.pk).db_password, "s3cret")

    def test_settings_dict_is_a_copy(self):
        ch = self._church(db_name="other.sqlite3")
        d = ch.database_settings()
        self.assertEqual(d["NAME"], "other.sqlite3")
        self.assertIsNot(d, connections.settings["default"])
        self.assertNotEqual(connections.settings["default"]["NAME"], "other.sqlite3")


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"])
class CrossChurchTests(TransactionTestCase):
    """Two churches, each with its own copy of the schema, served by one app."""

    databases = {"default", "control"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="churches-")
        conn = connections["default"]
        conn.ensure_connection()
        cls.files = {}
        for code in ("alpha", "beta"):
            path = os.path.join(cls.tmp, f"{code}.sqlite3")
            dest = sqlite3.connect(path)
            conn.connection.backup(dest)      # the full migrated schema, empty
            dest.close()
            cls.files[code] = path
        cls.media = os.path.join(cls.tmp, "media")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    # the test runner's own flush of the home database runs with no church
    @classmethod
    def _fixture_setup(cls):
        with context.home_database():
            super()._fixture_setup()

    def _fixture_teardown(self):
        with context.home_database():
            super()._fixture_teardown()

    def setUp(self):
        lookup.clear()
        cache.clear()
        self.churches = {}
        for code in ("alpha", "beta"):
            ch = Church(code=code, name=code.title(), db_name=self.files[code])
            ch.save(using="control")
            ChurchDomain(church=ch, host=f"{code}.test").save(using="control")
            self.churches[code] = ch
            with context.use(ch):
                User.objects.filter(username="treasurer").delete()
                cfg = SiteConfig.get()
                cfg.church_name = f"{code.title()} Church"
                cfg.save()
        self.addCleanup(lookup.clear)

    def _login(self, code):
        with context.use(self.churches[code]):
            u = User.objects.create_user("treasurer", password="x",
                                         is_superuser=True)
            c = Client(HTTP_HOST=f"{code}.test")
            c.force_login(u)
        return c

    # -- setting churches up ---------------------------------------------------

    def test_church_add_names_a_new_church_and_keeps_an_existing_name(self):
        import io
        path = os.path.join(self.tmp, "gamma.sqlite3")
        conn = connections["default"]
        with context.home_database():
            conn.ensure_connection()
            dest = sqlite3.connect(path)
            conn.connection.backup(dest)
            dest.close()
        call_command("church_add", "gamma", "Gamma SDA Church", db_name=path,
                     host=["gamma.test"], stdout=io.StringIO())
        gamma = Church.objects.using("control").get(code="gamma")
        with context.use(gamma):
            self.assertEqual(SiteConfig.get().church_name, "Gamma SDA Church")
        # a church registered with books of its own keeps its name (KWS)
        from tenants.management.commands.church_add import Command
        Command(stdout=io.StringIO())._name_church(self.churches["alpha"], "Something else")
        with context.use(self.churches["alpha"]):
            self.assertEqual(SiteConfig.get().church_name, "Alpha Church")

    def test_system_checks_pass_for_a_church_whose_plan_leaves_modules_out(self):
        import io
        from django.contrib import admin
        from tenants import licensing
        from tenants.models import Plan
        admin.site.complete_registry()
        plan = Plan.objects.using("control").create(code="lite", name="Lite",
                                                    modules=["budget"])
        licensing.start_trial(self.churches["beta"], plan, by="test")
        self.addCleanup(licensing.clear)
        out, err = io.StringIO(), io.StringIO()
        call_command("each_church", "check", stdout=out, stderr=err)   # no SystemExit
        self.assertNotIn("Failed", err.getvalue())
        self.assertIn("== beta", out.getvalue())

    # -- routing -------------------------------------------------------------

    def test_unknown_address_is_refused_before_anything_runs(self):
        r = Client(HTTP_HOST="nobody.test").get("/accounts/login/")
        self.assertEqual(r.status_code, 404)
        self.assertIn(b"No church", r.content)

    def test_suspended_church_is_not_served(self):
        ch = self.churches["beta"]
        ch.status = Church.SUSPENDED
        ch.save(using="control")
        lookup.clear()
        r = Client(HTTP_HOST="beta.test").get("/accounts/login/")
        self.assertEqual(r.status_code, 503)

    def test_each_address_sees_its_own_settings(self):
        a, b = self._login("alpha"), self._login("beta")
        ra, rb = a.get("/"), b.get("/")
        self.assertEqual(ra.wsgi_request.church.code, "alpha")
        self.assertEqual(rb.wsgi_request.church.code, "beta")
        self.assertContains(ra, "Alpha Church")
        self.assertNotContains(ra, "Beta Church")
        self.assertContains(rb, "Beta Church")

    def test_a_login_at_one_church_is_not_a_login_at_another(self):
        a = self._login("alpha")
        self.assertEqual(a.get("/").status_code, 200)
        # the same session cookie sent to the other church's address
        a.defaults["HTTP_HOST"] = "beta.test"
        r = a.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("login", r["Location"])

    def test_writes_land_only_in_their_own_database(self):
        a = self._login("alpha")
        with context.use(self.churches["alpha"]):
            before_a = User.objects.count()
        with context.use(self.churches["beta"]):
            before_b = User.objects.count()
        r = a.post("/accounts/users/new/", {})
        self.assertLess(r.status_code, 500)
        with context.use(self.churches["alpha"]):
            User.objects.create_user("only-alpha", password="x")
            self.assertEqual(User.objects.count(), before_a + 1)
        with context.use(self.churches["beta"]):
            self.assertEqual(User.objects.count(), before_b)
            self.assertFalse(User.objects.filter(username="only-alpha").exists())
        for code, path in self.files.items():
            db = sqlite3.connect(path)
            n = db.execute("SELECT count(*) FROM auth_user WHERE username='only-alpha'"
                           ).fetchone()[0]
            db.close()
            self.assertEqual(n, 1 if code == "alpha" else 0, code)

    def test_connection_goes_home_after_each_request(self):
        home = connections.settings["default"]["NAME"]
        self._login("alpha").get("/")
        self.assertIsNone(context.current())
        self.assertEqual(connections["default"].settings_dict["NAME"], home)

    def test_a_query_with_no_church_is_refused(self):
        with self.assertRaises(context.NoChurchSelected):
            User.objects.count()
        with context.home_database():
            User.objects.count()

    def test_use_restores_the_church_that_was_active(self):
        with context.use(self.churches["alpha"]):
            with context.use(self.churches["beta"]):
                self.assertEqual(SiteConfig.get().church_name, "Beta Church")
            self.assertEqual(context.current_code(), "alpha")
            self.assertEqual(SiteConfig.get().church_name, "Alpha Church")
        self.assertIsNone(context.current())

    def test_cannot_change_church_inside_a_transaction(self):
        from django.db import transaction
        with context.use(self.churches["alpha"]):
            with transaction.atomic():
                User.objects.count()
                with self.assertRaises(RuntimeError):
                    context.activate(self.churches["beta"])

    # -- the things around the database --------------------------------------

    def test_cache_entries_are_per_church(self):
        with context.use(self.churches["alpha"]):
            cache.set("figure", "alpha's")
        with context.use(self.churches["beta"]):
            self.assertIsNone(cache.get("figure"))
            cache.set("figure", "beta's")
        with context.use(self.churches["alpha"]):
            self.assertEqual(cache.get("figure"), "alpha's")

    def test_request_memo_of_settings_is_per_request_and_church(self):
        from core.middleware import SiteConfigCacheMiddleware
        seen = []
        mw = SiteConfigCacheMiddleware(lambda req: seen.append(
            SiteConfig.get().church_name))
        rf = RequestFactory()
        for code in ("alpha", "beta"):
            with context.use(self.churches[code]):
                mw(rf.get("/"))
        self.assertEqual(seen, ["Alpha Church", "Beta Church"])

    def test_files_go_to_a_folder_per_church(self):
        with self.settings(MEDIA_ROOT=self.media):
            with context.use(self.churches["alpha"]):
                name = default_storage.save("receipts/r.txt", ContentFile(b"a"))
                self.assertTrue(default_storage.exists(name))
                self.assertIn("/churches/alpha/", default_storage.url(name))
                path = default_storage.path(name)
            self.assertTrue(path.startswith(os.path.join(self.media, "churches", "alpha")))
            with context.use(self.churches["beta"]):
                self.assertFalse(default_storage.exists(name))

    def test_church_backup_holds_only_its_own_files(self):
        from core.services.backup import _media_files
        with self.settings(MEDIA_ROOT=self.media):
            os.makedirs(os.path.join(self.media, "churches", "beta"), exist_ok=True)
            open(os.path.join(self.media, "churches", "beta", "b.txt"), "w").close()
            open(os.path.join(self.media, "root.txt"), "w").close()
            kws = self.churches["alpha"]
            kws.media_dir = "."          # KWS: files where they are today
            with context.use(kws):
                rels = [rel for _f, rel in _media_files()]
            self.assertIn("root.txt", rels)
            self.assertFalse(any(r.startswith("churches/") for r in rels))
            with context.use(self.churches["beta"]):
                self.assertEqual([rel for _f, rel in _media_files()], ["b.txt"])

    def test_root_church_restore_cannot_reach_another_churchs_folder(self):
        import io
        import zipfile
        from core.services.backup import _restore_media
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name in ("media/churches/beta/r.txt", "media/./churches/beta/r.txt",
                         "media/x/../churches/beta/r.txt"):
                zf.writestr(name, b"evil")
            zf.writestr("media/own.txt", b"ok")
        kws = self.churches["alpha"]
        kws.media_dir = "."
        with self.settings(MEDIA_ROOT=self.media):
            with context.use(kws), zipfile.ZipFile(buf) as zf:
                restored, skipped = _restore_media(zf)
            self.assertEqual((restored, skipped), (1, 3))
            self.assertFalse(os.path.exists(
                os.path.join(self.media, "churches", "beta", "r.txt")))

    def test_a_church_key_is_not_another_churchs_key(self):
        from core import fields
        a, b = self.churches["alpha"], self.churches["beta"]
        a.encryption_key, b.encryption_key = "alpha-key-" * 4, "beta-key-" * 4
        with context.use(a):
            token = fields.encrypt("sms-password")
            self.assertEqual(fields.decrypt(token), "sms-password")
        with context.use(b):
            self.assertNotEqual(fields.decrypt(token), "sms-password")

    def test_streamed_download_stays_on_its_church(self):
        from django.http import StreamingHttpResponse
        from tenants.middleware import ChurchMiddleware

        def view(request):
            return StreamingHttpResponse(
                (SiteConfig.get().church_name for _ in range(1)))
        rf = RequestFactory()
        resp = ChurchMiddleware(view)(rf.get("/", HTTP_HOST="beta.test"))
        self.assertIsNone(context.current())
        self.assertEqual(b"".join(resp.streaming_content), b"Beta Church")
        self.assertIsNone(context.current())

    def test_each_church_command_runs_every_church(self):
        import io
        out = io.StringIO()
        call_command("each_church", "check", stdout=out)
        self.assertIn("== alpha", out.getvalue())
        self.assertIn("== beta", out.getvalue())

    # -- work outside a request (phase 2b) -----------------------------------

    def test_work_handed_to_a_thread_stays_on_its_church(self):
        import threading
        seen = []

        def work():
            seen.append(SiteConfig.get().church_name)
        with context.use(self.churches["beta"]):
            t = threading.Thread(target=context.carry(work))
        t.start()
        t.join()
        self.assertEqual(seen, ["Beta Church"])

    def test_a_thread_without_a_church_is_refused(self):
        import threading
        errors = []

        def work():
            try:
                SiteConfig.get()
            except context.NoChurchSelected as exc:
                errors.append(exc)
        t = threading.Thread(target=work)
        t.start()
        t.join()
        self.assertEqual(len(errors), 1)

    def test_job_worker_visits_every_church(self):
        from core.management.commands.run_jobs import run_for_every_church
        from core.models import WorkerHeartbeat
        run_for_every_church(10)
        for code in ("alpha", "beta"):
            with context.use(self.churches[code]):
                self.assertTrue(WorkerHeartbeat.objects.filter(pk="run_jobs").exists(), code)
        self.assertIsNone(context.current())

    def test_job_worker_starting_church_rotates(self):
        from unittest import mock
        from core.management.commands import run_jobs
        order = []
        with mock.patch.object(run_jobs.jobs, "run_pending",
                               side_effect=lambda **kw: order.append(
                                   context.current_code()) or 0):
            run_jobs.run_for_every_church(10, now=lambda: 0)
            run_jobs.run_for_every_church(10, now=lambda: 60)
        self.assertEqual(order, ["alpha", "beta", "beta", "alpha"])

    def test_one_failing_church_does_not_stop_the_worker(self):
        from unittest import mock
        from core.management.commands import run_jobs
        seen = []

        def fake(**kw):
            seen.append(context.current_code())
            if context.current_code() == "alpha":
                raise RuntimeError("boom")
            return 1
        with mock.patch.object(run_jobs.jobs, "run_pending", side_effect=fake):
            self.assertEqual(run_jobs.run_for_every_church(10, now=lambda: 0), 1)
        self.assertEqual(seen, ["alpha", "beta"])

    def test_in_app_poller_and_updater_stay_off(self):
        from core.services import telegram_poller, updates
        telegram_poller._poller_started = False
        telegram_poller.start_in_app_poller()
        self.assertFalse(telegram_poller._poller_started)
        from unittest import mock
        with mock.patch.object(updates, "_PROJECT_ROOT", settings.BASE_DIR):
            if (settings.BASE_DIR / ".git").exists():
                self.assertIsNone(updates.start_update())

    def test_telegram_webhook_answers_for_the_church_at_that_address(self):
        import json
        for code in ("alpha", "beta"):
            with context.use(self.churches[code]):
                cfg = SiteConfig.get()
                cfg.telegram_enabled = True
                cfg.telegram_bot_token = f"{code}-token"
                cfg.save()
        url = "/api/telegram/webhook/{}/"
        ok = Client(HTTP_HOST="alpha.test").post(
            url.format("alpha-token"), json.dumps({}), content_type="application/json")
        self.assertEqual(ok.status_code, 200)
        # beta's token is no good at alpha's address
        bad = Client(HTTP_HOST="alpha.test").post(
            url.format("beta-token"), json.dumps({}), content_type="application/json")
        self.assertEqual(bad.status_code, 403)

    # -- found in the phase 2 review ------------------------------------------

    def test_content_type_memory_is_per_church(self):
        """Two churches' databases can number content types differently;
        Django's per-alias memory must not hand one church the other's id."""
        from django.contrib.contenttypes.models import ContentType
        from django.contrib.auth.models import Permission
        with context.use(self.churches["beta"]):
            Permission.objects.filter(content_type__app_label="core",
                                      content_type__model="siteconfig").delete()
            ContentType.objects.filter(app_label="core", model="siteconfig").update(id=99999)
        ContentType.objects.clear_cache()
        with context.use(self.churches["alpha"]):
            a = ContentType.objects.get_for_model(SiteConfig).id
        with context.use(self.churches["beta"]):
            b = ContentType.objects.get_for_model(SiteConfig).id
            self.assertEqual(ContentType.objects.get_for_id(99999).model, "siteconfig")
        with context.use(self.churches["alpha"]):
            self.assertEqual(ContentType.objects.get_for_model(SiteConfig).id, a)
        self.assertEqual(b, 99999)
        self.assertNotEqual(a, 99999)

    def test_backups_carry_the_church_and_rotate_only_their_own(self):
        import io
        from core.services.backup import church_tagged, database_backup_bytes
        self.assertEqual(church_tagged("treasury-backup-1.sqlite3"),
                         "treasury-backup-1.sqlite3")
        with context.use(self.churches["alpha"]):
            name, _data = database_backup_bytes()
            self.assertTrue(name.startswith("treasury-backup-alpha-"), name)
        out = os.path.join(self.tmp, "bk")
        os.makedirs(os.path.join(out, "beta"), exist_ok=True)
        beta_old = os.path.join(out, "beta", "treasury-backup-beta-old.sqlite3")
        open(beta_old, "w").close()
        with context.use(self.churches["alpha"]):
            call_command("backup_db", "--out", out, "--keep", "1", "--no-encrypt",
                         stdout=io.StringIO())
        made = os.listdir(os.path.join(out, "alpha"))
        self.assertEqual(len(made), 1)
        self.assertTrue(made[0].startswith("treasury-backup-alpha-"))
        self.assertTrue(os.path.exists(beta_old))

    def test_guard_is_put_on_a_connection_that_missed_it(self):
        conn = connections["default"]
        conn.execute_wrappers[:] = [w for w in conn.execute_wrappers
                                    if w is not context._guard]
        conn._tenants_guarded = False
        with context.use(self.churches["alpha"]):
            pass
        self.assertIn(context._guard, conn.execute_wrappers)
        with self.assertRaises(context.NoChurchSelected):
            User.objects.count()

    def test_each_church_carries_on_past_a_church_that_exits(self):
        import io
        from unittest import mock
        seen = []

        def fake(name, *a, **kw):
            seen.append(context.current_code())
            if context.current_code() == "alpha":
                raise SystemExit(2)
        with mock.patch("tenants.management.commands.each_church.call_command",
                        side_effect=fake):
            with self.assertRaises(SystemExit):
                call_command("each_church", "check", stdout=io.StringIO(),
                             stderr=io.StringIO())
        self.assertEqual(seen, ["alpha", "beta"])

    def test_health_probe_on_the_servers_own_address_answers_for_the_platform(self):
        r = Client(HTTP_HOST="127.0.0.1").get("/healthz/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["control_database"])
        r = Client(HTTP_HOST="alpha.test").get("/healthz/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["database"])
        self.assertEqual(Client(HTTP_HOST="127.0.0.1").get("/").status_code, 404)

    def test_church_commands_pass_flags_through(self):
        import io
        from unittest import mock
        calls = []
        with mock.patch("tenants.management.commands.each_church.call_command",
                        side_effect=lambda *a, **k: calls.append(a)), \
                mock.patch("tenants.management.commands.church.call_command",
                           side_effect=lambda *a, **k: calls.append(a)):
            call_command("each_church", "backup_db", "--out", "/x", "--no-encrypt",
                         stdout=io.StringIO())
            call_command("church", "beta", "run_jobs", "--seconds", "5")
        self.assertEqual(calls, [("backup_db", "--out", "/x", "--no-encrypt")] * 2
                         + [("run_jobs", "--seconds", "5")])

    def test_release_snapshots_include_suspended_churches_and_exclude_archived(self):
        import io
        from pathlib import Path
        from unittest import mock
        from console import ops
        Church.objects.using("control").filter(code="beta").update(status=Church.SUSPENDED)
        Church.objects.using("control").create(
            code="old", name="Old", db_name="unused", status=Church.ARCHIVED)
        with tempfile.TemporaryDirectory() as out, \
                mock.patch("core.services.offsite.tick") as offsite:
            call_command("each_church", "backup_db", "--pre-release", "--out", out,
                         stdout=io.StringIO())
            copied = {p.parent.name for p in Path(out).glob("*/*.enc")}
            self.assertEqual(copied, {"alpha", "beta"})
            self.assertEqual(copied, {c.code for c in ops.churches()})
            self.assertEqual([c.code for c in lookup.active_churches()], ["alpha"])
            offsite.assert_not_called()

    def test_lookup_caches_unknown_and_known_hosts(self):
        self.assertIsNotNone(lookup.church_for_host("ALPHA.test:8000"))
        self.assertIsNone(lookup.church_for_host("ghost.test"))
        ChurchDomain(church=self.churches["alpha"], host="ghost.test").save(using="control")
        self.assertIsNone(lookup.church_for_host("ghost.test"))   # cached a minute
        lookup.clear()
        self.assertEqual(lookup.church_for_host("ghost.test").code, "alpha")


class PlatformTablesStayOutOfChurchDataTests(TestCase):
    def test_not_in_the_church_admin_exports_or_backup_counts(self):
        from django.contrib import admin
        from core.services.backup import _table_counts
        from core.services.excel_tables import exported_models
        admin.site.complete_registry()
        self.assertNotIn(Church, admin.site._registry)
        self.assertNotIn(Church, exported_models())
        self.assertFalse(any(k.startswith("tenants.") for k in _table_counts()))

    def test_backup_reads_the_threads_own_database(self):
        from core.services import backup
        self.assertEqual(backup.connection_engine(),
                         connections["default"].settings_dict["ENGINE"])
