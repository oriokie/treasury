# Platform console

Phase 6 of the multi-church plan. The console is where you, and any staff
you add, run Treasury for many churches. It is a separate site on the
platform's own address (for example `admin.oriokie.com`), with its own logins.
No church login opens it, and it never shows a church's books, except
through an audited support login.

It does nothing in single-church mode. KWS sees no difference: its licence has
no end date, it gets no setup banner, and the new Support access menu item
only shows for churches on a limited licence.

## Setting it up (once)

1. Create the subdomain and its proxy include, as for a church:

       sudo bash deploy/add_church_site.sh admin oriokie.com

2. In `.env`, add the address. Payment callbacks use it too:

       TREASURY_PLATFORM_HOSTS=admin.oriokie.com
       DJANGO_ALLOWED_HOSTS=...,admin.oriokie.com

   The address is trusted for form posts automatically.
3. Update the control database and create your owner login:

       .venv/bin/python manage.py migrate --database control
       .venv/bin/python manage.py platform staff-add edwin --name "Edwin Orioki" --email you@example.org --owner

4. Sign in at `https://admin.oriokie.com/console/`.
5. Under **Your account**, turn on the authenticator code (strongly advised:
   the console can open any church).
6. Fill in **Settings**:
   - the product domain (`oriokie.com`, so churches get `code.oriokie.com`)
   - the console's own address
   - an alert email
   - how databases are created (see below)
7. Fill in **Billing, Settings and prices**, and **Plans**. These were the
   `billing settings` and `licence plan` commands in phase 5. Both still work.

## Every church on this server (the simple way)

When the churches live on the same server as the console, under one domain,
prepare it once and each new church needs only the wizard. No cPanel or
Cloudflare token is needed.

1. In the folder of this copy of Treasury, as root:

       sudo bash deploy/setup_same_server.sh oriokie.com tutoress 8000

   The port is `GUNICORN_BIND` in this copy's `.env`. The command:
   - lets this copy's database user create databases named
     `tutoress_ch8000_...`. Existing databases, and other copies of Treasury,
     stay out of its reach
   - sets the console to create each church's database here
   - adds `.oriokie.com` to `DJANGO_ALLOWED_HOSTS`, keeping the old `.env`
   - installs the server helper (below)

   It stops without changing anything if this copy runs a single church, or
   listens on another port.
2. Restart this copy of the app if the command says so.
3. In Cloudflare, add one record: type `A`, name `*`, the server's address,
   proxy on. It covers every new church. Addresses that have a record of their
   own, such as `kws`, keep it.

The churches' databases share this copy's database user, as Alpha's and
Beta's do. For a user of its own for each church, use cPanel's API below.

If MySQL's users are ever restored or rebuilt from cPanel, run the command
again. **Test now** in Settings shows whether the right is still there.

## Creating new church databases

Settings, "New church databases", has four choices:

| Choice | What happens | What you need |
|---|---|---|
| On this server | Treasury creates the database next to its own | The command above, once |
| I create each database myself | You create the database and its user in cPanel, then type them on the New church form | Nothing more |
| cPanel creates the database | The console calls cPanel's API: a database and its own user for each church, with rights on that database only | A cPanel API token (cPanel, Security, Manage API Tokens), the cPanel user and the database prefix (for example `tutoress_`) |
| SQLite file | For testing only | |

A database you made yourself is opened and checked first. One that has
anything in it, or that belongs to another church, is refused.

## New church addresses

Each church also needs a DNS record, a subdomain, and its web server settings.
Set these up once and every new church's address opens by itself:

| Part | Set up once | Without it |
|---|---|---|
| The app accepts the address | `.oriokie.com` (with the dot) in `DJANGO_ALLOWED_HOSTS` in `.env`, then restart | Each new address must be added to `.env` |
| DNS record | Settings, "New church addresses": the server's IP address and a Cloudflare API token ("Edit zone DNS", for your domain only) | The set-up page shows the record to add |
| Subdomain, Apache, certificate | The server helper, below | The set-up page shows the one command to run as root |

**Test the connections**, at the foot of Settings, tries cPanel and Cloudflare
without changing anything. An existing DNS record is never changed.

### The server helper

Apache's settings need root, and the app must never have it. So the console
leaves a request (just the address) in the `site_queue` folder, and a small
script, owned by root, picks it up within a minute. Install it once for each
copy of the app, giving that copy's port:

    sudo bash deploy/install_site_helper.sh oriokie.com tutoress 8000

It copies the scripts to `/usr/local/lib/treasury-site-helper/`, so the app's
user can't change what root runs. After a release that changes
`deploy/site_helper.sh` or `deploy/add_church_site.sh`, run it again.

It only adds addresses directly under the domain it was installed for. It
refuses an address that already goes to another port (such as the live site,
asked for from a test copy) or that has a website of its own. Apache's
settings are tested before a graceful reload (`restartsrv_httpd --graceful`),
so other sites aren't interrupted.

To remove it: `sudo rm /etc/cron.d/treasury-site-helper-<port>`.

## New churches

**Churches, New church** is a wizard: the church and its address, the licence,
the first treasurer, the database (only when you create it yourself), and a
review that says which parts are automatic and which need you. Each step is
checked before the next one opens.

It (or approving a signup) then does it all:
- creates the database
- builds the tables
- adds the starter data: roles, the standard SDA funds with Combined Offering and Thanksgiving split 50/50, the reference rules that sort M-Pesa and bank narrations, and the chart of accounts
- creates the first treasurer with no password
- starts the licence (a trial of the plan, or every module with no end date)
- adds the DNS record and the web server settings, or shows you what to do
- checks that the address opens with its certificate and reaches this church
- takes a first backup (the nightly backup includes the church from then on)
- emails the treasurer a link to choose their password, once the address opens

The church's set-up page follows each of these, and the Overview lists a
church until its address opens. `run_jobs` carries on when nobody has the page
open. If email isn't set up, an owner can show the treasurer's link and send
it another way. That is written to the audit log, and stops working once the
treasurer has signed in.

**Speed:** building the tables from scratch takes about three minutes. The
first church saves its freshly built, still empty database as a ready-built
copy, and every later church starts from that copy, so it is ready in a
second or two. The copy never holds any church's data: it is taken before the
starter data and the first user.

To make even the first church fast, create one empty scratch database in
cPanel and run:

    .venv/bin/python manage.py platform build-template --db-name tutoress_scratch --db-user tutoress_scratch --db-password '...'

You can delete the scratch database afterwards. After a release, the next new
church runs only the new migrations and refreshes the copy.

A failed set-up keeps its log. **Try again** removes what it registered and
starts over. With the cPanel backend, a database or user made before the
failure is removed straight away, so the retry starts clean; a database that
was already there before the set-up is never touched.

When the treasurer first signs in, a welcome banner links to **Set up your
church**, with these steps:
- the church's details for letterheads
- bank accounts
- funds
- opening balances
- colleagues
- messages and receipts

The banner goes when they press "I've finished setting up".

## Self-service signup

Turn it on under Settings, "Signup". The public page is
`https://admin.oriokie.com/signup/`. It has three short steps, each checked
before the next:
1. **Plan.** The plans side by side, with the price, the office-user limit and what each adds to the one before. Prices, modules and VAT come from Plans and the billing settings. A link such as `/signup/?plan=standard` opens with that plan chosen.
2. **Your church.** Its name, the address it wants (suggested from the name, and checked straight away), its field or conference, and its town.
3. **You.** The treasurer's name, email and phone, and acceptance of the terms, privacy policy and data processing agreement.

Signup shows as closed while no active plan is offered.

The terms version is recorded with each signup.

Next steps:
1. They confirm their email by a link (valid 3 days).
2. The signup waits under **Signups** for you to approve or reject it (the reason is emailed to them). With **auto-approve** on, it is set up as soon as the email is confirmed. Signups need cPanel to create the databases.
3. Approving sets the church up as above.

Robots are kept out by a hidden field, and one address can sign up at most 5
times a day. Reserved addresses (admin, www, mail, billing, …) are refused.

The terms, privacy policy and data processing agreement are edited under
Settings, "Terms". They are shown at `/terms/`, `/privacy/` and `/dpa/`.
**They are empty until you add them.** Have a lawyer write them, together
with your registration as a data processor with the ODPC.

## Finding your way

- **Overview** opens with the money received in 12 months, each month beside
  the same month a year earlier, and with what needs you: failed updates,
  stopped scheduled jobs, set-ups that failed, signups to approve, payments to
  match, overdue invoices, licences past their end date and draft invoices.
  Each line opens the page where you deal with it. Below them:
  - four figures: what the paid licences bring in over a year, and the
    members, gifts and office users across all churches
  - **When licences end**: the churches on a line from 45 days ago to 90 days
    ahead. On a phone it is a list
  - the churches by licence state, how much of what was invoiced is paid, and
    how churches pay
  - the busiest churches this month, and any where nobody has signed in for 14
    days
  - the latest activity (sign-ins are only in the Audit log)

  The lights at the top are the scheduled jobs, the daily billing run, the
  church databases and the updates. They open **Health**. The members, gifts
  and users are counted once a day; the Overview never reads a church's books.
- The menu shows a number beside **Signups**, **Billing** and **Releases** when
  something waits there.
- **Find a church**, at the top of every page, searches names, codes and
  addresses.
- **Churches** can be filtered by licence state. **Show archived too** adds
  the archived ones.

The styles are in `static/css/console.css` (its colours, type and corners are
the variables at the top) and the small script in `static/js/console.js`. The
Overview's figures come from `console/overview.py`, and the shapes of its
pictures from `console/infographics.py`. The styles are static files, so
`collectstatic` must run after an update (`deploy/release.sh` does it).

## A church's page

The page has a tab for each part. A link can open one, for example
`/console/churches/kws/#billing`:
- **Usage**: office users against the limit, members, gifts this month, storage, last sign-in, and updates waiting. These are measured daily, or with **Refresh**.
- **Licence**: change the plan, add or remove modules (a removal can wait for the renewal; an addition can be invoiced for the rest of the term), limits and price, extend, renew without an invoice, start a trial, and (owners) every module with no end date. Every change needs a reason and goes into the licence history.
- **Billing**:
  - the contact who receives invoices, and the church's invoices
  - raise the renewal invoice now
  - pause or resume reminders
  - invoice pages for recording payments, credit notes and voids
- **Users**: the church's office users, and who is locked out (below).
- **Support**: its cases and the support login (below).
- **Training copy**: create (filled from the church and scrambled), reset, and (owners) delete.
- **Set-up and closing**:
  - resend the setup email
  - addresses
  - close for now
  - archive (takes a last backup first, and refuses if no backup file was
    written)
  - (owners) delete the data of an archived church

**Delete the data** is for a church that asked to leave, after it has
downloaded its data. It deletes the database. Invoices and history stay in
the control database.

## Users: helping someone sign in

**Users** finds a person in any church by name, username, or full email or
phone number, or lists everyone locked out now. Their page can:
- email them a link to choose a new password (works once, for 3 days)
- turn off two-factor sign-in (a lost phone)
- clear the 15-minute wait after five wrong passwords
- sign them out everywhere

This doesn't need the treasurer's permission, because the person locked out is
often the treasurer. Instead:
- Staff never see or set a password, and can't change the address the link goes to. Addresses and phone numbers are shown masked.
- Each reset needs a reason. It is in the audit log here, in the church's own user log and under its Support access page, and the church's treasurers are emailed.
- A user the church suspended or deactivated can only be brought back by the church.

Someone with no email address on their account can't be sent a link. Another
treasurer can set a password under Users & roles. If they are the only
treasurer, check who they are, then set one on the server:

    manage.py church <code> changepassword <username>

## Support cases

Every church has **Help & support** in its menu (not member portal logins, and
not training copies). An office user writes what they need, can mark it urgent
and attach up to 3 files (2 MB each). It stays open when the church is
read-only or its licence has ended. A treasurer sees all of the church's
cases; others see their own.

In the console, **Support cases** starts with those needing a reply: urgent
first, then the longest waiting. A case is late after 24 hours, or 4 if urgent
(both under Settings). On a case you can reply, add an internal note the
church never sees, pass it to someone, reset the person's sign-in, or open the
church view only. Resets and visits are recorded in the conversation. **Log a
call** is for a church that phoned.

Someone who can't sign in can write too: **Ask Treasury support** is on the
church's sign-in, forgotten-password and sign-in code pages. These cases are
marked **Not signed in**, because anyone can open that page. An internal note
says which login it seems to be about and whether the email they typed is the
one on the account. The link to choose a new password only ever goes to the
address on the account; before turning off two-factor sign-in, check who is
asking. The form takes 10 a day for each church, counted apart from the cases
of signed-in users.

Emails: a new case goes to the alert address (or the owners if there is none),
a church's reply goes to whoever has the case, and your reply goes to whoever
asked. Replying to the email itself doesn't reach the case. Deleting a
church's data deletes its cases.

## Support login

From a church's page, give a reason (shown to the church) and press **Open,
view only**. A new tab signs you in to the church as "Treasury support (your
name)":
- The church's own users see a banner while you are in.
- View only: nothing can be changed, and the full data download and backup are closed.
- **With edit rights** appears only when the church's treasurer has allowed it under **Administration, Support access** (1, 4, 8, 24 or 72 hours). The treasurer can withdraw it any time, which signs you out on your next page.
- A session lasts 2 hours (a setting), or until the treasurer's permission ends, whichever comes first.
- The entry link works once, within 5 minutes.
- Every visit is in the console's audit log and in the church's own user log (Support access page, and the user admin log). The church's Support access page lists visits, sign-in help and permissions together, newest first.

Support users never count against the office-user limit, have no password,
and are switched off when their session ends.

## Releases

`deploy/release.sh` runs on the server:
1. Backs up every church and the control database.
2. Pulls the code and installs packages.
3. Updates the control database, then each church's database **one at a time**.
4. Collects static files and restarts the app: the systemd service that runs
   from this folder, whatever its name. Another copy on the same server isn't
   touched. `bash deploy/app_service.sh` shows which service that is.

A church whose update fails is **held read-only**: every page opens, but
nothing can be changed, and its queued imports, texts and scheduled
financial commands wait too (backups and checks still run). Fix the cause and
press **Retry** on **Releases**.
The Releases page also shows each church's updates waiting and last update,
with its output.

Once a second church joins, the in-app updater under Settings stops. One copy
of the code serves every church, so releases come from here.

## Health and monitoring

**Health** checks:
- the control database
- that `run_jobs` ran in the last 15 minutes
- that the daily billing run ran in the last 30 hours
- for each church: its database answers, its update isn't held, a backup newer than 36 hours exists, and whether its licence ended long enough ago to archive
- that the list of churches (the control database) has a backup newer than 36 hours (`backup_control`)
- that the nightly off-server copy is set up and went well in the last 36 hours
- that the monthly test restore passed in the last 35 days

`run_jobs` does the checks once a day, along with the usage figures, and
emails problems to the alert address at most every 6 hours. `manage.py
platform health --alert` does it on demand.

Also set up:
- an outside uptime check on `https://admin.oriokie.com/healthz/` (and each church's `/healthz/`)
- `ADMINS` in `.env` for error emails
- WHM's resource alerts

## Announcements

A message on every page of all churches, or chosen ones (by code), from a
start time to an end time. Use it for planned maintenance, for example.
Churches see it within a minute and can dismiss it.

## Cron

Nothing new: `run_jobs` (every minute) sets up churches waiting for it, and
refreshes the figures and health once a day. Keep the phase 5 line:

    0 7 * * *   cd /home/oriokie/apps/treasury && .venv/bin/python manage.py billing daily

And, from 3.64.3, the monthly test restore (03:30 on the 1st):

    30 3 1 * *  cd /home/oriokie/apps/treasury && .venv/bin/python manage.py platform restore-test --alert

From 3.67.0, the backup of the list of churches every hour, and the nightly
off-server copy at 04:00, after the church backups at 02:30:

    15 * * * *  cd /home/oriokie/apps/treasury && .venv/bin/python manage.py backup_control --keep 72
    0 4 * * *   cd /home/oriokie/apps/treasury && .venv/bin/python manage.py platform offsite-copy --alert

## The off-server copy

Each church can send its own copies (Settings, Backups), but most will not.
So every night `platform offsite-copy` sends the newest backup of every
church, and of the list of churches with its licences, invoices and
payments, to one place you choose under **Settings, Off-server copy**:
Amazon S3 (or Wasabi, Cloudflare R2), Backblaze B2, another server by SFTP,
or Nextcloud/WebDAV. Google Drive is not offered here, since it needs a
sign-in page. "Save and test" sends a small file, reads it back and deletes
it.

- A file is sent once; the next night only new backups go.
- Each copy's size is checked after it arrives.
- Copies older than the days you keep (30 by default) are deleted, but never
  the newest copy of a church or of the list of churches.
- The details are stored encrypted with the platform key.
- The Health page goes red if it isn't set up, went wrong, or hasn't run for
  36 hours; `--alert` also emails the alert address.

The files are sent encrypted, as they are on the server. **Restoring one
needs the key in the server's `.env`** (`TREASURY_ENCRYPTION_KEY`, or
`DJANGO_SECRET_KEY` where that is unset; each church's own key is kept in
the control database under it). Keep a copy of `.env` in a password manager,
not only on the server, or the copies cannot be opened. Uploaded files
(receipts and photos) are not in this copy; a church that needs them sends
its own copies with files included.

## Email for churches

A church that has not set up its own email (Settings, Email) sends its
receipts, statements and notices through Treasury's own email: the
`DJANGO_EMAIL_HOST` settings in `.env`, which also send password resets and
invoices. The email comes from "Church name <DJANGO_FROM_EMAIL>", and
replies go to the church's own address (its email setting, or its billing
contact). Once the church sets up its own email, its own is used.

Churches set up from the console or by signup have this on. Churches that
existed before 3.67.0, such as KWS, have it off, so nothing changes for
them. Turn it on or off on the church's page, under Set-up and closing,
Email. `TREASURY_PLATFORM_EMAIL=false` in `.env` turns it off for every
church. Sending many churches' email from one address needs a mail service
with a good sending reputation (SPF and DKIM set for the domain).

## The monthly test restore

`platform restore-test` picks one live church at random (or `--church kws`),
loads its newest nightly backup into a scratch database, and checks the copy:
the backup is at most 3 days old and opens with this server's key; it loads
and has the app's tables; the restored trial balance balances; and the trial
balance, fund balances and last reconciliation at the end of last month match
the live church. A difference there, or a table that is empty in the copy but
not live, is a warning rather than a failure, since an entry backdated after
the backup explains it too. The scratch database is emptied afterwards. The
result shows on the Health page, which goes red if the test failed, has never
run or is more than 35 days old; `--alert` also emails the alert address on
failure.

With MySQL, create the scratch database once in cPanel (for example
`tutoress_restoretest`), give the app's database user all privileges on it,
and add it to `.env`:

    RESTORE_TEST_DB_NAME=tutoress_restoretest
    # only if it has a user of its own:
    RESTORE_TEST_DB_USER=...
    RESTORE_TEST_DB_PASSWORD=...

It must be empty the first time. A database that has tables but was not used
for test restores before is refused, and so is any church's database or the
control database, so a real database is never emptied by mistake. With SQLite
a temporary file is used.

## Commands

    manage.py platform staff-add <username> --name ... --email ... [--owner]
    manage.py platform staff-password <username>
    manage.py platform migrate-all [--church kws]
    manage.py platform usage
    manage.py platform health [--alert]
    manage.py platform provision-pending
    manage.py platform restore-test [--church kws] [--alert]
    manage.py platform offsite-copy [--alert]
    manage.py platform build-template --db-name ... --db-user ... --db-password ...

## Not done yet

- Card payments and KRA eTIMS (phase 5 notes).
- The terms, privacy policy and data processing agreement texts: yours to write.
