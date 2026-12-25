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


def measure(church):
    """Refresh one church's figures. Never reads anything financial beyond a
    count of this month's gifts."""
    from django.contrib.auth.models import User
    from django.db.models import Max
    from console.models import ChurchUsage
    from tenants import context, licensing
    usage = ChurchUsage.objects.using("control").filter(church=church).first() \
        or ChurchUsage(church=church)
    usage.measured_at = timezone.now()
    try:
        with context.use(church):
            usage.pending_migrations = pending_migrations()
            if usage.pending_migrations == 0:
                from giving.models import Transaction
                usage.office_users = licensing.staff_users().count()
                usage.members = licensing.member_count()
                first = timezone.localdate().replace(day=1)
                usage.transactions_month = Transaction.objects.filter(date__gte=first).count()
                usage.last_activity = (User.objects.exclude(username__startswith="treasury-support-")
                                       .aggregate(m=Max("last_login"))["m"])
            usage.storage_bytes = _storage_bytes(church)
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
    elif applied:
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
    from console.models import ChurchUsage, MigrationRun
    usage = {u.church_id: u for u in ChurchUsage.objects.using("control").all()}
    rows = []
    for church in churches():
        last = MigrationRun.objects.using("control").filter(church=church).first()
        last_ok = MigrationRun.objects.using("control").filter(church=church, ok=True).first()
        rows.append({"church": church, "last": last, "last_ok": last_ok,
                     "usage": usage.get(church.pk)})
    return rows


# ---------------------------------------------------------------- health

def _newest_backup(church):
    folder = BACKUP_ROOT / church.code
    if not folder.is_dir():
        return None
    newest = None
    for p in folder.iterdir():
        if p.is_file() and p.name.startswith(("treasury-backup-", "treasury-full-backup-")):
            m = p.stat().st_mtime
            newest = m if newest is None or m > newest else newest
    return dt.datetime.fromtimestamp(newest, tz=dt.timezone.utc) if newest else None


def _newest_control_backup():
    """When the newest backup of the control database was written, or None."""
    folder = BACKUP_ROOT / "control"
    if not folder.is_dir():
        return None
    stamps = [p.stat().st_mtime for p in folder.iterdir()
              if p.is_file() and p.name.startswith("treasury-control-")]
    return dt.datetime.fromtimestamp(max(stamps), tz=dt.timezone.utc) if stamps else None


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
    newest = _newest_control_backup()
    if newest is None:
        add("Backup of the list of churches", False,
            "None found. Add the hourly cron line for manage.py backup_control.")
    else:
        add("Backup of the list of churches",
            now - newest <= dt.timedelta(hours=BACKUP_STALE_HOURS),
            f"Last written {timezone.localtime(newest):%-d %b %H:%M}.")
    from console import offsite_copy
    ok, detail = offsite_copy.health(ps, now)
    add("Off-server copy of the backups", ok, detail)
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
    for church in churches():
        problems = []
        try:
            with context.use(church):
                with connections["default"].cursor() as cur:
                    cur.execute("SELECT 1")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"database unreachable ({exc})")
        if church.update_held:
            problems.append("update failed: read-only until retried on Releases")
        if not church.is_training:
            newest = _newest_backup(church)
            if newest is None:
                problems.append("no backup found")
            elif now - newest > dt.timedelta(hours=BACKUP_STALE_HOURS):
                problems.append(f"last backup {timezone.localtime(newest):%-d %b %H:%M}")
        info = licensing.for_church(church)
        state = info.state()
        from tenants.models import LicenceSettings
        keep = LicenceSettings.get().archive_after_days
        if (not church.is_training and info.end and keep
                and (timezone.localdate() - info.end).days > keep):
            problems.append(f"licence ended {info.end:%-d %b %Y}: ready to archive")
        detail = "; ".join(problems) or f"Fine (licence: {state})."
        add(f"{church.name} ({church.code})", not problems, detail)
    checks.sort(key=lambda c: c["ok"])
    return checks


def alert_if_unhealthy(force=False):
    """Email the alert address when something is wrong, at most every 6 hours."""
    from django.core.mail import send_mail
    from console.models import PlatformSettings
    ps = PlatformSettings.get()
    bad = [c for c in health() if not c["ok"]]
    if not bad or not ps.alert_email:
        return bad
    if not force and ps.last_health_alert and \
            timezone.now() - ps.last_health_alert < dt.timedelta(hours=6):
        return bad
    body = "\n".join(f"- {c['name']}: {c['detail']}" for c in bad)
    try:
        send_mail(f"Treasury: {len(bad)} problem(s)", body + "\n",
                  getattr(settings, "DEFAULT_FROM_EMAIL", None), [ps.alert_email])
        ps.last_health_alert = timezone.now()
        ps.save(using="control", update_fields=["last_health_alert"])
    except Exception:  # noqa: BLE001
        logger.exception("Health alert email failed")
    return bad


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
