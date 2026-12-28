"""Back up the control database (the list of churches and their settings).

    manage.py backup_control --out /home/oriokie/treasury_backups/control --keep 72

Meant for cron every hour. The dump is encrypted with the deployment key,
since it holds every church's database password. Decrypt with
tenants.secrets.decrypt, base64-decode, then load with mysql < file.
"""
import base64
import datetime as dt
import os
import subprocess
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from tenants import secrets
from core.services.backup_crypto import atomic_private_write
from core.services.backup import default_backup_root, prepare_backup_folder


class Command(BaseCommand):
    help = "Back up the control database, encrypted, keeping the newest N copies."

    def add_arguments(self, parser):
        parser.add_argument("--out", default="")
        parser.add_argument("--keep", type=int, default=72)

    def handle(self, *args, **o):
        if o["keep"] < 1:
            raise CommandError("--keep must be at least 1.")
        if "control" not in settings.DATABASES:
            raise CommandError("No control database is configured.")
        db = connections["control"].settings_dict
        out = Path(o["out"]) if o["out"] else default_backup_root() / "control"
        try:
            prepare_backup_folder(out)
        except RuntimeError as exc:
            raise CommandError(f"Backup failed: {exc}") from exc
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        engine = db["ENGINE"]
        if engine.endswith("sqlite3"):
            import sqlite3
            import tempfile
            # The control database holds every church's connection secrets.
            # Never create a raw dump in the output directory or leave one
            # behind when snapshotting/encryption fails.
            with tempfile.TemporaryDirectory(prefix="treasury-control-") as work:
                tmp = Path(work) / "database.sqlite3"
                conn = connections["control"]
                conn.ensure_connection()
                dst = sqlite3.connect(os.fspath(tmp))
                try:
                    conn.connection.backup(dst)
                finally:
                    dst.close()
                data = tmp.read_bytes()
            name = f"treasury-control-{stamp}.sqlite3"
        elif engine.endswith("mysql"):
            from core.services.backup import _mysql_tool, _write_mysql_defaults_file
            defaults = _write_mysql_defaults_file(db)
            try:
                proc = subprocess.run(
                    [_mysql_tool("mariadb-dump", "mysqldump"),
                     f"--defaults-extra-file={defaults}", "--single-transaction",
                     "--no-tablespaces", db["NAME"]],
                    capture_output=True, timeout=300)
            finally:
                os.unlink(defaults)
            if proc.returncode != 0:
                raise CommandError("Dump failed: "
                                   + proc.stderr.decode(errors="replace")[:300])
            data = proc.stdout
            name = f"treasury-control-{stamp}.sql"
        else:
            raise CommandError(f"Unsupported engine {engine}.")
        if not data:
            raise CommandError("Backup failed: the control database dump was empty.")
        token = secrets.encrypt(base64.b64encode(data).decode("ascii"))
        path = out / (name + ".enc")
        atomic_private_write(path, token.encode("ascii"))
        self.stdout.write(f"Wrote {path}")
        backups = sorted((p for p in out.iterdir()
                          if p.is_file() and p.name.startswith("treasury-control-")),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[o["keep"]:]:
            old.unlink(missing_ok=True)


