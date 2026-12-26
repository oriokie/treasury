import base64
import glob
import os
import tempfile
from unittest import mock

from django.test import TestCase, override_settings
from django.core.management import call_command
from django.core.management.base import CommandError


# A fake dump payload so the test exercises the command's encrypt/rotate/write
# logic without depending on snapshotting the (transactional) test database.
FAKE = (b"SQLite format 3\x00" + b"the-quick-brown-fox" * 50)


class BackupCommandTests(TestCase):
    def test_backup_writes_encrypted_and_rotates(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch("core.management.commands.backup_db.database_backup_bytes") as m:
            import itertools
            counter = itertools.count()
            # distinct filename each call so rotation has separate files
            m.side_effect = lambda: (f"treasury-backup-2026010{next(counter)}-000000.sqlite3", FAKE)
            for _ in range(3):
                call_command("backup_db", out=d, keep=2)
            files = sorted(glob.glob(os.path.join(d, "treasury-backup-*")))
            self.assertEqual(len(files), 2)                 # rotation kept 2
            self.assertTrue(all(f.endswith(".enc") for f in files))
            from core.fields import decrypt
            data = base64.b64decode(decrypt(open(files[-1]).read()))
            self.assertEqual(data, FAKE)                    # round-trips exactly

    def test_no_encrypt_flag_writes_raw(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch("core.management.commands.backup_db.database_backup_bytes") as m:
            m.return_value = ("treasury-backup-20260101-000000.sqlite3", FAKE)
            call_command("backup_db", out=d, keep=5, no_encrypt=True)
            files = glob.glob(os.path.join(d, "treasury-backup-*"))
            self.assertEqual(len(files), 1)
            self.assertFalse(files[0].endswith(".enc"))
            self.assertEqual(open(files[0], "rb").read(), FAKE)

    def test_backup_failure_returns_nonzero_for_cron_and_release(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch("core.management.commands.backup_db.database_backup_bytes") as m:
            m.side_effect = RuntimeError("no db")
            # Cron and release scripts must not mistake this for a backup.
            with self.assertRaisesMessage(CommandError, "Backup failed: no db"):
                call_command("backup_db", out=d)
            self.assertEqual(glob.glob(os.path.join(d, "treasury-backup-*")), [])

    @override_settings(ENCRYPTION_ENABLED=False)
    def test_backup_encryption_is_not_disabled_with_field_encryption(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch("core.management.commands.backup_db.database_backup_bytes",
                        return_value=("treasury-backup-test.sqlite3", FAKE)):
            call_command("backup_db", out=d)
            from pathlib import Path
            from core.services.backup import open_encrypted
            path = Path(d) / "treasury-backup-test.sqlite3.enc"
            self.assertTrue(path.read_bytes().startswith(b"enc1:"))
            recovered = open_encrypted(str(path))
            self.assertEqual(Path(recovered).read_bytes(), FAKE)

    def test_backup_is_private_even_with_permissive_umask(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch("core.management.commands.backup_db.database_backup_bytes",
                        return_value=("treasury-backup-test.sqlite3", FAKE)):
            previous = os.umask(0)
            try:
                call_command("backup_db", out=d, no_encrypt=True)
            finally:
                os.umask(previous)
            path = os.path.join(d, "treasury-backup-test.sqlite3")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_atomic_write_failure_preserves_previous_backup(self):
        from pathlib import Path
        from core.services.backup_crypto import atomic_private_write
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "treasury-backup-test.sqlite3.enc"
            path.write_bytes(b"previous successful backup")
            with mock.patch("core.services.backup_crypto.os.replace", side_effect=OSError("full disk")):
                with self.assertRaises(OSError):
                    atomic_private_write(path, b"new backup")
            self.assertEqual(path.read_bytes(), b"previous successful backup")
            self.assertEqual(list(Path(d).iterdir()), [path])

    def test_invalid_retention_cannot_delete_all_backups(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "treasury-backup-previous.sqlite3.enc"
            path.write_bytes(FAKE)
            for keep in (0, -1):
                with self.assertRaisesMessage(CommandError, "--keep must be at least 1"):
                    call_command("backup_db", out=d, keep=keep)
            self.assertEqual(path.read_bytes(), FAKE)

    def test_sibling_installations_cannot_share_default_backup_directory(self):
        from pathlib import Path
        from core.services.backup import default_backup_root
        with tempfile.TemporaryDirectory() as d:
            for name in ("treasury", "treasury-test"):
                root = Path(d) / name
                root.mkdir()
                with override_settings(BASE_DIR=root, TREASURY_BACKUP_DIR=""):
                    self.assertEqual(default_backup_root(), Path(d) / (name + "_backups"))

    def test_the_backup_folder_can_be_chosen(self):
        from pathlib import Path
        from core.services.backup import default_backup_root
        with tempfile.TemporaryDirectory() as d, \
                override_settings(TREASURY_BACKUP_DIR=d + "/chosen"), \
                mock.patch("core.management.commands.backup_db.database_backup_bytes",
                           return_value=("treasury-backup-1.sqlite3", FAKE)):
            self.assertEqual(default_backup_root(), Path(d) / "chosen")
            call_command("backup_db", stdout=mock.Mock())
            self.assertEqual([p.name for p in (Path(d) / "chosen").iterdir()],
                             ["treasury-backup-1.sqlite3.enc"])

    def test_a_folder_that_cannot_be_created_says_what_to_run(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Path, "mkdir", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch("core.management.commands.backup_db.database_backup_bytes") as dump:
            with self.assertRaisesMessage(CommandError, f"-m 700 {d}/treasury-test_backups"):
                call_command("backup_db", out=f"{d}/treasury-test_backups/alpha")
            dump.assert_not_called()

    def test_a_folder_of_someone_else_is_not_taken_over(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("os.access", return_value=False):
            with self.assertRaises(CommandError) as raised:
                call_command("backup_db", out=d)
        self.assertIn("TREASURY_BACKUP_DIR", str(raised.exception))
        self.assertNotIn("install -d", str(raised.exception))
