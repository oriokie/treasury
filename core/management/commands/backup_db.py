"""
Automated, encrypted database backup — for a nightly cron job.

Writes an encrypted snapshot to a directory off the web root, keeps the most
recent N copies (rotating older ones away), and optionally emails the backup to
an off-site address so a server failure never loses the books.

Copies kept on another service (Google Drive, Backblaze, Amazon S3, another
server) are set up in Settings -> Backups and normally sent by run_jobs. This
command sends one too when tonight's has not gone yet.

Usage (typical cron line, 02:30 nightly):
    30 2 * * *  cd /home/oriokie/apps/treasury && \
        .venv/bin/python manage.py backup_db --out ~/treasury_backups --keep 30 --email

Flags:
    --out DIR     where to write backups (default: TREASURY_BACKUP_DIR
                  in .env, or else sibling <app-name>_backups)
    --keep N      how many recent backups to retain (default 30)
    --pre-release  make a local encrypted snapshot before changing a database
    --offsite     send an off-server copy now unless tonight's has already gone
    --email       also email the backup to SiteConfig.backup_email if set
    --no-encrypt  write the raw dump (NOT recommended; default is encrypted)
    --with-files  write the full backup (.zip of the database AND every
                  uploaded file — receipts, slips, statements, documents),
                  the same archive Settings → Download full backup gives.
                  Larger; mind mailbox limits if combined with --email.
"""
import datetime as dt
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core.services.backup import (
    database_backup_bytes, default_backup_root, full_backup_bytes, prepare_backup_folder,
)
from core.services.backup_crypto import atomic_private_write, encrypt_local_backup


class Command(BaseCommand):
    help = "Write an encrypted, rotated database backup (for a cron job)."

    def add_arguments(self, parser):
        parser.add_argument("--out", default=None,
                            help="Directory to write backups to.")
        parser.add_argument("--keep", type=int, default=30,
                            help="Number of recent backups to retain.")
        parser.add_argument("--pre-release", action="store_true",
                            help="Write an encrypted local snapshot without contacting "
                                 "off-server services.")
        parser.add_argument("--email", action="store_true",
                            help="Also email the backup off-site if configured.")
        parser.add_argument("--offsite", action="store_true",
                            help="Also send the off-server copy now, unless tonight's "
                                 "has already gone.")
        parser.add_argument("--no-encrypt", action="store_true",
                            help="Write the raw dump instead of encrypting it.")
        parser.add_argument("--with-files", action="store_true",
                            help="Back up uploaded files too (full backup .zip).")

    def handle(self, *args, **opts):
        if opts["keep"] < 1:
            raise CommandError("--keep must be at least 1.")
        out_dir = Path(opts["out"]) if opts["out"] else default_backup_root()
        from tenants.context import current_code, multi_church
        if opts["pre_release"]:
            if opts["no_encrypt"] or opts["email"] or opts["offsite"]:
                raise CommandError("--pre-release requires an encrypted local backup.")
            if multi_church() and not current_code():
                raise CommandError("Use deploy/release.sh for a multi-church installation.")
        if current_code():
            # multi-church: a folder per church, so --keep rotates only this
            # church's backups and never deletes another church's
            out_dir = out_dir / current_code()
        try:
            prepare_backup_folder(out_dir)
            if opts.get("with_files"):
                filename, data = full_backup_bytes()
            else:
                filename, data = database_backup_bytes()
        except RuntimeError as e:
            raise CommandError(f"Backup failed: {e}") from e
        if not data:
            raise CommandError("Backup failed: the database dump was empty.")

        encrypted = not opts["no_encrypt"]
        if encrypted:
            data_out = encrypt_local_backup(data)
            filename = filename + ".enc"
        else:
            data_out = data

        path = out_dir / filename
        atomic_private_write(path, data_out)
        size_kb = len(data_out) / 1024
        self.stdout.write(self.style.SUCCESS(
            f"Wrote {path} ({size_kb:,.0f} KB){' [encrypted]' if encrypted else ''}"))

        self._rotate(out_dir, opts["keep"])

        if opts["email"]:
            self._email(path, filename, encrypted=encrypted)

        if not opts["pre_release"]:
            self._offsite(force=opts["offsite"])

    def _offsite(self, force):
        from core.models import OffsiteBackup, OffsiteRun
        from core.services import offsite
        cfg = OffsiteBackup.objects.filter(pk=1).first()
        if cfg is None or not cfg.enabled:
            if force:
                self.stdout.write(self.style.WARNING(
                    "Off-server backup is not switched on (Settings -> Backups)."))
            return
        if force and not OffsiteRun.objects.filter(
                status=OffsiteRun.Status.DONE,
                created_at__gte=offsite.last_slot(cfg)).exists():
            offsite.queue(cfg, OffsiteRun.Trigger.NIGHTLY)
        run = offsite.tick()
        if run is None:
            return
        if run.status == OffsiteRun.Status.DONE:
            self.stdout.write(self.style.SUCCESS(f"Off-server: sent {run.filename} to {run.place}"))
        else:
            self.stdout.write(self.style.WARNING(f"Off-server: failed. {run.detail}"))

    def _rotate(self, out_dir, keep):
        backups = sorted(
            [p for p in out_dir.iterdir()
             if p.is_file() and p.name.startswith(
                 ("treasury-backup-", "treasury-full-backup-"))],
            key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[keep:]:
            try:
                old.unlink()
                self.stdout.write(f"Rotated out old backup: {old.name}")
            except OSError:
                pass

    def _email(self, path, filename, *, encrypted):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        to = getattr(cfg, "backup_email", "") or ""
        if not to:
            self.stdout.write(self.style.WARNING(
                "No backup email configured (Settings → set a backup email); "
                "skipping email."))
            return
        try:
            from django.core.mail import EmailMessage
            from core.services.email import _connection, own_configured
            stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            kwargs = {}
            if own_configured(cfg):
                kwargs["connection"] = _connection(cfg)
                kwargs["from_email"] = cfg.email_from
            msg = EmailMessage(
                subject=f"{cfg.church_name or 'Treasury'} backup — {stamp}",
                body=("Automated database backup attached. Keep this file safe; "
                      + ("it is encrypted with the application key and can only be "
                         "opened with that key." if encrypted else
                         "it is NOT encrypted and contains confidential records.")),
                to=[t.strip() for t in to.split(",") if t.strip()], **kwargs)
            msg.attach(filename, path.read_bytes(), "application/octet-stream")
            msg.send(fail_silently=False)
            self.stdout.write(self.style.SUCCESS(f"Backup emailed to {to}."))
        except Exception as e:  # email must never crash the backup itself
            self.stderr.write(self.style.WARNING(f"Could not email backup: {e}"))
