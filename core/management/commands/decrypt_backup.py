"""Open an off-server backup without the web page.

    manage.py decrypt_backup treasury-full-backup-20260101-020000.zip.enc --out backup.zip

Asks for the recovery key. Needs no database, so it works on any computer with
the app's code, for instance when a backup is too large to upload through the
Restore page. The .zip holds the database (database/) and the files (media/),
and credentials.json with readable passwords: delete it when done.
"""
import getpass
import os

from django.core.management.base import BaseCommand, CommandError

from core.services.backup_crypto import BackupKeyError, decrypt_file


class Command(BaseCommand):
    help = "Decrypt an off-server backup with its recovery key."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("file")
        parser.add_argument("--out", help="Where to write it (default: the name without .enc).")

    def handle(self, *args, **opts):
        src = opts["file"]
        out = opts["out"] or (src[:-4] if src.endswith(".enc") else src + ".zip")
        if os.path.exists(out):
            raise CommandError(f"{out} already exists.")
        key = os.environ.get("TREASURY_RECOVERY_KEY") or getpass.getpass("Recovery key: ")
        old = os.umask(0o077)
        try:
            decrypt_file(src, out + ".part", key)
            os.replace(out + ".part", out)
        except (BackupKeyError, OSError) as exc:
            if os.path.exists(out + ".part"):
                os.unlink(out + ".part")
            raise CommandError(str(exc))
        finally:
            os.umask(old)
        self.stdout.write(self.style.SUCCESS(f"Wrote {out}"))
