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
4. In multi-church mode, a query with no church selected is refused with
   `NoChurchSelected`. So a job or command that forgets to pick a church fails
   loudly. It can never read whichever church the connection last served.

## What else is kept per church

| What | How |
|---|---|
| Settings row (`SiteConfig`) | Already memoised per request only, so it is read from the church's own database |
| Cache | Every key gets a `church:<code>:` prefix (`tenants.cache.make_key`). Single-church keys are unchanged |
| Uploaded files | Stored under `MEDIA_ROOT/churches/<code>/`, or the church's `media_dir`. `media_dir="."` keeps a church's files directly under `MEDIA_ROOT`, which is where KWS's files are today |
| Backups | Dump the church's own database and copy only its own file folder. A restore cannot write into another church's folder |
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

## Still to come

- **Phase 2b:** the job worker, scheduled commands, the Telegram webhook and
  poller, and SMS campaigns, which loop over the churches.
- **Phase 3:** the KWS switch and the training database.
