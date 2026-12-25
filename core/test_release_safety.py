"""Checks for backup completeness, recoverability and health notifications."""
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

from console import ops
from console.models import PlatformSettings
from core.services import backup


class ReleaseSafetyTests(SimpleTestCase):
    @override_settings(DEFAULT_FROM_EMAIL="sender@example.invalid")
    def test_unhealthy_platform_sends_email_and_records_success(self):
        config = mock.Mock(alert_email="alerts@example.invalid", last_health_alert=None)
        failure = {"name": "Backup", "ok": False, "detail": "Missing"}
        with (
            mock.patch.object(PlatformSettings, "get", return_value=config),
            mock.patch.object(ops, "health", return_value=[failure]),
            mock.patch("django.core.mail.send_mail", return_value=1) as send,
        ):
            self.assertEqual(ops.alert_if_unhealthy(force=True), [failure])
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], "sender@example.invalid")
        self.assertEqual(send.call_args.args[3], [config.alert_email])
        self.assertIsNotNone(config.last_health_alert)
        config.save.assert_called_once()

    def test_inaccessible_media_subdirectory_aborts_full_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "media"
            receipts = root / "receipts"
            receipts.mkdir(parents=True)
            (receipts / "receipt.txt").write_text("test receipt")
            (root / "public.txt").write_text("readable")
            scandir = os.scandir

            def deny_receipts(path):
                if os.fspath(path) == str(receipts):
                    raise PermissionError("cannot enumerate receipts")
                return scandir(path)

            with (
                override_settings(MEDIA_ROOT=str(root)),
                mock.patch("tenants.storage.church_media_root", return_value=str(root)),
                mock.patch.object(backup, "database_backup_bytes",
                                  return_value=("books.sqlite3", b"demo")),
                mock.patch.object(backup, "_table_counts", return_value={}),
                mock.patch.object(backup, "connection_engine", return_value="sqlite3"),
                mock.patch("os.scandir", side_effect=deny_receipts),
                self.assertRaises((RuntimeError, OSError)),
            ):
                backup.full_backup_archive(include_files=True, folder=folder)
            self.assertFalse(list(Path(folder).glob("*.zip")))

    def test_same_second_restores_retain_both_safety_snapshots(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.sql"
            source.write_text("-- disposable sample\nSELECT 1;\n")

            def simulate_tool(cmd, **kwargs):
                if "stdout" in kwargs:
                    kwargs["stdout"].write(cmd[-1].encode("ascii"))
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with (
                mock.patch("subprocess.run", side_effect=simulate_tool),
                mock.patch("tempfile.tempdir", folder),
            ):
                for name, engine in (("demo1", "postgresql"), ("demo2", "mysql")):
                    ok, detail = backup._restore_database_file(
                        str(source), "django.db.backends." + engine,
                        {"NAME": name, "USER": "dummy"}, "20261225-120000", None
                    )
                    self.assertTrue(ok, detail)
            saved = list(Path(folder).glob("treasury-pre-restore-*.sql"))
            self.assertCountEqual([p.read_bytes() for p in saved], [b"demo1", b"demo2"])
            for snapshot in saved:
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)

    def test_sqlite_rollback_snapshots_are_distinct_and_include_wal(self):
        from contextlib import closing
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "books.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE sample (value INTEGER)")
                names = []
                for value in (1, 2):
                    db.execute("INSERT INTO sample VALUES (?)", [value])
                    db.commit()
                    names.append(backup._safety_snapshot("fixed", sqlite_path=path))
                self.assertNotEqual(*names)
                for count, name in enumerate(names, 1):
                    with closing(sqlite3.connect(name)) as snapshot:
                        actual = snapshot.execute("SELECT COUNT(*) FROM sample").fetchone()[0]
                    self.assertEqual(actual, count)
                    self.assertEqual(Path(name).stat().st_mode & 0o777, 0o600)

    def test_empty_safety_dump_prevents_restore(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch("tempfile.tempdir", folder):
            source = Path(folder) / "source.sql"
            source.write_text("-- sample")
            with mock.patch("subprocess.run") as run, self.assertRaisesMessage(
                    RuntimeError, "safety backup was empty"):
                backup._restore_database_file(
                    str(source), "django.db.backends.postgresql",
                    {"NAME": "demo", "USER": "dummy"}, "fixed", None)
            run.assert_called_once()
            self.assertEqual(list(Path(folder).iterdir()), [source])

    def test_mysql_timeout_identifies_the_retained_snapshot(self):
        def simulate(cmd, **kwargs):
            if "stdout" in kwargs:
                kwargs["stdout"].write(b"original")
                return subprocess.CompletedProcess(cmd, 0)
            raise subprocess.TimeoutExpired(cmd, 600)

        with tempfile.TemporaryDirectory() as folder, mock.patch("tempfile.tempdir", folder):
            source = Path(folder) / "source.sql"
            source.write_text("-- sample")
            with mock.patch("subprocess.run", side_effect=simulate):
                ok, detail = backup._restore_database_file(
                    str(source), "django.db.backends.mysql",
                    {"NAME": "demo", "USER": "dummy"}, "fixed", None)
            self.assertFalse(ok)
            self.assertIn("may already have changed", detail)
            snapshot, = Path(folder).glob("treasury-pre-restore-*.sql")
            self.assertIn(str(snapshot), detail)
            self.assertEqual(snapshot.read_bytes(), b"original")

    def test_release_dumps_the_configured_server_database_without_offsite_access(self):
        import io
        from django.db import connection
        for engine in ("mysql", "postgresql"):
            db = {"ENGINE": "django.db.backends." + engine, "USER": "dummy",
                  "NAME": "demo_" + engine}
            with (
                self.subTest(engine=engine),
                tempfile.TemporaryDirectory() as folder,
                mock.patch.object(connection, "settings_dict", db),
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, b"-- dump", b"")) as run,
                mock.patch("core.management.commands.backup_db.Command._offsite") as offsite,
            ):
                call_command("backup_db", "--pre-release", out=folder, stdout=io.StringIO())
                offsite.assert_not_called()
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][-1], db["NAME"])
                path, = Path(folder).glob("treasury-backup-*.sql.enc")
                self.assertEqual(Path(backup.open_encrypted(str(path))).read_bytes(), b"-- dump")

    def test_empty_release_dump_never_replaces_a_backup(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch(
                "core.management.commands.backup_db.database_backup_bytes",
                return_value=("treasury-backup-test.sql", b"")):
            previous = Path(folder) / "treasury-backup-test.sql.enc"
            previous.write_bytes(b"old")
            with self.assertRaisesMessage(CommandError, "empty"):
                call_command("backup_db", "--pre-release", out=folder)
            self.assertEqual(previous.read_bytes(), b"old")

    def test_multi_church_release_refuses_to_back_up_only_the_home_database(self):
        with mock.patch("tenants.context.multi_church", return_value=True), \
                self.assertRaisesMessage(CommandError, "deploy/release.sh"):
            call_command("backup_db", "--pre-release")

    def test_shell_updates_stop_before_fetch_on_failed_backup(self):
        root = Path(__file__).resolve().parent.parent
        for script, expected in (
            ("update.sh", "manage.py backup_db --pre-release"),
            ("deploy/release.sh", "manage.py each_church backup_db --pre-release --keep 30"),
        ):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as folder:
                # Run a copy in an empty directory. Only a stub "python" and
                # "dirname" are on PATH, so no real deployment can run.
                path = Path(folder) / script
                path.parent.mkdir(exist_ok=True)
                path.write_bytes((root / script).read_bytes())
                (Path(folder) / "dirname").symlink_to("/usr/bin/dirname")
                stub = Path(folder) / "python"
                stub.write_text('#!/bin/sh\necho "$*"\nexit 37\n')
                stub.chmod(0o700)
                result = subprocess.run(["/bin/bash", str(path)], cwd=folder,
                                        env={"PATH": folder}, text=True,
                                        capture_output=True)
                self.assertEqual(result.returncode, 37, result.stderr)
                self.assertEqual(result.stdout.splitlines()[-1], expected)
