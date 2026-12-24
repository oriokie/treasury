# Multi-church routing (SaaS plan, phase 2)

One deployment can serve many churches. Each church keeps the full Treasury
schema in **its own database**. A small **control database** lists the
churches, the addresses each one answers on, and where its data lives.

**Off by default.** Until `TREASURY_MULTI_CHURCH` is switched on and a control
database is configured, the app runs exactly as before on
`DATABASES["default"]` (single-church mode). KWS runs this way until phase 3.

## How a request finds its church

1. `tenants.middleware.ChurchMiddleware` runs before any other middleware that
   reads the database. It looks the request's host up in the control database.
   Lookups are cached in the process for 60 seconds.
2. An address that belongs to no church gets a plain 404. A church that is not
   Active gets a 503. No other code runs in either case.
3. For a known church, this worker thread's `default` connection is pointed at
   the church's database for the length of the request. Then it is pointed
   home again. Existing code, `transaction.atomic()` included, needs no
   changes. Streamed downloads stay on the church while they stream.
4. `/healthz/` on an address that belongs to no church (such as the server's
   own `127.0.0.1`, which uptime monitors and the install scripts probe)
   answers for the platform: it checks the control database.
5. A new church, a new address or a status change reaches every worker
   process within a minute (the lookup cache).
6. In multi-church mode, a query with no church selected is refused with
   `NoChurchSelected`. So a job or command that forgets to pick a church fails
   loudly. It can never read whichever church the connection last served.

## What else is kept per church

| What | How |
|---|---|
| Settings row (`SiteConfig`) | Already memoised per request only, so it is read from the church's own database |
| Cache | Every key gets a `church:<code>:` prefix (`tenants.cache.make_key`). Single-church keys are unchanged |
| Uploaded files | Stored under `MEDIA_ROOT/churches/<code>/`. One church may set `media_dir="."` to keep its files directly under `MEDIA_ROOT`, where KWS's files are today; its backups and restores leave out `churches/` |
| Backups | Dump the church's own database and copy only its own file folder. A restore cannot write into another church's folder. Backup names carry the church code (`treasury-backup-kws-...`), and `backup_db` writes into a folder per church, so `--keep` rotates only that church's backups |
| Off-server backups | Each church chooses its own destination, recovery key and hour in Settings → Backups ([OFFSITE_BACKUPS.md](OFFSITE_BACKUPS.md)). Churches on one server take turns. A private network address is refused as a destination. The platform also sends every church's newest backup off the server each night (`platform offsite-copy`, docs/CONSOLE.md) |
| Outgoing email | A church's own SMTP settings (Settings, Email). A church without them sends through the platform's email when its `platform_email` switch is on (new churches; not KWS) |
| Django's content-type memory | Keyed by church as well as database alias, since two churches can number content types differently |
| Encrypted settings | A church with its own `encryption_key` encrypts its SMS and API credentials with it. A blank key means the deployment key, as today |
| Platform tables | Live only in the control database (`tenants.router`). They are never in a church's database, admin, Excel export or backup |

All churches must use the same database engine as `DATABASES["default"]`.

## Settings

| Variable | Meaning |
|---|---|
| `TREASURY_MULTI_CHURCH` | `true` to route by address. Default `false` |
| `CONTROL_DB_NAME` | The control database. Engine and credentials default to the main database's |
| `CONTROL_DB_USER`, `CONTROL_DB_PASSWORD`, `CONTROL_DB_HOST`, `CONTROL_DB_PORT` | Optional overrides |
| `DJANGO_ALLOWED_HOSTS` | Must cover every church address, for example `.example.org` |

## Commands

    manage.py migrate --database control            # build the control tables
    manage.py church_add kws "KWS SDA Church" --db-name treasury_kws \
        --host kws.example.org --host kws.oriokie.com --media-dir .
    manage.py church kws migrate                    # any command, for one church
    manage.py each_church migrate                   # once per active church

`each_church` reports a church that fails and carries on with the rest. It
exits with an error at the end if any church failed.

## Work outside a request

| What | In multi-church mode |
|---|---|
| Job worker (`run_jobs`, every minute) | One pass visits every active church and shares the time budget between them. The starting church moves on each minute. A church that fails is logged and the rest still run |
| Other scheduled commands | Off-server backups are sent by the job worker above. Run the rest through `each_church`, for example `manage.py each_church run_depreciation`. Run on their own, they stop with `NoChurchSelected` |
| Work a page hands to a background thread (Sabbath receipts, group report emails) | Wrapped with `tenants.context.carry`, so the thread uses the church the page was serving |
| Telegram | Each church points its bot's webhook at its own address, `https://<church address>/api/telegram/webhook/<token>/`. The address picks the church, and the token is checked against that church's own bot. The in-app poller is not started. For long polling instead, run `manage.py church <code> telegram_bot` |
| In-app updater | Off: one checkout serves every church, so updates come from the deploy pipeline |

Example crontab:

    * * * * *  manage.py run_jobs
    0 2 * * *  manage.py each_church backup_db
    0 3 1 * *  manage.py each_church run_depreciation

## Still to come

- **Phase 3:** the KWS switch and the training database.
