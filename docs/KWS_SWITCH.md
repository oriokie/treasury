# Switching KWS to multi-church mode (SaaS plan, phase 3)

This guide moves the live KWS installation on the current cPanel/WHM server
to multi-church mode, and adds the KWS training copy. KWS's database is not
copied, renamed or changed: it becomes the first church as it is. Rollback
is one setting.

Paths and names below are the ones in `deploy/RUNBOOK_kws.oriokie.com.md`:
the app is in `/home/oriokie/apps/treasury`, the cPanel account is `tutoress`,
and gunicorn listens on `127.0.0.1:8000`. Commands run from the app folder
with the virtualenv active.

## 0. Before you start

- The release with phase 2 and phase 3 has run on kws.oriokie.com for at
  least a week in single-church mode (the plan's rule).
- Pick a quiet hour: a weekday morning, not near month-end.
- Have WHM root access for step 5.

## 1. Save the books as they are

    python manage.py books_check --save ~/kws-books-before.json

This records the trial balance, every fund balance and the latest bank
reconciliation as at the end of last month.

## 2. Take a backup and prove it restores

    python manage.py backup_db --out ~/treasury_backups --keep 30

Restore that file into a scratch database made in cPanel (for example
`tutoress_scratch`), and check that the app opens on it. Delete the scratch
database afterwards.

## 3. Create the control database

In cPanel → MySQL Databases, create `tutoress_control` and a user for it
with all privileges on that database only. Then add these lines to `.env`:

    CONTROL_DB_NAME=tutoress_control
    CONTROL_DB_USER=tutoress_ctrl
    CONTROL_DB_PASSWORD=<password>

Build its tables (multi-church mode is still off, so KWS is untouched):

    python manage.py migrate --database control

## 4. Register KWS as the first church

    TREASURY_MULTI_CHURCH=1 python manage.py church_add kws "<church name>" \
        --db-name tutoress_treasury --db-user tutoress_trez \
        --db-password '<the MYSQL_PASSWORD from .env>' --db-host localhost \
        --host kws.oriokie.com --media-dir .

`--media-dir .` keeps KWS's uploaded files where they are. Use the same
database name and user that `.env` has today.

KWS gets a licence with every module and no end date, so nothing about its
modules, users or pages changes. Check with:

    TREASURY_MULTI_CHURCH=1 python manage.py licence show kws

## 5. Switch on

In `.env`:

    TREASURY_MULTI_CHURCH=true
    DJANGO_ALLOWED_HOSTS=.oriokie.com
    DJANGO_CSRF_TRUSTED_ORIGINS=https://*.oriokie.com

Then:

    systemctl restart treasury
    curl -i -H "Host: kws.oriokie.com" http://127.0.0.1:8000/healthz/   # database: true
    curl -i http://127.0.0.1:8000/healthz/                               # control_database: true

Sign in at https://kws.oriokie.com and open the dashboard, a fund and a report.

## 6. Check the books match

    python manage.py church kws books_check --compare ~/kws-books-before.json

It must print "The books match". If it lists any difference, roll back
(step 9) and investigate before trying again.

## 7. Update cron

Replace the old lines in cPanel → Cron Jobs:

    * * * * *   cd /home/oriokie/apps/treasury && .venv/bin/python manage.py run_jobs
    30 2 * * *  cd /home/oriokie/apps/treasury && .venv/bin/python manage.py each_church backup_db --keep 30
    15 * * * *  cd /home/oriokie/apps/treasury && .venv/bin/python manage.py backup_control --keep 72

`run_jobs` already visits every church. `backup_db` writes a folder per
church. `backup_control` backs up the list of churches every hour,
encrypted with the deployment key.

Once other churches are billed, add the daily billing run (renewal
invoices and reminders; it does nothing for KWS, whose licence has no end
date). See `docs/BILLING.md`:

    0 7 * * *   cd /home/oriokie/apps/treasury && .venv/bin/python manage.py billing daily

From phase 6, releases go through `deploy/release.sh`, which updates each
church's database one at a time, and the platform console runs on its own
address. See `docs/CONSOLE.md`.

## 8. Create the KWS training copy

1. In cPanel → MySQL Databases, create `tutoress_kwstrain` and its own user.
2. Give it a web address (root, once):

       sudo bash deploy/add_church_site.sh training-kws oriokie.com tutoress 8000

3. Register and fill it (this builds the schema, copies KWS's live data and
   scrambles it; a few minutes):

       python manage.py training_add kws --db-name tutoress_kwstrain \
           --db-user tutoress_kwstrain --db-password '<password>' --db-host localhost \
           --host training-kws.oriokie.com

4. Open https://training-kws.oriokie.com once AutoSSL has issued its
   certificate (usually within the hour). Every page shows a yellow TRAINING
   banner.

Optional nightly refresh:

    0 3 * * *  cd /home/oriokie/apps/treasury && .venv/bin/python manage.py training_reset --all

## 9. Rollback

Set `TREASURY_MULTI_CHURCH=false` in `.env` and `systemctl restart treasury`.
KWS's data never moved, so nothing is lost and nothing needs restoring.
Put the old cron lines back.

## What the training copy is

- Names, phone numbers, emails, ID numbers, bank account numbers, addresses
  and dates of birth are replaced with made-up ones. Phone and ID digits are
  masked in statement narrations. Audit history, message logs, sign-in codes,
  two-factor enrolments and sessions are removed.
- Every stored password, API key and token is cleared; SMS, WhatsApp,
  Telegram and off-site backup are switched off; two-factor is not required.
- Nothing is ever sent from it, whatever its settings say: SMS, WhatsApp,
  Telegram and email are blocked in the code.
- Uploaded files are not copied, since receipts and case papers carry real
  names.
- Names typed into free notes (an expense description, a case note) are not
  scrambled. Treat the training copy as internal to the church.
- The treasurer can reset it from the banner (Reset training data). The real
  books are only read.
