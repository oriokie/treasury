"""Off-server backups (Settings -> Backups): the destinations, the recovery
key, the nightly schedule, tidying, alerts, and restoring somewhere else."""
import datetime as dt
import http.server
import importlib
import io
import json
import os
import tempfile
import threading
import urllib.parse
import zipfile
from unittest import mock

from django.apps import apps
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import TwoFactor
from core import fields
# imported before anything is mocked: the command keeps its own names for the
# backup functions, and would otherwise keep a mock for every later test
from core.management.commands import backup_db  # noqa: F401
from core.models import Notification, OffsiteBackup, OffsiteRun, SiteConfig
from core.services import backup, backup_crypto as bc, excel_tables, jobs, offsite
from core.services import offsite_storage as store

DUMP = b"SQLite format 3\x00" + b"books" * 2000


def _write(data):
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


class RecoveryKeyTests(SimpleTestCase):
    def _round(self, data):
        key = bc.new_recovery_key()
        src, sealed, out = _write(data), _write(b""), _write(b"")
        for p in (src, sealed, out):
            self.addCleanup(os.unlink, p)
        bc.encrypt_file(src, sealed, key)
        return key, sealed, out

    def test_round_trip_at_the_chunk_edges(self):
        for size in (0, 1, bc.CHUNK - 1, bc.CHUNK, bc.CHUNK + 1, 2 * bc.CHUNK):
            data = os.urandom(size)
            key, sealed, out = self._round(data)
            bc.decrypt_file(sealed, out, key.lower().replace("-", " "))
            self.assertEqual(open(out, "rb").read(), data, size)

    def test_an_opened_backup_is_private_to_the_user(self):
        key, sealed, out = self._round(b"passwords")
        os.unlink(out)
        old = os.umask(0o022)
        try:
            bc.decrypt_file(sealed, out, key)
        finally:
            os.umask(old)
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)

    def test_a_wrong_or_partial_key_is_refused(self):
        _key, sealed, out = self._round(b"x")
        with self.assertRaisesMessage(bc.BackupKeyError, "does not belong"):
            bc.decrypt_file(sealed, out, bc.new_recovery_key())
        with self.assertRaisesMessage(bc.BackupKeyError, "not a complete"):
            bc.decrypt_file(sealed, out, "ABCD-EFGH")

    def test_a_shortened_or_altered_file_is_refused(self):
        key, sealed, out = self._round(os.urandom(2 * bc.CHUNK))
        whole = open(sealed, "rb").read()
        for bad in (whole[:-(bc.CHUNK + 16)], whole[:-1], whole[:-1] + bytes([whole[-1] ^ 1])):
            with open(sealed, "wb") as fh:
                fh.write(bad)
            with self.assertRaisesMessage(bc.BackupKeyError, "damaged"):
                bc.decrypt_file(sealed, out, key)

    def test_the_command_opens_a_backup(self):
        key, sealed, _out = self._round(b"zip")
        target = sealed + ".zip"
        with mock.patch.dict(os.environ, {"TREASURY_RECOVERY_KEY": key}):
            call_command("decrypt_backup", sealed, out=target, stdout=io.StringIO())
        self.addCleanup(os.unlink, target)
        self.assertEqual(open(target, "rb").read(), b"zip")
        with self.assertRaises(CommandError):      # never overwrites
            call_command("decrypt_backup", sealed, out=target)


class LocalBackupLockTests(SimpleTestCase):
    def test_a_broken_lock_does_not_allow_an_unlocked_backup(self):
        try:
            import fcntl  # noqa: F401
        except ImportError:
            self.skipTest("POSIX file lock")
        folder = tempfile.gettempdir()
        with mock.patch("core.services.offsite.tempfile.gettempdir", return_value=folder), \
                mock.patch("core.services.offsite.os.open", side_effect=PermissionError("no lock")):
            with offsite._one_at_a_time() as mine:
                self.assertFalse(mine)

    def test_leftover_cleanup_stays_within_one_installation(self):
        from pathlib import Path
        import time
        import hashlib
        with tempfile.TemporaryDirectory() as folder:
            other_tag = hashlib.sha256(b"sibling").hexdigest()[:12]
            own = Path(folder) / (offsite._work_prefix() + "abandoned")
            other = Path(folder) / (offsite._WORK_PREFIX + other_tag + "-still-running")
            for path in (own, other):
                path.mkdir()
                old = time.time() - 7 * 3600
                os.utime(path, (old, old))
            with mock.patch("core.services.offsite.tempfile.gettempdir", return_value=folder):
                offsite._clear_leftovers()
            self.assertFalse(own.exists())
            self.assertTrue(other.exists())


class _Shelf(store.Destination):
    """A destination in memory."""
    kind = "S3"
    files = {}
    broken = ""
    short = False

    @property
    def place(self):
        return "shelf"

    def put(self, path, name):
        if self.broken:
            raise store.OffsiteError(self.broken)
        self.files[name] = open(path, "rb").read()
        return name

    def size(self, remote_id):
        return len(self.files[remote_id]) - (1 if self.short else 0)

    def get(self, remote_id, out):
        out.write(self.files[remote_id])

    def delete(self, remote_id):
        self.files.pop(remote_id, None)


class _Base(TestCase):
    def setUp(self):
        _Shelf.files, _Shelf.broken, _Shelf.short = {}, "", False
        self.media = tempfile.mkdtemp()
        self.stamp = 0
        for p in (mock.patch.dict(store.DESTINATIONS, {"S3": _Shelf}),
                  mock.patch.object(backup, "database_backup_bytes", self._dump),
                  mock.patch.object(backup, "church_tagged", self._name),
                  override_settings(MEDIA_ROOT=self.media)):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)
        self.cfg = OffsiteBackup.get()
        self.cfg.kind = "S3"
        self.cfg.enabled = True
        self.cfg.tested_at = self.cfg.key_saved_at = timezone.now()
        self.cfg.enabled_at = timezone.now() - dt.timedelta(days=9)
        self.cfg.installation = offsite.installation_id()
        self.cfg.save()
        self.treasurer = User.objects.create_user("tre", password="x")
        self.treasurer.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.client = Client()
        self.client.force_login(self.treasurer)
        self.url = reverse("offsite_backups")

    def _dump(self):
        return "treasury-backup-x.sqlite3", DUMP

    def _name(self, name):       # runs in one test share a second
        self.stamp += 1
        return f"{self.stamp:03d}-{name}"

    def _run(self):
        offsite.queue(OffsiteBackup.get())
        return offsite.tick()

    def _post(self, action, **data):
        return self.client.post(self.url, {"action": action, **data}, follow=True)


class SendingTests(_Base):
    def test_a_copy_is_locked_sent_and_opened_again(self):
        run = self._run()
        self.assertEqual((run.status, run.detail), ("DONE", ""))
        self.assertIsNotNone(run.checked_at)       # the first one is fetched back
        sent = _Shelf.files[run.remote_id]
        self.assertTrue(sent.startswith(bc.MAGIC))
        self.assertNotIn(b"books", sent)
        self.assertIsNone(self._run().checked_at)  # not every one

    def test_a_copy_that_arrives_short_is_a_failure(self):
        _Shelf.short = True
        run = self._run()
        self.assertEqual(run.status, "FAILED")
        self.assertIn("bytes arrived", run.detail)

    def test_a_copy_that_does_not_open_is_a_failure(self):
        with mock.patch.object(_Shelf, "get", lambda s, r, out: out.write(b"other")):
            run = self._run()
        self.assertEqual(run.status, "FAILED")
        self.assertIn("not the one that was sent", run.detail)

    def test_only_its_own_oldest_copies_are_tidied(self):
        OffsiteBackup.objects.update(keep=3)
        _Shelf.files["someone-elses.zip"] = b"x"
        OffsiteRun.objects.create(trigger="MANUAL", kind="S3", place="elsewhere",
                                  status="DONE", remote_id="someone-elses.zip")
        names = [self._run().remote_id for _ in range(5)]
        self.assertEqual(sorted(_Shelf.files), sorted(names[2:] + ["someone-elses.zip"]))

    def test_nothing_is_tidied_when_sending_fails(self):
        OffsiteBackup.objects.update(keep=3)
        for _ in range(3):
            self._run()
        _Shelf.broken = "Full."
        self._run()
        self.assertEqual(len(_Shelf.files), 3)

    def test_a_copy_that_cannot_be_deleted_does_not_spoil_the_new_one(self):
        OffsiteBackup.objects.update(keep=3)
        with mock.patch.object(_Shelf, "delete", side_effect=store.OffsiteError("No.")):
            runs = [self._run() for _ in range(4)]
        self.assertEqual(runs[-1].status, "DONE")
        self.assertIn("could not be deleted", runs[-1].detail)

    def test_work_files_do_not_stay_behind(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, "tempdir", tmp):
            self._run()
            _Shelf.broken = "Full."
            self._run()
            self.assertEqual([n for n in os.listdir(tmp) if not n.endswith(".lock")], [])


class ScheduleTests(_Base):
    def _at(self, hour, minute=0, day=10):
        return timezone.make_aware(dt.datetime(2026, 6, day, hour, minute))

    def test_due_once_after_the_hour(self):
        OffsiteBackup.objects.update(hour=2, enabled_at=self._at(1, day=1))
        cfg = OffsiteBackup.get()
        done = OffsiteRun.objects.create(trigger="NIGHTLY", kind="S3", status="DONE")
        OffsiteRun.objects.filter(pk=done.pk).update(created_at=self._at(2, 1, day=9))
        self.assertFalse(offsite.is_due(cfg, self._at(1, 59)))
        self.assertTrue(offsite.is_due(cfg, self._at(2, 0)))
        self.assertTrue(offsite.is_due(cfg, self._at(15)))      # the server was off at 2
        OffsiteRun.objects.filter(pk=done.pk).update(created_at=self._at(2, 1))
        self.assertFalse(offsite.is_due(cfg, self._at(15)))

    def test_switched_off_is_never_due(self):
        OffsiteBackup.objects.update(enabled=False)
        self.assertFalse(offsite.is_due(OffsiteBackup.get()))

    def test_retries_wait_and_then_stop_and_tell_the_treasurer_once(self):
        _Shelf.broken = "The storage is full."
        for n in range(1, 4):
            self.assertEqual(offsite.tick().status, "FAILED", n)
            self.assertIsNone(offsite.tick())              # not straight away
            self.assertEqual(Notification.objects.count(), 1 if n == 3 else 0)
            OffsiteRun.objects.update(finished_at=timezone.now() - dt.timedelta(hours=2))
        self.assertIsNone(offsite.tick())                  # three tries a night
        self.assertIn("storage is full", Notification.objects.get().message)

    def test_the_cron_worker_sends_it(self):
        jobs.run_pending(budget_seconds=5)
        self.assertEqual(OffsiteRun.objects.get().status, "DONE")
        jobs.run_pending(budget_seconds=5)
        self.assertEqual(OffsiteRun.objects.count(), 1)

    def test_backup_db_sends_one_only_if_tonights_has_not_gone(self):
        with tempfile.TemporaryDirectory() as out, mock.patch(
                "core.management.commands.backup_db.database_backup_bytes", self._dump):
            for _ in range(2):
                call_command("backup_db", out=out, offsite=True, stdout=io.StringIO())
        self.assertEqual(OffsiteRun.objects.count(), 1)

    def test_a_clone_of_the_database_sends_nothing(self):
        OffsiteBackup.objects.update(installation="somewhere else")
        run = offsite.tick()
        self.assertEqual(run.status, "FAILED")
        self.assertEqual(_Shelf.files, {})
        self.assertContains(self.client.get(self.url), "This is the live system")
        self._post("confirm_live")
        self.assertEqual(self._run().status, "DONE")

    def test_the_same_folder_and_database_on_another_server_is_a_clone(self):
        with mock.patch("socket.gethostname", return_value="another-server"):
            self.assertTrue(offsite.is_copy(OffsiteBackup.get()))
            self.assertEqual(offsite.tick().status, "FAILED")
        self.assertEqual(_Shelf.files, {})

    def test_a_carried_over_setting_sends_before_anyone_opens_the_page(self):
        OffsiteBackup.objects.update(recovery_key="", installation="")
        run = offsite.tick()
        self.assertEqual((run.status, run.detail), ("DONE", ""))
        cfg = OffsiteBackup.objects.get()
        self.assertTrue(cfg.recovery_key and cfg.installation)

    def test_a_run_whose_process_died_is_closed(self):
        old = timezone.now() - dt.timedelta(hours=1)
        run = OffsiteRun.objects.create(trigger="MANUAL", kind="S3", status="RUNNING",
                                        started_at=old, touched_at=old)
        offsite.tick()
        run.refresh_from_db()
        self.assertEqual(run.status, "FAILED")


class RestoreElsewhereTests(_Base):
    """The server is gone: a new one has a different encryption key."""

    def test_credentials_travel_under_the_recovery_key(self):
        cfg = SiteConfig.get()
        cfg.sms_api_key = "sms-secret"
        cfg.save()
        tf = TwoFactor(user=self.treasurer)
        tf.set_secret("JBSWY3DPEHPK3PXP")
        codes = tf.reset_recovery_codes()
        tf.save()
        self.assertTrue(tf.consume_recovery_code(codes[0]))
        key = OffsiteBackup.get().recovery_key
        sent = _Shelf.files[self._run().remote_id]
        path = _write(sent)
        self.addCleanup(os.unlink, path)
        with override_settings(ENCRYPTION_KEY="another server's key"):
            # the restored rows are ciphertext this server cannot read
            self.assertTrue(fields.is_unreadable(SiteConfig.objects.get().sms_api_key))
            self.assertTrue(OffsiteBackup.objects.get().unreadable)
            with self.assertRaisesMessage(bc.BackupKeyError, "Enter the recovery key"):
                backup.open_encrypted(path)
            plain = backup.open_encrypted(path, key)
            self.addCleanup(os.unlink, plain)
            with zipfile.ZipFile(plain) as zf:
                self.assertGreaterEqual(backup._restore_credentials(zf), 3)
            self.assertEqual(SiteConfig.objects.get().sms_api_key, "sms-secret")
            restored = TwoFactor.objects.get()
            self.assertEqual(restored.secret, "JBSWY3DPEHPK3PXP")
            self.assertTrue(restored.recovery_codes.startswith("enc1:"))
            self.assertEqual(restored.get_recovery_codes(), codes[1:])
            self.assertFalse(restored.consume_recovery_code(codes[0]))
            self.assertTrue(restored.consume_recovery_code(codes[1]))
            self.assertEqual(OffsiteBackup.objects.get().recovery_key, key)

    def test_the_plain_download_never_holds_credentials(self):
        _name, data = backup.full_backup_bytes()
        self.assertNotIn("credentials.json", zipfile.ZipFile(io.BytesIO(data)).namelist())

    def test_only_encrypted_fields_can_be_written(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("credentials.json", json.dumps(
                [["auth.User", self.treasurer.pk, "password", "owned"]]))
        with zipfile.ZipFile(buf) as zf:
            self.assertEqual(backup._restore_credentials(zf), 0)

    def test_the_restore_page_takes_an_encrypted_copy(self):
        sent = _Shelf.files[self._run().remote_id]
        with mock.patch.object(backup, "_restore_database_file",
                               return_value=(True, "Database restored.")) as load:
            load.side_effect = lambda path, *a: (
                self.assertEqual(open(path, "rb").read(), DUMP), (True, "Database restored."))[1]
            ok, msg = backup.database_restore(SimpleUploadedFile("b.zip.enc", sent))
            self.assertTrue(ok, msg)
            ok, msg = backup.database_restore(SimpleUploadedFile("b.zip.enc", sent),
                                              recovery_key=bc.new_recovery_key())
        self.assertFalse(ok)
        self.assertIn("does not belong", msg)

    def test_the_servers_own_nightly_file_opens_too(self):
        import base64
        path = _write(fields.encrypt(base64.b64encode(DUMP).decode()).encode())
        self.addCleanup(os.unlink, path)
        plain = backup.open_encrypted(path)
        self.assertEqual(open(plain, "rb").read(), DUMP)
        os.unlink(plain)
        with override_settings(ENCRYPTION_KEY="other"), \
                self.assertRaisesMessage(bc.BackupKeyError, "another server"):
            backup.open_encrypted(path)


class PageTests(_Base):
    S3 = {"kind": "SFTP", "SFTP-host": "backup.example.org", "SFTP-username": "u",
          "SFTP-password": "hunter2-secret"}

    def test_only_a_treasurer(self):
        other = Client()
        other.force_login(User.objects.create_user("aud", password="x"))
        for name in ("offsite_backups", "offsite_status"):
            self.assertEqual(other.get(reverse(name)).status_code, 302)
        self.assertEqual(other.post(self.url, {"action": "show_key"}).status_code, 302)

    def test_every_destination_is_offered(self):
        page = self.client.get(self.url)
        for name in ("Google Drive", "Backblaze B2", "Amazon S3", "Another server (SFTP)",
                     "Nextcloud or WebDAV"):
            self.assertContains(page, name)

    def test_a_saved_secret_is_kept_and_never_shown(self):
        with mock.patch.object(store.SFTPDestination, "test", return_value="Fine."):
            self._post("save", **self.S3)
            page = self._post("save", **{**self.S3, "SFTP-password": "", "SFTP-username": "v"})
        self.assertNotContains(page, "hunter2-secret")
        saved = OffsiteBackup.get().options()
        self.assertEqual((saved["username"], saved["password"]), ("v", "hunter2-secret"))
        raw = OffsiteBackup.objects.extra(select={"raw": "config"}).values_list("raw", flat=True)[0]
        self.assertNotIn("hunter2", raw)

    def test_a_new_server_forgets_the_old_ones_identity(self):
        with mock.patch.object(store.SFTPDestination, "test", return_value="Fine."):
            self._post("save", **self.S3)
            cfg = OffsiteBackup.get()
            cfg.set_options("SFTP", {**cfg.options(), "host_key": "ssh-ed25519 AAAA"})
            cfg.save()
            self._post("save", **{**self.S3, "SFTP-folder": "x"})
            self.assertIn("host_key", OffsiteBackup.get().options())
            self._post("save", **{**self.S3, "SFTP-host": "other.example.org"})
        self.assertNotIn("host_key", OffsiteBackup.get().options())

    def test_nightly_needs_a_destination_and_a_saved_key(self):
        OffsiteBackup.objects.update(enabled=False, tested_at=None, key_saved_at=None)
        plan = {"enabled": "on", "hour": "3", "keep": "10"}
        self.assertContains(self._post("schedule", **plan), "Connect a destination first")
        OffsiteBackup.objects.update(tested_at=timezone.now())
        self.assertContains(self._post("schedule", **plan), "Save the recovery key first")
        self.assertFalse(OffsiteBackup.get().enabled)
        self._post("key_saved")
        self._post("schedule", **plan)
        cfg = OffsiteBackup.get()
        self.assertEqual((cfg.enabled, cfg.hour, cfg.keep, cfg.include_files), (True, 3, 10, False))
        self.assertEqual(OffsiteRun.objects.get().status, "DONE")     # a first copy at once

    def test_send_and_check_buttons(self):
        self.assertContains(self._post("send"), "A copy was sent to shelf")
        run = OffsiteRun.objects.get()
        self.assertContains(self._post("check", run=run.pk), "It can be restored")
        _Shelf.files[run.remote_id] = b"rubbish"
        self.assertContains(self._post("check", run=run.pk), "The check failed")

    def test_the_key_shows_only_when_asked(self):
        key = OffsiteBackup.get().recovery_key
        self.assertNotContains(self.client.get(self.url), key)
        self.assertContains(self._post("show_key"), key)
        self.assertContains(self._post("download_key"), key)

    def test_settings_points_here(self):
        page = self.client.get(reverse("settings"))
        self.assertContains(page, self.url)

    def test_not_in_the_excel_export(self):
        names = {m._meta.label_lower for m in excel_tables.exported_models()}
        self.assertFalse(names & {"core.offsitebackup", "core.offsiterun"})


class DestinationRulesTests(SimpleTestCase):
    def test_same_bucket_name_at_two_services_is_two_places(self):
        opts = {"bucket": "church", "folder": "t", "region": "x"}
        places = {store.S3Destination({**opts, "endpoint": e}).place
                  for e in ("", "https://s3.wasabisys.com", "https://r2.example.com")}
        self.assertEqual(len(places), 3)

    def test_backblaze_endpoint(self):
        good = {"bucket": "church", "endpoint": "https://S3.eu-central-003.backblazeb2.com/",
                "access_key": "a", "secret_key": "b"}
        cleaned = store.B2Destination.clean(dict(good))
        self.assertEqual(cleaned["region"], "eu-central-003")
        self.assertEqual(cleaned["endpoint"], "https://s3.eu-central-003.backblazeb2.com")
        with self.assertRaises(store.OffsiteError):
            store.B2Destination.clean({**good, "endpoint": "https://evil.example"})

    def test_a_password_never_goes_out_unencrypted_to_the_internet(self):
        with mock.patch.object(store, "check_host", return_value=("8.8.8.8", False)):
            with self.assertRaisesMessage(store.OffsiteError, "https://"):
                store.check_url("http://cloud.example.org/x")
            store.check_url("https://cloud.example.org/x")

    def test_private_addresses_are_refused_on_a_shared_server(self):
        store.check_host("127.0.0.1", 22)
        with mock.patch("tenants.context.multi_church", return_value=True), \
                self.assertRaisesMessage(store.OffsiteError, "private address"):
            store.check_host("127.0.0.1", 22)


class _Server(http.server.BaseHTTPRequestHandler):
    """Just enough of WebDAV and Google to answer what the app sends."""
    files, log, approved, token_error, trashed = {}, [], False, "", False
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _say(self, code, body=b"", **headers):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _any(self):
        cls = _Server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path, _, query = self.path.partition("?")
        cls.log.append((self.command, self.path, dict(self.headers)))
        if path == "/device/code":
            return self._say(200, {"device_code": "D", "user_code": "ABCD-EFGH", "interval": 5,
                                   "verification_url": "https://www.google.com/device",
                                   "expires_in": 1800})
        if path == "/token":
            form = dict(urllib.parse.parse_qsl(body.decode()))
            if cls.token_error:
                return self._say(400, {"error": cls.token_error})
            if form["grant_type"] == "refresh_token":
                return self._say(200, {"access_token": "T"})
            if not cls.approved:
                return self._say(428, {"error": "authorization_pending"})
            return self._say(200, {"access_token": "T", "refresh_token": "R",
                                   "scope": store.GOOGLE_SCOPE})
        if path == "/drive/v3/about":
            return self._say(200, {"user": {"emailAddress": "church@example.org"}})
        if path == "/drive/v3/files":
            return self._say(200, {"id": "FOLDER"})
        if path == "/drive/v3/files/FOLDER":
            return self._say(200, {"trashed": cls.trashed})
        if path == "/upload/drive/v3/files":
            return self._say(200, Location=f"http://{self.headers['Host']}/session")
        if path == "/session":
            cls.files["F"] = cls.files.get("F", b"") + body
            total = int(self.headers["Content-Range"].split("/")[1])
            if len(cls.files["F"]) < total:
                return self._say(308)
            return self._say(200, {"id": "F"})
        if path == "/drive/v3/files/F":
            if self.command == "DELETE":
                cls.files.pop("F")
                return self._say(204)
            if "alt=media" in query:
                return self._say(200, cls.files["F"])
            return self._say(200, {"size": str(len(cls.files["F"]))})
        if path.startswith("/moved/"):
            return self._say(302, Location="/dav/x")
        if path.startswith("/dav/"):
            if self.headers.get("Authorization") != "Basic dTpw":
                return self._say(401)
            if self.command == "MKCOL":
                cls.files["folder"] = b""
                return self._say(201)
            if self.command == "PUT":
                if "folder" not in cls.files:
                    return self._say(409)
                cls.files[path] = body
                return self._say(201)
            if path not in cls.files:
                return self._say(404)
            if self.command == "DELETE":
                cls.files.pop(path)
                return self._say(204)
            return self._say(200, cls.files[path])
        return self._say(404)

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = do_MKCOL = _any


class OverTheWireTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Server)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        _Server.files, _Server.log = {}, []
        _Server.approved, _Server.token_error, _Server.trashed = False, "", False
        for p in (mock.patch.object(store, "GOOGLE_AUTH", self.base),
                  mock.patch.object(store, "GOOGLE_API", self.base)):
            p.start()
            self.addCleanup(p.stop)

    def test_webdav_makes_its_folder(self):
        dav = store.WebDAVDestination({"url": self.base + "/dav/b", "username": "u", "password": "p"})
        self.assertIn("deleted", dav.test())
        dav = store.WebDAVDestination({"url": self.base + "/dav/b", "username": "u", "password": "z"})
        with self.assertRaisesMessage(store.OffsiteError, "refused"):
            dav.test()

    def test_a_redirect_is_not_followed_with_the_password(self):
        dav = store.WebDAVDestination({"url": self.base + "/moved", "username": "u", "password": "p"})
        with self.assertRaisesMessage(store.OffsiteError, "points somewhere else"):
            dav.test()
        self.assertEqual(len(_Server.log), 1)

    def test_google_drive_from_code_to_backup(self):
        user = User.objects.create_user("tre", password="x", is_superuser=True)
        c = Client()
        c.force_login(user)
        page = c.post(reverse("offsite_backups"), {
            "action": "save", "kind": "GDRIVE", "GDRIVE-client_id": "cid",
            "GDRIVE-client_secret": "shh"}, follow=True)
        self.assertContains(page, "ABCD-EFGH")
        poll = lambda: c.post(reverse("offsite_google")).json()["state"]  # noqa: E731
        self.assertEqual(poll(), "waiting")
        asked = len(_Server.log)
        self.assertEqual(poll(), "waiting")
        self.assertEqual(len(_Server.log), asked)       # not faster than Google allows
        _Server.approved = True
        cfg = OffsiteBackup.get()
        opts = cfg.options("GDRIVE")
        opts["pending"]["polled"] = 0
        cfg.set_options("GDRIVE", opts)
        cfg.save()
        self.assertEqual(poll(), "done")
        cfg = OffsiteBackup.get()
        self.assertIsNotNone(cfg.tested_at)
        self.assertEqual(cfg.options()["folder_id"], "FOLDER")
        self.assertContains(c.get(reverse("offsite_backups")), "church@example.org")

        dest = store.destination(cfg)
        data = os.urandom(700_000)
        path = _write(data)
        self.addCleanup(os.unlink, path)
        with mock.patch.object(store, "GOOGLE_CHUNK", 256 * 1024):     # in three parts
            remote = dest.put(path, "b.enc")
        self.assertEqual(dest.size(remote), len(data))
        back = io.BytesIO()
        dest.get(remote, back)
        self.assertEqual(back.getvalue(), data)

        _Server.trashed = True                          # someone binned the folder
        store.destination(cfg)._folder()
        self.assertEqual(_Server.log[-1][:2], ("POST", "/drive/v3/files?fields=id"))

    def test_google_access_that_ended_says_what_to_do(self):
        _Server.token_error = "invalid_grant"
        dest = store.GoogleDriveDestination({"client_id": "c", "client_secret": "s",
                                             "refresh_token": "old"})
        with self.assertRaisesMessage(store.OffsiteError, "Press Connect"):
            dest.size("F")

    @override_settings(GOOGLE_BACKUP_CLIENT_ID="platform", GOOGLE_BACKUP_CLIENT_SECRET="s")
    def test_the_platforms_google_client_needs_nothing_typed(self):
        c = Client()
        c.force_login(User.objects.create_user("tre", password="x", is_superuser=True))
        self.assertNotContains(c.get(reverse("offsite_backups")), "GDRIVE-client_id")
        page = c.post(reverse("offsite_backups"), {"action": "save", "kind": "GDRIVE"}, follow=True)
        self.assertContains(page, "ABCD-EFGH")


class MigrationTests(TestCase):
    def test_the_old_webdav_setting_carries_over(self):
        class Old:
            offsite_backup_url, offsite_backup_enabled = "https://c.example/b/", True
            offsite_backup_user, offsite_backup_password = "u", "p"

        class Apps:
            @staticmethod
            def get_model(app, name):
                if name == "SiteConfig":
                    m = mock.Mock()
                    m.objects.first.return_value = Old
                    return m
                return apps.get_model(app, name)
        importlib.import_module("core.migrations.0081_offsite_backups").carry_webdav_over(Apps, None)
        cfg = OffsiteBackup.get()
        self.assertTrue(cfg.enabled and cfg.recovery_key)
        self.assertEqual(store.destination(cfg).place, "c.example/b")
