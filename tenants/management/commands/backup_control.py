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


class Command(BaseCommand):
    help = "Back up the control database, encrypted, keeping the newest N copies."

    def add_arguments(self, parser):
        parser.add_argument("--out", default="")
        parser.add_argument("--keep", type=int, default=72)

    def handle(self, *args, **o):
        if "control" not in settings.DATABASES:
            raise CommandError("No control database is configured.")
        db = connections["control"].settings_dict
        out = Path(o["out"]) if o["out"] else (
            Path(settings.BASE_DIR).parent / "treasury_backups" / "control")
        out.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        engine = db["ENGINE"]
        if engine.endswith("sqlite3"):
            import sqlite3
            tmp = out / f".control-{stamp}.tmp"
            conn = connections["control"]
            conn.ensure_connection()
            dst = sqlite3.connect(os.fspath(tmp))
            conn.connection.backup(dst)
            dst.close()
            data = tmp.read_bytes()
            tmp.unlink()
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
        token = secrets.encrypt(base64.b64encode(data).decode("ascii"))
        path = out / (name + ".enc")
        path.write_text(token)
        os.chmod(path, 0o600)
        self.stdout.write(f"Wrote {path}")
        backups = sorted((p for p in out.iterdir()
                          if p.name.startswith("treasury-control-")),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[max(1, o["keep"]):]:
            old.unlink(missing_ok=True)


