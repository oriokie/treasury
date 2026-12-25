"""The platform's nightly off-server copy, and the health check on the
backup of the list of churches."""
import datetime as dt
import io
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from console import offsite_copy, ops
from console.models import OffsiteCopy, PlatformSettings
from console.tests import PLATFORM, clean_control, make_staff, staff_client
from core.services.offsite_storage import Kind, OffsiteError, S3Destination
from tenants import context
from tenants.models import Church


class FakeS3(S3Destination):
    """Keeps what it is sent in a dict, instead of sending it anywhere."""
    store = {}
    short_by = 0
    refuse = False

    def put(self, path, name):
        if self.refuse:
            raise OffsiteError("the bucket said no")
        with open(path, "rb") as fh:
            FakeS3.store[name] = fh.read()
        return f"remote/{name}"

    def size(self, remote_id):
        data = FakeS3.store.get(remote_id.split("/", 1)[1])
        return None if data is None else len(data) - FakeS3.short_by

    def get(self, remote_id, out):
        out.write(FakeS3.store[remote_id.split("/", 1)[1]])

    def delete(self, remote_id):
        FakeS3.store.pop(remote_id.split("/", 1)[1], None)


class ControlCase(TransactionTestCase):
    """The control database only; the church database is flushed from the
    home connection, as no church is selected."""
    databases = {"default", "control"}

    @classmethod
    def _fixture_setup(cls):
        with context.home_database():
            super()._fixture_setup()

    def _fixture_teardown(self):
        with context.home_database():
            super()._fixture_teardown()


S3_DETAILS = {"bucket": "treasury-copies", "region": "eu-west-1", "access_key": "AKIA1",
              "secret_key": "s3cr3t", "folder": "", "endpoint": ""}


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class OffsiteCopyTests(ControlCase):
    def setUp(self):
        clean_control()
        OffsiteCopy.objects.using("control").all().delete()
        FakeS3.store, FakeS3.short_by, FakeS3.refuse = {}, 0, False
        patcher = mock.patch.dict(offsite_copy.DESTINATIONS, {Kind.S3: FakeS3})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(tempfile.mkdtemp(prefix="offsite-copy-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        root = mock.patch.object(ops, "BACKUP_ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)
        for code in ("grace", "hope"):
            Church.objects.using("control").create(code=code, name=code.title(),
                                                   db_name=str(self.root / f"{code}.db"))
        Church.objects.using("control").create(code="grace-training", name="Grace (training)",
                                               db_name=str(self.root / "t.db"), is_training=True)
        self.write("control", "treasury-control-20261224-010000.sql.enc", b"enc1:control")
        self.write("grace", "treasury-backup-grace-20261224-023000.sqlite3.enc", b"enc1:grace!")
        self.write("hope", "treasury-backup-hope-20261224-023000.sqlite3.enc", b"enc1:hope")
        self.write("grace-training", "treasury-backup-grace-training-1.sqlite3.enc", b"enc1:no")

    def write(self, folder, name, data, age_hours=0):
        path = self.root / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        stamp = (timezone.now() - dt.timedelta(hours=age_hours)).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def set_up_s3(self):
        ps = PlatformSettings.get()
        offsite_copy.save(ps, Kind.S3, S3_DETAILS)
        return PlatformSettings.get()

    def checks(self):
        return {c["name"]: c for c in ops.health()}

    def test_nothing_set_up_is_a_problem_on_the_health_page(self):
        check = self.checks()["Off-server copy of the backups"]
        self.assertFalse(check["ok"])
        self.assertIn("Not set up", check["detail"])
        ok, detail = offsite_copy.run()
        self.assertFalse(ok)
        self.assertIn("No off-server destination", detail)

    def test_the_newest_backups_are_sent_once_and_checked(self):
        ps = self.set_up_s3()
        # an older backup of grace is not sent: only the newest
        self.write("grace", "treasury-backup-grace-20261223-023000.sqlite3.enc", b"enc1:old",
                   age_hours=24)
        ok, detail = offsite_copy.run(ps)
        self.assertTrue(ok, detail)
        self.assertEqual(sorted(FakeS3.store), [
            "control--treasury-control-20261224-010000.sql.enc",
            "grace--treasury-backup-grace-20261224-023000.sqlite3.enc",
            "hope--treasury-backup-hope-20261224-023000.sqlite3.enc"])
        self.assertIn("3 sent", detail)
        self.assertTrue(self.checks()["Off-server copy of the backups"]["ok"])
        # the next night, nothing new: nothing is sent again
        ok, detail = offsite_copy.run(PlatformSettings.get())
        self.assertTrue(ok, detail)
        self.assertIn("0 sent; 3 already there", detail)
        self.assertEqual(OffsiteCopy.objects.using("control").count(), 3)

    def test_a_new_bucket_gets_every_newest_backup_again(self):
        ps = self.set_up_s3()
        self.assertTrue(offsite_copy.run(ps)[0])
        # a new password for the same bucket is the same place
        offsite_copy.save(ps, Kind.S3, {**S3_DETAILS, "secret_key": "n3w"})
        ok, detail = offsite_copy.run(PlatformSettings.get())
        self.assertIn("0 sent; 3 already there", detail)
        # another bucket is not: everything goes there too
        offsite_copy.save(ps, Kind.S3, {**S3_DETAILS, "bucket": "new-bucket"})
        ok, detail = offsite_copy.run(PlatformSettings.get())
        self.assertTrue(ok, detail)
        self.assertIn("3 sent", detail)
        self.assertEqual(OffsiteCopy.objects.using("control").count(), 6)

    def test_plaintext_or_mislabelled_backups_are_never_uploaded(self):
        ps = self.set_up_s3()
        for name in ("treasury-backup-grace-20261225-023000.sqlite3",
                     "treasury-backup-grace-20261226-023000.sqlite3.enc"):
            # Remove the prior backup to avoid relying on mtime resolution.
            shutil.rmtree(self.root / "grace")
            self.write("grace", name, b"private church books")
            ok, detail = offsite_copy.run(ps)
            self.assertFalse(ok)
            self.assertIn("not encrypted", detail)
            self.assertFalse(any(key.startswith("grace--") for key in FakeS3.store))

    def test_case_sensitive_destination_paths_are_kept_distinct(self):
        ps = self.set_up_s3()
        offsite_copy.save(ps, Kind.S3, {**S3_DETAILS, "folder": "Copies"})
        before = offsite_copy.place_key(ps)
        offsite_copy.save(ps, Kind.S3, {**S3_DETAILS, "folder": "copies"})
        self.assertNotEqual(before, offsite_copy.place_key(ps))

    def test_a_copy_that_arrives_short_is_a_problem(self):
        ps = self.set_up_s3()
        FakeS3.short_by = 1
        ok, detail = offsite_copy.run(ps)
        self.assertFalse(ok)
        self.assertIn("arrived of", detail)
        self.assertEqual(OffsiteCopy.objects.using("control").count(), 0)
        check = self.checks()["Off-server copy of the backups"]
        self.assertFalse(check["ok"])
        self.assertIn("Went wrong", check["detail"])

    def test_old_copies_are_tidied_but_never_the_newest_of_a_church(self):
        ps = self.set_up_s3()
        now = timezone.now()
        long_ago = now - dt.timedelta(days=ps.offsite_keep_days + 5)
        for name, source in (("grace--old.enc", "grace"), ("hope--only.enc", "hope")):
            FakeS3.store[name] = b"x"
            OffsiteCopy.objects.using("control").create(
                name=name, source=source, kind=Kind.S3, place=offsite_copy.place_key(ps),
                remote_id=f"remote/{name}", size=1, sent_at=long_ago)
        # hope's backup on the server is missing tonight, so its old copy is
        # still its newest and must stay
        shutil.rmtree(self.root / "hope")
        ok, detail = offsite_copy.run(ps, now=now)
        self.assertTrue(ok, detail)
        self.assertNotIn("grace--old.enc", FakeS3.store)
        self.assertIn("hope--only.enc", FakeS3.store)
        self.assertFalse(OffsiteCopy.objects.using("control").filter(name="grace--old.enc")
                         .exists())

    def test_the_command_fails_loudly_and_alerts(self):
        self.set_up_s3()
        FakeS3.refuse = True
        with mock.patch.object(ops, "alert_if_unhealthy") as alert, \
                self.assertRaises(CommandError):
            call_command("platform", "offsite-copy", "--alert", stdout=io.StringIO())
        alert.assert_called_once_with(force=True)
        self.assertIn("the bucket said no", PlatformSettings.get().last_offsite_detail)

    def test_details_are_encrypted_and_a_blank_secret_keeps_the_saved_one(self):
        ps = self.set_up_s3()
        self.assertNotIn("s3cr3t", ps.offsite_config)
        offsite_copy.save(ps, Kind.S3, {**S3_DETAILS, "secret_key": ""})
        self.assertEqual(offsite_copy.options(PlatformSettings.get())["secret_key"], "s3cr3t")
        with self.assertRaises(offsite_copy.CopyError):
            offsite_copy.save(ps, Kind.S3, {**S3_DETAILS, "bucket": ""})
        with self.assertRaises(offsite_copy.CopyError):
            offsite_copy.save(ps, Kind.GDRIVE, {})

    def test_details_saved_under_another_key_ask_to_be_entered_again(self):
        ps = self.set_up_s3()
        with override_settings(ENCRYPTION_KEY="a-different-key-entirely"):
            ps = PlatformSettings.get()
            with self.assertRaisesRegex(offsite_copy.CopyError, "Enter them again"):
                offsite_copy.destination(ps)

    def test_the_console_page_saves_tests_and_sends(self):
        console = staff_client(make_staff())
        self.assertContains(console.get("/console/settings/offsite/"), "Amazon S3")
        r = console.post("/console/settings/offsite/", {
            "action": "save", "kind": Kind.S3, "keep_days": "14",
            **{f"S3-{k}": v for k, v in S3_DETAILS.items()}})
        self.assertEqual(r.status_code, 302)
        ps = PlatformSettings.get()
        self.assertEqual((ps.offsite_kind, ps.offsite_keep_days), (Kind.S3, 14))
        self.assertIsNotNone(ps.offsite_tested_at)
        console.post("/console/settings/offsite/", {"action": "run"})
        self.assertEqual(OffsiteCopy.objects.using("control").count(), 3)
        page = console.get("/console/settings/offsite/")
        self.assertContains(page, "Leave blank to keep it")
        self.assertNotContains(page, "s3cr3t")
        # someone who is not an owner can look, not change
        before = PlatformSettings.get().last_offsite_copy
        helper = staff_client(make_staff("helper", owner=False))
        self.assertEqual(helper.get("/console/settings/offsite/").status_code, 200)
        r = helper.post("/console/settings/offsite/", {"action": "run"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(PlatformSettings.get().last_offsite_copy, before)


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class ControlBackupHealthTests(ControlCase):
    def setUp(self):
        clean_control()
        self.root = Path(tempfile.mkdtemp(prefix="control-backup-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def check(self):
        with mock.patch.object(ops, "BACKUP_ROOT", self.root):
            return {c["name"]: c for c in ops.health()}["Backup of the list of churches"]

    def test_missing_old_and_fresh(self):
        self.assertFalse(self.check()["ok"])
        path = self.root / "control" / "treasury-control-20261201-000000.sql.enc"
        path.parent.mkdir(parents=True)
        path.write_text("x")
        old = (timezone.now() - dt.timedelta(hours=ops.BACKUP_STALE_HOURS + 1)).timestamp()
        os.utime(path, (old, old))
        self.assertFalse(self.check()["ok"])
        os.utime(path, None)
        self.assertTrue(self.check()["ok"])
