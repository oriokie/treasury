"""Off-server backups: make the copy, send it, prove it arrived, tidy old ones.

Runs from ``manage.py run_jobs`` (cron, every minute), so once a destination is
switched on in Settings -> Backups nothing has to be added on the server.
``manage.py backup_db`` also sends a copy that is due, for a server that runs
only that.

One copy at a time per server: churches sharing a server take turns, so twenty
of them set to 2 am do not all dump their databases at once.
"""
import datetime as dt
import hashlib
import logging
import os
import shutil
import socket
import tempfile
import time
import zipfile
from contextlib import contextmanager

from django.conf import settings
from django.db import connection
from django.utils import timezone

from core.models_offsite import OffsiteBackup, OffsiteRun
from core.services.backup_crypto import BackupKeyError, decrypt_file, encrypt_file
from core.services.offsite_storage import OffsiteError, destination

logger = logging.getLogger("treasury")

ATTEMPTS = 3                              # tries per night before giving up
RETRY_AFTER = dt.timedelta(minutes=20)    # times the number of tries so far
STALE_AFTER = dt.timedelta(minutes=30)
RECHECK_AFTER = dt.timedelta(days=30)
LATE_AFTER = dt.timedelta(hours=30)
_WORK_PREFIX = "treasury-offsite-"

Status, Trigger = OffsiteRun.Status, OffsiteRun.Trigger


def installation_id():
    """Names this copy of the app: which server, which folder, which database.
    A clone of the database running anywhere else gets a different answer.
    Where the server's name changes on its own (containers), set
    TREASURY_INSTALLATION_ID instead."""
    db = connection.settings_dict
    server = os.environ.get("TREASURY_INSTALLATION_ID") or socket.gethostname()
    text = "|".join(str(x or "") for x in (
        server, settings.BASE_DIR, db.get("HOST"), db.get("PORT"), db.get("NAME")))
    return hashlib.sha256(text.encode()).hexdigest()


def is_copy(cfg):
    return bool(cfg.enabled and cfg.installation and cfg.installation != installation_id())


# --------------------------------------------------------------------------
# When
# --------------------------------------------------------------------------

def last_slot(cfg, now=None):
    """The most recent moment a nightly copy was due."""
    now = timezone.localtime(now or timezone.now())
    slot = now.replace(hour=cfg.hour, minute=0, second=0, microsecond=0)
    return slot if slot <= now else slot - dt.timedelta(days=1)


def is_due(cfg, now=None):
    if not cfg.enabled:
        return False
    now = now or timezone.now()
    slot = last_slot(cfg, now)
    runs = OffsiteRun.objects.filter(created_at__gte=slot)
    if OffsiteRun.objects.filter(status__in=OffsiteRun.OPEN).exists() \
            or runs.filter(status=Status.DONE).exists():
        return False
    if cfg.enabled_at and cfg.enabled_at > slot:
        return False      # switched on since; that queued a first copy itself
    failed = runs.filter(status=Status.FAILED, trigger=Trigger.NIGHTLY)
    tries = failed.count()
    if tries >= ATTEMPTS:
        return False
    last = failed.first()
    return last is None or now - (last.finished_at or last.created_at) >= RETRY_AFTER * tries


def queue(cfg, trigger=Trigger.MANUAL, user=None):
    """Ask for a copy. Returns the run already waiting if there is one."""
    waiting = OffsiteRun.objects.filter(status__in=OffsiteRun.OPEN).first()
    return waiting or OffsiteRun.objects.create(trigger=trigger, kind=cfg.kind, created_by=user)


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------

def _work_prefix():
    # Scope abandoned work folders to the same installation as the lock.
    # A sibling copy sharing /tmp and the same Unix user may still be running.
    tag = hashlib.sha256(str(settings.BASE_DIR).encode()).hexdigest()[:12]
    return f"{_WORK_PREFIX}{tag}-"


@contextmanager
def _one_at_a_time():
    """Yields False if another process on this server is making a copy. The
    lock goes with the process, so a crash cannot leave it held."""
    try:
        import fcntl
    except ImportError:            # not on a POSIX system
        yield True
        return
    tag = hashlib.sha256(str(settings.BASE_DIR).encode()).hexdigest()[:12]
    path = os.path.join(tempfile.gettempdir(), f"{_WORK_PREFIX}{tag}.lock")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        # The lock is essential to prevent overlapping copies and rotation.
        # A broken lock path must fail closed, not permit an unlocked copy.
        logger.exception("Could not open the off-server backup lock")
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def tick(only_run=None):
    """One pass: finish what was queued, or make tonight's copy if it is due.
    Never raises. Returns the run worked on, or None."""
    try:
        cfg = OffsiteBackup.objects.filter(pk=1).first()
        if cfg is None or not (is_due(cfg) or OffsiteRun.objects.filter(
                status__in=OffsiteRun.OPEN).exists()):
            return None
        with _one_at_a_time() as mine:
            if not mine:
                return None
            cfg = OffsiteBackup.get()      # makes the recovery key if there is none
            _mark_stale()
            _clear_leftovers()
            run = OffsiteRun.objects.filter(status=Status.QUEUED).order_by("created_at").first()
            if run is None and is_due(cfg):
                run = queue(cfg, Trigger.NIGHTLY)
            if run is None or not _claim(run):
                return None
            execute(run, cfg)
            run.refresh_from_db()
            return run
    except Exception:  # noqa: BLE001 - the worker has other things to do
        logger.exception("Off-server backup pass failed")
        return None


def _claim(run):
    now = timezone.now()
    return OffsiteRun.objects.filter(pk=run.pk, status=Status.QUEUED).update(
        status=Status.RUNNING, started_at=now, touched_at=now) == 1


def _mark_stale():
    """A run nobody has touched for a while: its process died."""
    for run in OffsiteRun.objects.filter(status=Status.RUNNING,
                                         touched_at__lt=timezone.now() - STALE_AFTER):
        # a restored backup contains its own "running" row; that is not news
        _failed(run, "It stopped part-way: the server restarted or the process was ended.",
                tell=run.started_at > timezone.now() - dt.timedelta(days=1))


def _clear_leftovers():
    """A process killed mid-copy leaves its work folder, which holds an
    unencrypted backup, behind."""
    base = tempfile.gettempdir()
    for name in os.listdir(base):
        path = os.path.join(base, name)
        try:
            if name.startswith(_work_prefix()) and os.path.isdir(path) \
                    and not os.path.islink(path) and os.stat(path).st_uid == os.getuid() \
                    and time.time() - os.path.getmtime(path) > 6 * 3600:
                shutil.rmtree(path)
        except (OSError, AttributeError):
            continue


def _heartbeat(run):
    seen = [time.monotonic()]

    def beat():
        if time.monotonic() - seen[0] > 20:
            seen[0] = time.monotonic()
            OffsiteRun.objects.filter(pk=run.pk).update(touched_at=timezone.now())
    return beat


def execute(run, cfg):
    """Make, lock, send and check one copy. Records the outcome on the run."""
    beat = _heartbeat(run)
    try:
        if is_copy(cfg):
            raise OffsiteError("This looks like a copy of the live system, so nothing was sent. "
                               "If it is the live system, confirm that on the Backups page.")
        if not cfg.installation:      # carried over from the old setting
            OffsiteBackup.objects.filter(pk=cfg.pk).update(installation=installation_id())
        dest = destination(cfg, beat)
        with tempfile.TemporaryDirectory(prefix=_work_prefix()) as work:
            name, sealed = _sealed_archive(cfg, work)
            size, sha = os.path.getsize(sealed), _sha256(sealed)
            remote = dest.put(sealed, name)
            OffsiteRun.objects.filter(pk=run.pk).update(
                kind=cfg.kind, place=dest.place[:300], filename=name, remote_id=remote,
                size=size, sha256=sha, touched_at=timezone.now())
            remember(cfg, dest)
            there = dest.size(remote)
            if there is not None and there != size:
                raise OffsiteError(f"Only {there:,} of {size:,} bytes arrived.")
            detail = "" if there is not None else (
                "The storage does not report file sizes, so this was not confirmed.")
        run.refresh_from_db()
        if _check_is_due(run):
            check_copy(run, cfg, dest)
        OffsiteRun.objects.filter(pk=run.pk).update(
            status=Status.DONE, finished_at=timezone.now(), detail=detail)
    except (OffsiteError, BackupKeyError, RuntimeError) as exc:
        _failed(run, str(exc))
    except Exception as exc:  # noqa: BLE001 - reported on the page and by alert
        logger.exception("Off-server backup failed")
        _failed(run, f"{type(exc).__name__}: {exc}")
    else:
        _tidy(cfg, dest, run)


def _sealed_archive(cfg, work):
    from core.services.backup import full_backup_archive
    name, plain = full_backup_archive(include_files=cfg.include_files,
                                      credentials=True, folder=work)
    sealed = os.path.join(work, "sealed")
    encrypt_file(plain, sealed, cfg.recovery_key)
    os.unlink(plain)
    return name + ".enc", sealed


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def remember(cfg, dest):
    """Save what a destination learned while connecting."""
    if dest.learned:
        fresh = OffsiteBackup.get()
        options = fresh.options(dest.kind)
        options.update(dest.learned)
        fresh.set_options(dest.kind, options)
        fresh.save(update_fields=["config", "updated_at"])
        cfg.config = fresh.config


def _failed(run, why, tell=True):
    OffsiteRun.objects.filter(pk=run.pk).update(
        status=Status.FAILED, finished_at=timezone.now(), detail=why[:2000])
    if not tell:
        return
    cfg = OffsiteBackup.objects.filter(pk=1).first()
    if run.trigger == Trigger.NIGHTLY and cfg is not None and OffsiteRun.objects.filter(
            trigger=Trigger.NIGHTLY, status=Status.FAILED,
            created_at__gte=last_slot(cfg)).count() < ATTEMPTS:
        return      # it will be tried again; tell people once, when it won't
    _alert(why)


def _alert(why):
    from django.urls import reverse
    from core import roles
    from core.models import SiteConfig
    from core.services import notifications
    message = f"Off-server backup failed: {why}"[:255]
    notifications.notify(notifications.Notification.Kind.GENERAL, message,
                         link=reverse("offsite_backups"), audience=roles.can_approve)
    try:
        cfg = SiteConfig.get()
        phone = (cfg.error_alert_phone or "").strip()
        if cfg.error_alerts_enabled and phone and cfg.sms_enabled:
            from core.services.sms import send_sms
            send_sms(phone, message, cfg, system=True)
    except Exception:  # noqa: BLE001 - the in-app notice is already there
        logger.exception("Could not text the backup alert")


# --------------------------------------------------------------------------
# Checking and tidying
# --------------------------------------------------------------------------

def _check_is_due(run):
    """The first copy at a new place, then one a month, is fetched back."""
    return not OffsiteRun.objects.filter(
        kind=run.kind, place=run.place,
        checked_at__gte=timezone.now() - RECHECK_AFTER).exists()


def check_copy(run, cfg, dest):
    """Download a copy and open it as a restore would: same bytes, the
    recovery key fits, every file in it reads, and the database is inside."""
    from core.services.backup import _open_full_backup
    with tempfile.TemporaryDirectory(prefix=_work_prefix()) as work:
        sealed, plain = os.path.join(work, "sealed"), os.path.join(work, "plain.zip")
        with open(sealed, "wb") as out:
            dest.get(run.remote_id, out)
        if _sha256(sealed) != run.sha256:
            raise OffsiteError("The copy that came back is not the one that was sent.")
        decrypt_file(sealed, plain, cfg.recovery_key)
        archive = _open_full_backup(plain)
        if not isinstance(archive, dict):
            raise OffsiteError(archive or "The copy that came back is not a full backup.")
        with archive["zip"] as zf:
            try:
                bad = zf.testzip()
            except (zipfile.BadZipFile, OSError):
                bad = "the archive"
            if bad:
                raise OffsiteError(f"The copy that came back is damaged ({bad}).")
            if not zf.getinfo(archive["database"]).file_size:
                raise OffsiteError("The copy that came back has an empty database in it.")
    OffsiteRun.objects.filter(pk=run.pk).update(checked_at=timezone.now())


def _tidy(cfg, dest, run):
    """Delete copies beyond the newest ``keep``. Only files this app recorded
    sending to this same place: anything else in the folder is not ours."""
    try:
        old = OffsiteRun.objects.filter(
            status=Status.DONE, removed_at=None, kind=run.kind,
            place=OffsiteRun.objects.get(pk=run.pk).place).exclude(remote_id="")
        for past in list(old)[max(1, cfg.keep):]:
            dest.delete(past.remote_id)
            OffsiteRun.objects.filter(pk=past.pk).update(removed_at=timezone.now())
    except Exception as exc:  # noqa: BLE001 - the new copy is safe; say so and go on
        logger.warning("Off-server backup: could not delete an old copy: %s", exc)
        OffsiteRun.objects.filter(pk=run.pk).update(
            detail=f"Sent, but an old copy could not be deleted. {exc}"[:2000])


# --------------------------------------------------------------------------
# For the page
# --------------------------------------------------------------------------

def health(cfg):
    """(level, sentence) for the top of the page; level is ok, warn or bad."""
    if not cfg.enabled:
        return "bad", "Off-server backups are off. If this server is lost, its backups go with it."
    if is_copy(cfg):
        return "bad", ("Paused. This looks like a copy of the live system, and a copy must not "
                       "send over the live backups.")
    if cfg.unreadable:
        return "bad", "The saved details cannot be read on this server. Enter them again."
    latest = OffsiteRun.objects.filter(status=Status.DONE).first()
    ended = OffsiteRun.objects.exclude(status__in=OffsiteRun.OPEN).first()
    if latest is None:
        if ended is not None:
            return "bad", f"No copy has been sent yet. The last try failed: {ended.detail}"
        return "warn", "Switched on. The first copy has not been sent yet."
    when = timezone.localtime(latest.finished_at).strftime("%d %b %Y at %H:%M")
    if timezone.now() - latest.finished_at > LATE_AFTER:
        return "bad", f"No copy has been sent since {when}."
    if ended.status == Status.FAILED:
        return "warn", f"The last try failed. The newest good copy was sent on {when}."
    return "ok", f"Working. The last copy was sent on {when}."
