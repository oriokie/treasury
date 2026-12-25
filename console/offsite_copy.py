"""The platform's off-server copy: every night, the newest backup of each
church and of the control database (the list of churches, licences,
invoices and payments) goes to one place Treasury's owner chooses, away
from this server.

Each church can also send its own copies (Settings, Backups). This copy is
the platform's own, so that losing the server never loses a church that
did not set one up, or the billing records.

    manage.py platform offsite-copy [--alert]     # nightly, after the backups

The files are already encrypted on the server (backup_db, backup_control);
they are sent as they are. Restoring one needs the key in the server's
.env (TREASURY_ENCRYPTION_KEY, or DJANGO_SECRET_KEY where that is unset;
each church's own key is kept in the control database under it), so keep
a copy of that file somewhere safe that is not this server.

Google Drive is left out: it needs a sign-in page this console does not
have. Amazon S3, Backblaze B2, SFTP and WebDAV need only typed details.
"""
import datetime as dt
import json
import logging

from django.utils import timezone

from core.services.offsite_storage import DESTINATIONS, Kind, OffsiteError
from tenants import secrets as platform_secrets

logger = logging.getLogger(__name__)

KINDS = (Kind.S3, Kind.B2, Kind.SFTP, Kind.WEBDAV)
#: the Health page turns red when the last good copy is older than this
STALE_HOURS = 36
#: a run stops sending after this many files go wrong in a row
MAX_FAILURES = 3


class CopyError(Exception):
    pass


def choices():
    return [(k, Kind(k).label) for k in KINDS]


def fields(kind):
    return DESTINATIONS[kind].fields


def _unreadable(ps):
    """True when the saved details were encrypted with another key."""
    from core import fields
    return bool(ps.offsite_config) and \
        platform_secrets.decrypt(ps.offsite_config).startswith(fields._PREFIX)


def _all(ps):
    if not ps.offsite_config or _unreadable(ps):
        return {}
    text = platform_secrets.decrypt(ps.offsite_config)
    try:
        return json.loads(text or "{}")
    except ValueError:
        return {}


def options(ps, kind=None):
    return dict(_all(ps).get(kind or ps.offsite_kind) or {})


def save(ps, kind, typed):
    """Check and keep the details typed for ``kind`` (a blank secret keeps
    the saved one) and make it the chosen destination. Raises CopyError."""
    if kind not in KINDS:
        raise CopyError("Choose where the copies should go.")
    cls = DESTINATIONS[kind]
    saved = options(ps, kind)
    values = {}
    for f in cls.fields:
        text = typed.get(f.name, "") or ""
        text = text if f.multiline else text.strip()
        values[f.name] = text or (saved.get(f.name, "") if f.secret else "")
    if kind == Kind.SFTP:
        # one way of signing in: a newly typed password replaces a saved key
        # and the other way round
        if typed.get("password") and not (typed.get("private_key") or "").strip():
            values["private_key"] = ""
        elif (typed.get("private_key") or "").strip() and not typed.get("password"):
            values["password"] = ""
    try:
        values = cls.clean(values)
    except OffsiteError as exc:
        raise CopyError(str(exc)) from exc
    # keep the server's identity learned while connecting, unless the
    # server itself changed
    if kind == Kind.SFTP and all(saved.get(n, "") == values.get(n, "")
                                 for n in ("host", "port")):
        values = {**saved, **values}
    previous = place_key(ps)
    every = _all(ps)
    every[kind] = values
    ps.offsite_config = platform_secrets.encrypt(json.dumps(every))
    ps.offsite_kind = kind
    ps.offsite_tested_at = None
    changed = ["offsite_config", "offsite_kind", "offsite_tested_at", "updated_at"]
    if previous != place_key(ps):
        # Connecting to a new destination does not put the backups there.
        ps.last_offsite_copy = ps.last_offsite_ok = None
        ps.last_offsite_detail = ""
        changed.extend(["last_offsite_copy", "last_offsite_ok", "last_offsite_detail"])
    ps.save(using="control", update_fields=changed)


def _remember(ps, dest):
    """Keep what the destination learned while connecting (an SFTP server's
    identity), so it must be the same server ever after."""
    if not dest.learned:
        return
    every = _all(ps)
    every[ps.offsite_kind] = {**every.get(ps.offsite_kind, {}), **dest.learned}
    ps.offsite_config = platform_secrets.encrypt(json.dumps(every))
    ps.save(using="control", update_fields=["offsite_config", "updated_at"])


#: the details that say where copies land, as against how to sign in there
PLACE_FIELDS = ("bucket", "region", "endpoint", "folder", "host", "port", "url")


def place_key(ps):
    """Which place the chosen destination sends to. A different service,
    bucket, server or folder is a different place, so its copies start
    afresh; a new password for the same place is not."""
    import hashlib
    o = options(ps)
    ident = [ps.offsite_kind] + [(o.get(n) or "").strip().rstrip("/")
                                 for n in PLACE_FIELDS]
    return hashlib.sha256(json.dumps(ident).encode()).hexdigest()


def destination(ps):
    if ps.offsite_kind not in KINDS:
        raise CopyError("No off-server destination is set up. Choose one under "
                        "Settings, Off-server copy.")
    if _unreadable(ps):
        raise CopyError("The saved details can't be read on this server: the platform key "
                        "has changed. Enter them again.")
    return DESTINATIONS[ps.offsite_kind](options(ps))


def test(ps):
    """Send a small file, read it back and delete it. Returns a sentence;
    raises CopyError."""
    dest = destination(ps)
    try:
        said = dest.test()
    except OffsiteError as exc:
        raise CopyError(str(exc)) from exc
    _remember(ps, dest)
    ps.offsite_tested_at = timezone.now()
    ps.save(using="control", update_fields=["offsite_tested_at", "updated_at"])
    return said


# ---------------------------------------------------------------- the copy

def files(root=None):
    """[(source, path)] for the newest backup of the control database and of
    each church that is not a training copy."""
    from console import ops
    from console.restore_test import newest_backup
    from tenants.models import Church
    root = root or ops.BACKUP_ROOT
    out = []
    folder = root / "control"
    if folder.is_dir():
        control = [p for p in folder.iterdir()
                   if p.is_file() and p.name.startswith("treasury-control-")]
        if control:
            out.append(("control", max(control, key=lambda p: p.stat().st_mtime)))
    for church in Church.objects.using("control").filter(is_training=False).order_by("code"):
        newest = newest_backup(church, root)
        if newest is not None:
            out.append((church.code, newest))
    return out


def remote_name(source, path):
    return f"{source}--{path.name}"


def run(ps=None, root=None, now=None):
    """Send every newest backup not sent yet, check each arrived whole, and
    tidy away copies older than the days kept. Returns (ok, detail) and keeps
    them on the platform settings for the Health page."""
    from console.models import OffsiteCopy, PlatformSettings
    ps = ps or PlatformSettings.get()
    now = now or timezone.now()
    sent, skipped, problems = [], 0, []
    try:
        dest = destination(ps)
        place = place_key(ps)
        found = files(root)
        if not any(source == "control" for source, _ in found):
            problems.append("no backup of the list of churches on the server "
                            "(manage.py backup_control)")
        failures = 0
        for source, path in found:
            name = remote_name(source, path)
            if OffsiteCopy.objects.using("control").filter(place=place, name=name).exists():
                skipped += 1
                continue
            if failures >= MAX_FAILURES:
                problems.append(f"{source}: not sent, after {failures} failures in a row")
                continue
            try:
                # backup_db explicitly permits local plaintext via --no-encrypt.
                # That choice does not authorise sending the raw church books
                # off-server. Also reject old fake .enc files written while
                # field encryption was disabled (they had no enc1 header).
                with path.open("rb") as fh:
                    if path.suffix != ".enc" or fh.read(5) != b"enc1:":
                        raise OffsiteError("newest backup is not encrypted; "
                                           "run the encrypted backup command first")
                size = path.stat().st_size
                remote = dest.put(str(path), name)
                there = dest.size(remote)
                if there is not None and there != size:
                    raise OffsiteError(f"{there:,} bytes arrived of {size:,}")
            except (OffsiteError, OSError) as exc:
                failures += 1
                problems.append(f"{source}: {exc}")
                continue
            failures = 0
            OffsiteCopy.objects.using("control").create(
                name=name, source=source, kind=ps.offsite_kind, place=place,
                remote_id=remote, size=size, sent_at=now)
            sent.append(source)
        _remember(ps, dest)
        problems += tidy(dest, ps, now)
    except CopyError as exc:
        problems.append(str(exc))
    ok = not problems
    parts = [f"{len(sent)} sent" + (f" ({', '.join(sent)})" if sent else ""),
             f"{skipped} already there"]
    detail = "; ".join(parts) + ("" if ok else ". Problems: " + "; ".join(problems))
    PlatformSettings.objects.using("control").filter(pk=ps.pk).update(
        last_offsite_copy=now, last_offsite_ok=ok, last_offsite_detail=detail[:2000])
    return ok, detail


def tidy(dest, ps, now):
    """Delete copies older than the days kept, but never the newest copy of
    any church or of the control database. Only copies at the place now
    chosen: what went to an earlier place is left there. Returns problems."""
    from console.models import OffsiteCopy
    place = place_key(ps)
    keep = max(3, ps.offsite_keep_days or 30)
    cutoff = now - dt.timedelta(days=keep)
    newest = {}
    for c in OffsiteCopy.objects.using("control").filter(place=place) \
            .order_by("source", "-sent_at"):
        newest.setdefault(c.source, c.pk)
    problems = []
    old = OffsiteCopy.objects.using("control").filter(place=place, sent_at__lt=cutoff) \
        .exclude(pk__in=newest.values())
    for c in old:
        try:
            dest.delete(c.remote_id)
        except OffsiteError as exc:
            problems.append(f"could not delete the old copy {c.name}: {exc}")
            continue
        c.delete(using="control")
    return problems


def health(ps, now=None):
    """(ok, detail) for the Health page."""
    now = now or timezone.now()
    if ps.offsite_kind not in KINDS:
        return False, ("Not set up: if this server is lost, so are the backups. Choose a "
                       "destination under Settings, Off-server copy.")
    if ps.last_offsite_copy is None:
        return False, "Set up, but has never run. Add the nightly cron line for " \
                      "platform offsite-copy."
    when = f"{timezone.localtime(ps.last_offsite_copy):%-d %b %H:%M}"
    if not ps.last_offsite_ok:
        return False, f"Went wrong on {when}: {ps.last_offsite_detail}"
    if now - ps.last_offsite_copy > dt.timedelta(hours=STALE_HOURS):
        return False, f"Last ran {when}. Check the cron line."
    return True, f"{when}: {ps.last_offsite_detail}"
