# Automated encrypted backups

> **Copies away from this server** are set up in the app, under **Settings →
> Backups**, and need no cron line of their own. See
> [docs/OFFSITE_BACKUPS.md](../docs/OFFSITE_BACKUPS.md). This page is about
> the nightly file kept **on** the server, which does not survive losing it.

The `backup_db` management command writes an **encrypted** database snapshot to a
directory off the web root, keeps the most recent N copies, and can email the
backup to an off-site address. Run it nightly from cron.

## What it does
- Dumps the database (mysqldump on the live server; the raw file on SQLite).
- Encrypts the dump with the app's Fernet key (`TREASURY_ENCRYPTION_KEY`, or the
  Django `SECRET_KEY` if that isn't set). The file is named `*.enc`.
- Rotates: keeps the newest `--keep` files, deletes older ones.
- Optionally emails the backup to `SiteConfig.backup_email` (Settings field).

## Important: keep the encryption key safe
The `.enc` backups can only be restored by a system that has the **same**
`TREASURY_ENCRYPTION_KEY` / `SECRET_KEY`. Record that key somewhere safe and
separate from the backups themselves. If you lose the key, the encrypted backups
cannot be opened. (Use `--no-encrypt` only if you are storing the dumps somewhere
already secure and accept that they are then plaintext.)

## Cron setup (cPanel → Cron Jobs, or crontab -e)
Nightly at 02:30, keep 30 days, email off-site:

    30 2 * * * cd /home/oriokie/apps/treasury && .venv/bin/python manage.py backup_db --out /home/oriokie/treasury_backups --keep 30 --email >> /home/oriokie/treasury_backups/backup.log 2>&1

Set the off-site address in the app: **Settings → backup email** (comma-separate
several). Email also requires the app's email settings to be configured.

## Restoring an encrypted backup
On the same server, choose the `.enc` file at **Settings → About & updates →
Restore from backup**. It opens with the server's own key. On a server with a
different key it cannot be opened: use an off-server copy there.

## Verify it's working
After adding the cron line, run it once by hand and confirm a `*.enc` file
appears in the backup directory and `backup.log` shows "Wrote …". Check again the
next morning that the scheduled run produced a fresh file.
