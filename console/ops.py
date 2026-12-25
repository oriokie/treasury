"""Running the platform: usage figures, releases (each church's schema
update, one at a time) and health checks."""
import datetime as dt
import io
import logging
import os
import time
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.utils import timezone

from core.services.backup import default_backup_root

logger = logging.getLogger(__name__)

BACKUP_ROOT = default_backup_root()
#: a church with no backup newer than this is reported
BACKUP_STALE_HOURS = 36
#: a heartbeat older than this is reported
JOBS_STALE_MINUTES = 15
BILLING_STALE_HOURS = 30
USAGE_STALE_HOURS = 30


def churches(include_training=True):
    from tenants.models import Church
    qs = Church.objects.using("control").exclude(status=Church.ARCHIVED)
    if not include_training:
        qs = qs.filter(is_training=False)
    return list(qs.order_by("code"))


# ---------------------------------------------------------------- usage

def _storage_bytes(church):
    from django.db import connection
    size = 0
    if connection.vendor == "sqlite":
        name = str(church.db_name)
        if os.path.exists(name):
            size += os.path.getsize(name)
    elif connection.vendor == "mysql":
        with connection.cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(data_length + index_length), 0) "
                        "FROM information_schema.tables WHERE table_schema = DATABASE()")
            size += int(cur.fetchone()[0] or 0)
    try:
        from tenants.storage import church_media_root
        root = Path(church_media_root())
        if root.exists():
            size += sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    except Exception:  # noqa: BLE001
        pass
    return size


def pending_migrations():
    """How many migrations the current church database still needs."""
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection)
    return len(executor.migration_plan(executor.loader.graph.leaf_nodes()))


def _require_existing_database(church):
    """SQLite opens a missing path by creating an empty file, even on SELECT."""
    db = church.database_settings()
    if db["ENGINE"].endswith("sqlite3") and not Path(db["NAME"]).is_file():
        raise FileNotFoundError("Church database file missing. Check its location or restore it.")


def monthly_gifts(today):
    """Use the normal income basis, bounded through the current local day."""
    from core.metrics import income_credit_filter
    from giving.models import Transaction
    return Transaction.objects.filter(
        income_credit_filter(today.replace(day=1), today), is_banking=False
    ).exclude(channel=Transaction.Channel.BANK, manual_receipt=True).count()


def measure(church):
    """Refresh one church's figures. Never reads anything financial beyond a
    count of this month's gifts."""
    from django.contrib.auth.models import User
    from django.db.models import Max
    from console.models import ChurchUsage
    from tenants import context, licensing
    usage = ChurchUsage.objects.using("control").filter(church=church).first() \
        or ChurchUsage(church=church)
    # Keep the timestamp of the last successful count if a retry fails.
    if not usage.measured_at:
        usage.measured_at = timezone.now()
    try:
        _require_existing_database(church)
        with context.use(church):
            usage.pending_migrations = pending_migrations()
            if usage.pending_migrations == 0:
                office_users = licensing.staff_users().count()
                members = licensing.member_count()
                gifts = monthly_gifts(timezone.localdate())
                last_activity = (User.objects.exclude(username__startswith="treasury-support-")
                                 .aggregate(m=Max("last_login"))["m"])
            usage.storage_bytes = _storage_bytes(church)
        if not usage.pending_migrations:
            # Publish the counts together, never a partial result from a failed read.
            usage.office_users, usage.members = office_users, members
            usage.transactions_month, usage.last_activity = gifts, last_activity
            usage.measured_at = timezone.now()
        usage.reachable, usage.error = True, ""
    except Exception as exc:  # noqa: BLE001 - shown on the console
        logger.exception("Measuring %s failed", church.code)
        usage.reachable, usage.error = False, str(exc)[:1000]
    usage.save(using="control")
    return usage


def measure_all():
    from console.models import PlatformSettings
    out = [measure(c) for c in churches()]
    ps = PlatformSettings.get()
    ps.last_usage_run = timezone.now()
    ps.save(using="control", update_fields=["last_usage_run"])
    return out


# ---------------------------------------------------------------- releases

def migrate_church(church, by="system"):
    """Update one church's schema. A failure holds the church read-only
    (Church.update_held) until a retry succeeds."""
    from console.auth import audit
    from console.models import MigrationRun
    from core.version import get_version
    from tenants import context, lookup
    out = io.StringIO()
    start = time.monotonic()
    ok, applied = True, 0
    try:
        _require_existing_database(church)
        with context.use(church):
            applied = pending_migrations()
            call_command("migrate", interactive=False, verbosity=1, stdout=out, stderr=out)
    except Exception as exc:  # noqa: BLE001 - recorded for the console
        ok = False
        out.write(f"\n{type(exc).__name__}: {exc}\n")
        logger.exception("migrate failed for %s", church.code)
    run = MigrationRun.objects.using("control").create(
        church=church, version=get_version()[:40], ok=ok, applied=applied if ok else 0,
        seconds=round(time.monotonic() - start, 2), output=out.getvalue()[-20000:], by=by)
    held = not ok
    if church.update_held != held:
        church.update_held = held
        church.held_reason = "" if ok else out.getvalue()[-2000:]
        church.save(using="control", update_fields=["update_held", "held_reason"])
        lookup.clear()
    if not ok:
        audit(by, "release.migrate_failed", church, out.getvalue()[-500:])
    else:
        # Avoid leaving a successful retry marked unreachable or still pending.
        measure(church)
        if applied:
            audit(by, "release.migrated", church, f"{applied} migration(s).")
    return run


def migrate_all(by="system", only=None):
    """Every church, one at a time. Returns (ok, failed) lists of codes."""
    good, bad = [], []
    for church in churches():
        if only and church.code not in only:
            continue
        run = migrate_church(church, by=by)
        (good if run.ok else bad).append(church.code)
    return good, bad


def release_status():
    """For the Releases page: each church's last update and its state."""
    from django.db.models import OuterRef, Subquery
    from console.models import ChurchUsage, MigrationRun
    from tenants.models import Church
    latest = MigrationRun.objects.using("control").filter(church_id=OuterRef("pk"))
    fleet = list(Church.objects.using("control").exclude(status=Church.ARCHIVED)
                 .annotate(last_id=Subquery(latest.values("pk")[:1]),
                           last_ok_id=Subquery(latest.filter(ok=True).values("pk")[:1]))
                 .order_by("code"))
    ids = {pk for c in fleet for pk in (c.last_id, c.last_ok_id) if pk}
    runs = MigrationRun.objects.using("control").defer("output").in_bulk(ids)
    usage = {u.church_id: u for u in ChurchUsage.objects.using("control").all()}
    return [{"church": c, "last": runs.get(c.last_id), "last_ok": runs.get(c.last_ok_id),
             "usage": usage.get(c.pk)} for c in fleet]


# ---------------------------------------------------------------- health

def _backup_time(folder, prefixes):
    """Check files actually produced by the backup commands, not temporary files."""
    if not folder.is_dir():
        return None
    newest = None
    for path in folder.iterdir():
        if not path.name.startswith(prefixes) or path.is_symlink() or not path.is_file():
            continue
        name = path.name.removesuffix(".enc")
        if not name.endswith((".sqlite3", ".sql", ".zip")):
            continue
        stat = path.stat()
        if newest is None or stat.st_mtime > newest.st_mtime:
            newest = stat
    if newest is None or not newest.st_size:
        return None
    return dt.datetime.fromtimestamp(newest.st_mtime, tz=dt.timezone.utc)


def _newest_backup(church):
    return _backup_time(BACKUP_ROOT / church.code, ("treasury-backup-", "treasury-full-backup-"))


def _newest_control_backup():
    return _backup_time(BACKUP_ROOT / "control", ("treasury-control-",))


def health():
    """A list of checks: dict(name, ok, detail), problems first."""
    from django.db import connections
    from console.models import PlatformSettings
    from tenants import context, licensing
    checks = []
    now = timezone.now()

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": ok, "detail": detail})

    try:
        with connections["control"].cursor() as cur:
            cur.execute("SELECT 1")
        add("Control database", True)
    except Exception as exc:  # noqa: BLE001
        add("Control database", False, str(exc))
        return checks
    ps = PlatformSettings.get()
    for label, stamp, limit in (
            ("Scheduled jobs (run_jobs)", ps.last_jobs_run, dt.timedelta(minutes=JOBS_STALE_MINUTES)),
            ("Daily billing run", ps.last_billing_daily, dt.timedelta(hours=BILLING_STALE_HOURS))):
        if stamp is None:
            add(label, False, "Has never run. Check the cron lines.")
        else:
            late = now - stamp > limit
            add(label, not late, f"Last ran {timezone.localtime(stamp):%-d %b %H:%M}.")
    checks.extend(backup_checks(ps, now))
    from tenants.models import LicenceSettings
    keep = LicenceSettings.get().archive_after_days
    for church in churches():
        problems = []
        try:
            _require_existing_database(church)
            with context.use(church):
                with connections["default"].cursor() as cur:
                    # SELECT 1 also succeeds against an empty or wrong database.
                    cur.execute("SELECT 1 FROM django_migrations LIMIT 1")
                    if not cur.fetchone():
                        problems.append("database has no migration history")
        except Exception:  # noqa: BLE001
            problems.append("database unreachable or missing its schema. Check Releases")
        needs_release = bool(problems) or church.update_held
        if church.update_held:
            problems.append("update failed: read-only until retried on Releases")
        if not church.is_training:
            try:
                newest = _newest_backup(church)
            except OSError:
                problems.append("cannot inspect backups, check folder permissions")
            else:
                if newest is None:
                    problems.append("no backup found or newest file empty")
                elif now - newest > dt.timedelta(hours=BACKUP_STALE_HOURS):
                    problems.append(f"last backup {timezone.localtime(newest):%-d %b %H:%M}")
        info = licensing.for_church(church)
        state = info.state()
        if (not church.is_training and info.end and keep
                and (timezone.localdate() - info.end).days > keep):
            problems.append(f"licence ended {info.end:%-d %b %Y}: ready to archive")
        detail = "; ".join(problems) or f"Fine (licence: {state})."
        add(f"{church.name} ({church.code})", not problems, detail)
        checks[-1]["url"] = ("/console/releases/" if needs_release
                             else f"/console/churches/{church.code}/")
    checks.sort(key=lambda c: c["ok"])
    return checks


def backup_checks(ps, now):
    """Quick platform checks shared by the overview and full health inspection."""
    checks = []

    def add(name, ok, detail, url=""):
        checks.append({"name": name, "ok": ok, "detail": detail, "url": url})

    try:
        newest = _newest_control_backup()
    except OSError:
        add("Backup of the list of churches", False,
            "Cannot inspect backups. Check the backup folder and its permissions.")
    else:
        _control_status(newest, now, add)
    from console import offsite_copy
    ok, detail = offsite_copy.health(ps, now)
    add("Off-server copy of the backups", ok, detail, "/console/settings/offsite/")
    _restore_status(ps, now, add)
    return checks


def _control_status(newest, now, add):
    if newest is None:
        add("Backup of the list of churches", False,
            "None found. Add the hourly cron line for manage.py backup_control.")
    else:
        add("Backup of the list of churches",
            now - newest <= dt.timedelta(hours=BACKUP_STALE_HOURS),
            f"Last written {timezone.localtime(newest):%-d %b %H:%M}.")


def _restore_status(ps, now, add):
    from console.restore_test import STALE_DAYS
    if ps.last_restore_test is None:
        add("Monthly test restore", False,
            "Has never run. Add the monthly cron line for platform restore-test.")
    else:
        when = f"{timezone.localtime(ps.last_restore_test):%-d %b %Y}"
        if not ps.last_restore_test_ok:
            add("Monthly test restore", False, f"Failed on {when}: {ps.last_restore_test_detail}")
        elif now - ps.last_restore_test > dt.timedelta(days=STALE_DAYS):
            add("Monthly test restore", False, f"Last ran {when}. Check the cron line.")
        else:
            add("Monthly test restore", True, f"{when}: {ps.last_restore_test_detail}")


def alert_if_unhealthy(force=False):
    """Email the alert address when something is wrong, at most every 6 hours."""
    bad, _ = check_and_alert(force=force)
    return bad


def alert_mail_available():
    """The development fallback can report success after printing the email."""
    return settings.EMAIL_BACKEND not in {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.dummy.EmailBackend",
    }


def check_and_alert(force=False):
    """Return failed checks and the email outcome without obscuring a delivery failure."""
    from django.core.mail import send_mail
    from console.models import PlatformSettings
    ps = PlatformSettings.get()
    bad = [c for c in health() if not c["ok"]]
    if not bad or not ps.alert_email:
        return bad, "unconfigured" if bad else "healthy"
    if not alert_mail_available():
        return bad, "no_mail"
    if not force and ps.last_health_alert and \
            timezone.now() - ps.last_health_alert < dt.timedelta(hours=6):
        return bad, "throttled"
    body = "\n".join(f"- {c['name']}: {c['detail']}" for c in bad)
    try:
        sent = send_mail(f"Treasury: {len(bad)} problem(s)", body + "\n",
                         getattr(settings, "DEFAULT_FROM_EMAIL", None), [ps.alert_email])
        if not sent:
            return bad, "failed"
        ps.last_health_alert = timezone.now()
        ps.save(using="control", update_fields=["last_health_alert"])
    except Exception:  # noqa: BLE001
        logger.exception("Health alert email failed")
        return bad, "failed"
    return bad, "sent"


def heartbeat(field):
    from console.models import PlatformSettings
    try:
        PlatformSettings.objects.using("control").filter(
            pk=PlatformSettings.get().pk).update(**{field: timezone.now()})
    except Exception:  # noqa: BLE001 - a heartbeat must never stop the job
        logger.exception("heartbeat %s failed", field)


def platform_tick():
    """For run_jobs in multi-church mode, before visiting the churches: the
    heartbeat, churches waiting to be set up, and once a day the usage
    figures and health check."""
    from console import onboarding, provision
    from console.models import PlatformSettings
    heartbeat("last_jobs_run")
    done = provision.run_pending()
    onboarding.tick()
    ps = PlatformSettings.get()
    if ps.last_usage_run is None or timezone.now() - ps.last_usage_run > dt.timedelta(hours=24):
        measure_all()
        alert_if_unhealthy()
    return done
