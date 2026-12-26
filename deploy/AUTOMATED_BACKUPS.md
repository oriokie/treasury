# Automated encrypted backups

> **Copies away from this server** are set up in the app, under **Settings →
> Backups**, and need no cron line of their own. See
> [docs/OFFSITE_BACKUPS.md](../docs/OFFSITE_BACKUPS.md). This page is about
> the nightly file kept **on** the server, which does not survive losing it.

The `backup_db` management command writes an **encrypted** database snapshot to a
directory off the web root, keeps the most recent N copies, and can email the
backup to an off-site address. Run it nightly from cron.

## What it does
- Dumps the database (mysqldump on the live server; a consistent snapshot on SQLite).
- Encrypts the dump with the app's Fernet key (`TREASURY_ENCRYPTION_KEY`, or the
  Django `SECRET_KEY` if that isn't set). The file is named `*.enc`, even when
  application-field encryption is disabled. The complete file is published
  atomically with permissions 0600.
- Rotates: keeps the newest `--keep` files (at least one), deletes older ones.
  A dump failure exits nonzero; it must not let a deployment continue without
  a safety backup.
- Optionally emails the backup to `SiteConfig.backup_email` (Settings field).

Without `--out`, each installation uses a separate sibling directory named
`<app-directory>_backups`. The usual `treasury` installation retains its existing
`treasury_backups` path; a sibling `treasury-test` app uses `treasury-test_backups`.
To keep them somewhere else, set `TREASURY_BACKUP_DIR` to a full path in `.env`
and restart the app. The nightly backup, updates, the console's Health page, the
test restore and the off-server copy all use it, so prefer it to `--out`: a
backup written with `--out` to another folder isn't seen by the console.

The installer creates the folder. For an existing copy that was never
installed with it, run `sudo bash deploy/backup_folder.sh` once. It never changes
a folder that is already there. If the app can't write to its folder, backups and
updates stop and show the command to run.

If you configured explicit backup paths, keep those separate too. Do not copy
or delete old paths until you have identified which installation owns them.

## Before a release
The single-church updater and `update.sh` run `manage.py backup_db --pre-release`
before fetching the new code. The command takes an encrypted local snapshot of
the configured database without contacting external services. The deployment
account needs write access to the backup directory and the matching database
dump tool for MySQL, MariaDB or PostgreSQL. A failed or empty dump stops the
update.

For a multi-church release, use `deploy/release.sh`. Its pre-release backups
include suspended churches because the migration also covers them. The separate
control database backup is required too. On the first upgrade from an older
version, verify your backups independently before starting because the scripts
that run before the pull still belong to the installed version.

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

For PostgreSQL, newly created dumps include the drop statements needed to restore
existing objects. Restores stop at the first SQL error and run in a transaction;
older create-only dumps may need to be restored into a fresh, empty database.
MySQL DDL may commit before later failures, so retain the pre-restore safety
dump and plan a maintenance window for recovery. Never test a restore on live
books: use an isolated scratch database.

Each restore reserves a unique private safety file. SQLite snapshots are kept
beside the database and include committed writes from its WAL. Stop other
workers and connections before replacing the database. SQL safety dumps are
kept in the system temporary directory. These rollback files hold readable
data. Secure them and remove them after recovery has been verified.

## Verify it's working
After adding the cron line, run it once by hand and confirm a `*.enc` file
appears in the backup directory and `backup.log` shows "Wrote …". Check again the
next morning that the scheduled run produced a fresh file.

### Restore permissions

On shared installations, ask the platform operator to restore a trusted
backup offline. The tenant settings page cannot submit database restores,
including encrypted or zipped dumps. On a dedicated MySQL, MariaDB or
PostgreSQL installation the operator must be a Django superuser to submit
a restore through the web interface. Single-site SQLite keeps its existing
treasurer permission. Confirm the source and destination before restoring,
keep an independent rollback copy, and pause writers for the maintenance
window. Test the recovery on a disposable installation first.
