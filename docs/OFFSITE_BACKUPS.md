# Off-server backups

A backup on the same server as the app is lost with the server. **Settings →
Backups** sends a full copy (the database and every uploaded file) somewhere
else each night. Each church sets up its own.

## Where copies can go

| Destination | What to enter | Notes |
|---|---|---|
| Google Drive | A Google client ID and secret, then a code typed at Google | See below. The app can only see files it made |
| Backblaze B2 | Bucket, endpoint, keyID, applicationKey | Use an application key made for that bucket. The master key does not work |
| Amazon S3 | Bucket, region, access key, secret key | Also Wasabi, Cloudflare R2, DigitalOcean and MinIO: fill in "Service address" |
| Another server | Address, user name, password or private key, folder | SFTP. The server's identity is remembered, and a different one is refused |
| Nextcloud / WebDAV | Folder address, user name, app password | The setting that existed before this page carries over to here |

The key or user needs to read, write and delete in that one place, nothing more.

**Save and test** sends a small file, reads it back and deletes it.

### Google Drive

Google needs an app to be registered once:

1. At console.cloud.google.com, make a project and switch on the Google Drive API.
2. Under Google Auth Platform, choose **External** and then **Publish app**. An
   app left in Testing loses its access every 7 days.
3. Under Clients, make one of type **TVs and Limited Input devices**.

Put its ID and secret in the server's `.env` as `GOOGLE_BACKUP_CLIENT_ID` and
`GOOGLE_BACKUP_CLIENT_SECRET`, and every church on the server only presses
Save and test and types a code. Left out, each church enters its own. The
sign-in needs no return address, so it works at any church's web address.

## The recovery key

Copies are encrypted before they leave (AES-256-GCM, `core/services/backup_crypto.py`)
with a **recovery key** that belongs to the church, not with the server's
`TREASURY_ENCRYPTION_KEY`, which would be lost with the server. Nightly copies
cannot be switched on until the treasurer says the key is saved elsewhere.

Without the key a copy cannot be opened by anyone. With it, a copy opens
completely: it also holds the saved passwords, API keys and two-factor secrets,
so that nobody is locked out after a move to a new server.

## What happens each night

`manage.py run_jobs` (the every-minute cron job) makes the copy once the chosen
hour has passed. If cron was down at that hour, it goes when cron is back.
`backup_db` also sends one that is due. Then:

- the size at the destination is compared with what was sent;
- the first copy at a new place, and one a month after that, is downloaded,
  decrypted and read right through;
- copies beyond the number to keep are deleted. Only files the app recorded
  sending are touched.

A failure is tried three times, 20 and 40 minutes apart. After the third,
treasurers get a notification, and a text if error alerts are on.

A **clone** of the database (a training site, say) does not send: it would
delete the live system's copies. The page says it is paused and has a button
for when it really is the live system, such as after moving to a new server. A copy
is told apart by the server's name, the app's folder and the database. Where the
server's name changes by itself (containers), set `TREASURY_INSTALLATION_ID`.
A whole server cloned under the same name is not noticed: switch its nightly
backup off.

## Restoring

On the same server or a new one: install the app, sign in, open **Settings →
About & updates → Restore from backup**, choose the `.zip.enc` file, type the
recovery key and `RESTORE`. The new server must use the same kind of database
as the old one. Then open Settings → Backups and confirm it is the live system.

If the file is too large for the web server to accept, `manage.py
decrypt_backup FILE.zip.enc` opens it on the command line. The result holds the
database in `database/`, the uploaded files in `media/`, and
`credentials.json` with readable passwords, so delete it when finished.

## Limits

- One file of up to 5 GB on S3 and Backblaze. Leave uploaded files out, or use
  another destination, beyond that.
- Making a copy needs free space in the server's temp folder of about twice the
  copy's size.
