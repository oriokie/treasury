"""Licences (SaaS plan, phase 4): what a church may use, until when, and what
happens after.

A church's licence lives in the control database (tenants.models.Licence).
The app reads it on every request through a short in-process cache and acts
on its state:

    trial      the first days after signup: everything in the plan, a countdown
    active     inside a paid term
    expiring   the last days of the term: the treasurer is warned
    grace      just after the end date: full use, every office user is warned
    readonly   later: every page and report opens, nothing can be changed
    suspended  later still: only the renewal page and a full data download
    archived   long suspended: due to be taken offline (a platform step)

Nothing here ever deletes a record or removes a user.

Where no licence applies, the church has every module with no end date:
single-church mode (KWS today), a church with no licence row, and any code
running outside a church. A church on its own server can instead be given a
licence file signed by the platform (``TREASURY_LICENCE_FILE``), checked
offline against the platform's public key.
"""
import base64
import dataclasses
import datetime as dt
import json
import logging
import os
import threading
import time
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from tenants import context

logger = logging.getLogger(__name__)

TRIAL = "trial"
ACTIVE = "active"
EXPIRING = "expiring"
GRACE = "grace"
READONLY = "readonly"
SUSPENDED = "suspended"
ARCHIVED = "archived"

STATE_LABELS = {TRIAL: "Trial", ACTIVE: "Active", EXPIRING: "Ending soon",
                GRACE: "Grace period", READONLY: "Read-only",
                SUSPENDED: "Suspended", ARCHIVED: "Archived"}

#: states in which the church's books may not be changed
LOCKED = (READONLY, SUSPENDED, ARCHIVED)
#: states in which only renewal and a data download are open
SHUT = (SUSPENDED, ARCHIVED)

DEFAULTS = {"trial_days": 30, "expiring_days": 30, "grace_days": 14,
            "readonly_until_day": 90, "archive_after_days": 365}


@dataclasses.dataclass(frozen=True)
class LicenceInfo:
    """A licence as the app sees it, wherever it came from."""
    source: str                      # "none", "control" or "file"
    plan_code: str = ""
    plan_name: str = "Every module"
    modules: frozenset = None        # None: every module
    readonly_modules: frozenset = frozenset()
    term: str = "open"
    starts_on: dt.date = None
    ends_on: dt.date = None
    extended_until: dt.date = None
    staff_user_limit: int = None
    member_limit: int = None
    price: Decimal = Decimal("0")
    currency: str = "KES"
    includes_training: bool = True
    trial_days: int = 30
    expiring_days: int = 30
    grace_days: int = 14
    readonly_until_day: int = 90
    archive_after_days: int = 365
    support_contact: str = ""
    church_code: str = ""
    problem: str = ""                # a licence file that could not be trusted

    @property
    def unlimited(self):
        return self.source == "none"

    @property
    def end(self):
        """The last day of full use before the grace period: the paid end,
        or a later hand extension."""
        if self.ends_on is None:
            return None
        if self.extended_until and self.extended_until > self.ends_on:
            return self.extended_until
        return self.ends_on

    def state(self, today=None):
        if self.problem:
            return READONLY
        end = self.end
        if end is None:
            return ACTIVE
        today = today or timezone.localdate()
        if today <= end:
            if self.term == "trial":
                return TRIAL
            if (end - today).days < self.expiring_days:
                return EXPIRING
            return ACTIVE
        over = (today - end).days
        if over <= self.grace_days:
            return GRACE
        if over <= self.readonly_until_day:
            return READONLY
        if over <= self.readonly_until_day + self.archive_after_days:
            return SUSPENDED
        return ARCHIVED

    def days_left(self, today=None):
        """Days of full use left (counting today), or None with no end."""
        end = self.end
        if end is None:
            return None
        today = today or timezone.localdate()
        if today <= end:
            return (end - today).days + 1
        over = (today - end).days
        return max(0, self.grace_days - over + 1)

    def milestones(self):
        """The dates the state changes, for the Plan and billing page."""
        end = self.end
        if end is None:
            return {}
        return {
            "end": end,
            "grace_ends": end + dt.timedelta(days=self.grace_days),
            "readonly_ends": end + dt.timedelta(days=self.readonly_until_day),
            "archive_due": end + dt.timedelta(
                days=self.readonly_until_day + self.archive_after_days),
        }

    def includes(self, module_key):
        return self.modules is None or module_key in self.modules


UNLIMITED = LicenceInfo(source="none")


# ---------------------------------------------------------------------------
# Reading the current church's licence
# ---------------------------------------------------------------------------

TTL_SECONDS = 60
_lock = threading.Lock()
_cache = {}          # church pk -> (expires_at, LicenceInfo)
_file_cache = {}     # path -> (mtime, LicenceInfo)


def clear():
    with _lock:
        _cache.clear()
        _file_cache.clear()


def current():
    """The licence that applies to the request or command being served."""
    if not context.multi_church():
        path = getattr(settings, "TREASURY_LICENCE_FILE", "") or ""
        return from_file(path) if path else UNLIMITED
    church = context.current()
    if church is None:
        return UNLIMITED
    return for_church(church)


def for_church(church):
    """A church's licence. A training copy runs on the licence of the church
    it copies."""
    if church.is_training and church.parent_id:
        church_id = church.parent_id
    else:
        church_id = church.pk
    now = time.monotonic()
    with _lock:
        hit = _cache.get(church_id)
        if hit and hit[0] > now:
            return hit[1]
    info = _load(church_id)
    with _lock:
        _cache[church_id] = (now + TTL_SECONDS, info)
    return info


def _platform_settings():
    from tenants.models import LicenceSettings
    try:
        row = LicenceSettings.objects.using("control").filter(pk=1).first()
    except Exception:  # noqa: BLE001 - tables not there yet: never block
        return dict(DEFAULTS, currency="KES", support_contact="")
    if row is None:
        return dict(DEFAULTS, currency="KES", support_contact="")
    return {"trial_days": row.trial_days, "expiring_days": row.expiring_days,
            "grace_days": row.grace_days, "readonly_until_day": row.readonly_until_day,
            "archive_after_days": row.archive_after_days, "currency": row.currency,
            "support_contact": row.support_contact}


def _load(church_id):
    from tenants.models import Licence
    try:
        lic = (Licence.objects.using("control").select_related("plan", "church")
               .filter(church_id=church_id).first())
    except Exception:  # noqa: BLE001 - before the licence tables exist
        logger.exception("Could not read the licence of church %s", church_id)
        return UNLIMITED
    if lic is None:
        return UNLIMITED
    return info_from_licence(lic)


def info_from_licence(lic, platform=None):
    p = platform or _platform_settings()
    return LicenceInfo(
        source="control",
        plan_code=lic.plan.code if lic.plan_id else "custom",
        plan_name=lic.plan.name if lic.plan_id else "Custom",
        modules=frozenset(lic.modules or ()),
        readonly_modules=frozenset(lic.readonly_modules or ()) - frozenset(lic.modules or ()),
        term=lic.term, starts_on=lic.starts_on, ends_on=lic.ends_on,
        extended_until=lic.extended_until,
        staff_user_limit=lic.staff_user_limit, member_limit=lic.member_limit,
        price=lic.price, currency=lic.currency, includes_training=lic.includes_training,
        trial_days=p["trial_days"], expiring_days=p["expiring_days"],
        grace_days=lic.grace_days if lic.grace_days is not None else p["grace_days"],
        readonly_until_day=(lic.readonly_until_day if lic.readonly_until_day is not None
                            else p["readonly_until_day"]),
        archive_after_days=p["archive_after_days"],
        support_contact=p["support_contact"], church_code=lic.church.code)


def state(today=None):
    return current().state(today)


def is_locked():
    """True when the church's books may not be changed (read-only or worse)."""
    return current().state() in LOCKED


# ---------------------------------------------------------------------------
# Modules and users
# ---------------------------------------------------------------------------

def licensed_modules(all_keys):
    """The module keys the licence lets the church use."""
    info = current()
    if info.modules is None:
        return set(all_keys)
    return {k for k in all_keys if k in info.modules}


def readonly_modules():
    """Modules that left the licence: visible, never changed."""
    return set(current().readonly_modules)


def staff_users():
    """Office users who count against the limit: active, holding an office
    role, not a platform superuser. Portal members never count."""
    from django.contrib.auth.models import User
    from core.roles import OFFICE_ROLES
    return (User.objects.filter(is_active=True, is_superuser=False,
                                groups__name__in=OFFICE_ROLES).distinct())


def staff_limit_message(adding=1, exclude_user=None):
    """None when ``adding`` more office users fit the licence, otherwise the
    message to show. ``exclude_user`` is already counted (an edit)."""
    limit = current().staff_user_limit
    if limit is None:
        return None
    qs = staff_users()
    if exclude_user is not None and exclude_user.pk:
        qs = qs.exclude(pk=exclude_user.pk)
    used = qs.count()
    if used + adding <= limit:
        return None
    return (f"Your plan allows {limit} office user{'s' if limit != 1 else ''} and "
            f"{used} {'is' if used == 1 else 'are'} in use. Deactivate one, or ask "
            f"for more users on Plan and billing. Member portal logins don't count.")


def member_count():
    from members.models import Member
    qs = Member.objects.all()
    if "active" in {f.name for f in Member._meta.concrete_fields}:
        qs = qs.filter(active=True)
    return qs.count()


# ---------------------------------------------------------------------------
# Changing a licence (platform staff: the licence command, later the console
# and the payment matcher). Every change is logged with who and why.
# ---------------------------------------------------------------------------

def _need_reason(reason):
    """Checked before anything changes, so a refused change leaves the
    licence exactly as it was."""
    if not (reason or "").strip():
        raise ValueError("Give a reason for the licence change.")


def _save(lic, by, action, reason, before):
    """Save the licence and its log entry together: either both are kept or
    neither is."""
    from tenants.models import LicenceChange
    _need_reason(reason)
    with transaction.atomic(using="control"):
        lic.save(using="control")
        LicenceChange.objects.using("control").create(
            licence=lic, by=by or "unknown", action=action, reason=reason.strip(),
            before=before, after=lic.snapshot())
    clear()


def check_modules(keys):
    """Refuse a module list with a module whose needed module is missing."""
    from core.modules import missing_dependencies
    problems = missing_dependencies(keys)
    if problems:
        raise ValueError(" ".join(problems))


def _set_modules(lic, new_modules, check=True):
    """Modules that leave the licence stay visible as read-only, so their
    history can still be seen; modules that come back are writable again."""
    old = set(lic.modules or ())
    new = set(new_modules)
    if check:
        check_modules(new)
    ro = (set(lic.readonly_modules or ()) | (old - new)) - new
    lic.modules = sorted(new)
    lic.readonly_modules = sorted(ro)


def ensure_licence(church, by="system"):
    """The church's licence row, creating an every-module, no-end one."""
    from tenants.models import Licence, Plan
    lic = Licence.objects.using("control").filter(church=church).first()
    if lic is not None:
        return lic
    complete = Plan.objects.using("control").filter(code="complete").first()
    from core.modules import OPTIONAL
    lic = Licence(church=church, plan=complete, term=Licence.OPEN,
                  modules=sorted(m.key for m in OPTIONAL), includes_training=True)
    _save(lic, by, "created", "Every module, no end date.", {})
    return lic


def start_trial(church, plan, by, reason="New church trial.", today=None):
    from tenants.models import Licence
    _need_reason(reason)
    today = today or timezone.localdate()
    days = _platform_settings()["trial_days"]
    lic = Licence.objects.using("control").filter(church=church).first() or Licence(church=church)
    before = lic.snapshot() if lic.pk else {}
    lic.plan = plan
    _set_modules(lic, plan.modules or ())
    lic.readonly_modules = []
    lic.term = Licence.TRIAL
    lic.starts_on = today
    lic.ends_on = today + dt.timedelta(days=days - 1)
    lic.extended_until = None
    lic.staff_user_limit = plan.staff_user_limit
    lic.member_limit = plan.member_limit
    lic.price = Decimal("0")
    lic.price_negotiated = False
    lic.currency = plan.currency
    lic.includes_training = plan.includes_training
    _save(lic, by, "trial", reason, before)
    return lic


def change_plan(lic, plan, by, reason, term=None, price=None):
    """Move to another plan: its modules, limits and price. Modules it drops
    become read-only. Dates are left alone."""
    _need_reason(reason)
    before = lic.snapshot()
    lic.plan = plan
    _set_modules(lic, plan.modules or ())
    lic.staff_user_limit = plan.staff_user_limit
    lic.member_limit = plan.member_limit
    lic.includes_training = plan.includes_training
    lic.currency = plan.currency
    if term:
        lic.term = term
    if price is not None:
        lic.price = Decimal(str(price))
        lic.price_negotiated = True
    else:
        lic.price = term_price(plan, lic.term)
        lic.price_negotiated = False
    _save(lic, by, "plan", reason, before)
    return lic


def set_modules(lic, add=(), remove=(), by="", reason="", at_renewal=False):
    """Add modules now; remove them now, or (``at_renewal``) when the licence
    next renews, which is how the plan says a removal mid-term works."""
    _need_reason(reason)
    before = lic.snapshot()
    pending = set(lic.remove_at_renewal or ()) - set(add)
    if at_renewal:
        pending |= set(remove) & set(lic.modules or ())
        remove = ()
    new = (set(lic.modules or ()) | set(add)) - set(remove)
    # what is left after renewal must work too, or the renewal would fail
    check_modules(new - pending)
    lic.remove_at_renewal = sorted(pending)
    _set_modules(lic, new)
    _save(lic, by, "modules", reason, before)
    return lic


def _kept_at_renewal(lic):
    """The modules left once the removals booked for renewal are made. A
    module that a kept module needs stays, so a payment can never fail to
    renew because of the module list."""
    from core.modules import BY_KEY
    current = set(lic.modules or ())
    kept = current - set(lic.remove_at_renewal or ())
    changed = True
    while changed:
        changed = False
        for key in list(kept):
            mod = BY_KEY.get(key)
            for dep in (mod.depends if mod else ()):
                if dep in current and dep not in kept:
                    kept.add(dep)
                    changed = True
    return kept


def update(lic, by, reason, **fields):
    """Change plain fields (limits, price, dates, overrides)."""
    allowed = {"staff_user_limit", "member_limit", "price", "currency",
               "includes_training", "grace_days", "readonly_until_day",
               "starts_on", "ends_on", "term"}
    _need_reason(reason)
    for name in fields:
        if name not in allowed:
            raise ValueError(f"{name} cannot be changed here.")
    before = lic.snapshot()
    old_price = Decimal(str(lic.price or 0))
    for name, value in fields.items():
        setattr(lic, name, value)
    if "price" in fields and Decimal(str(fields["price"] or 0)) != old_price:
        # a price changed by hand is an agreed one; the same price sent
        # again with other changes (the console form) leaves it as it was
        lic.price_negotiated = True
    _save(lic, by, "update", reason, before)
    return lic


def term_price(plan, term):
    if plan is None:
        return Decimal("0")
    if term == "annual":
        return plan.annual_price
    if term == "monthly":
        return plan.monthly_price
    return Decimal("0")


def _add_term(start, term):
    """The last day of a term that starts on ``start``."""
    if term == "annual":
        try:
            nxt = start.replace(year=start.year + 1)
        except ValueError:          # 29 February
            nxt = start.replace(year=start.year + 1, day=28) + dt.timedelta(days=1)
        return nxt - dt.timedelta(days=1)
    if term == "monthly":
        y, m = (start.year + (start.month // 12), start.month % 12 + 1)
        import calendar
        day = min(start.day, calendar.monthrange(y, m)[1])
        return dt.date(y, m, day) - dt.timedelta(days=1)
    raise ValueError(f"A {term} licence cannot be renewed by term.")


def renew(lic, by, reason, term=None, today=None):
    """Add one paid term. It runs on from the old end date, so paying early
    loses nothing; a church that renews after its grace period starts its
    new term on the day it renews, so it does not pay for time it could not
    use. A hand extension is cleared: the paid dates take over."""
    from tenants.models import Licence
    _need_reason(reason)
    today = today or timezone.localdate()
    term = term or (lic.term if lic.term in (Licence.MONTHLY, Licence.ANNUAL)
                    else Licence.ANNUAL)
    before = lic.snapshot()
    old_term = lic.term
    info = info_from_licence(lic)
    if lic.ends_on is None:
        start = today
    else:
        # a trial has no grace to run on through: paid after it, the term
        # starts on the day of payment
        carry = 0 if lic.term == Licence.TRIAL else info.grace_days
        # paid inside a hand extension still counts from the paid end
        if today <= info.end + dt.timedelta(days=carry):
            start = lic.ends_on + dt.timedelta(days=1)
        else:
            start = today
    lic.starts_on = start
    lic.ends_on = _add_term(start, term)
    lic.term = term
    lic.extended_until = None
    if lic.remove_at_renewal:
        # removals take effect at renewal: those modules go read-only now
        _set_modules(lic, _kept_at_renewal(lic), check=False)
        lic.remove_at_renewal = []
    if lic.plan_id and not (lic.price_negotiated and term == old_term):
        # the plan's current price, unless an agreed price runs on for the
        # same term
        lic.price = term_price(lic.plan, term)
        lic.price_negotiated = False
    _save(lic, by, "renewed", reason, before)
    return lic


def extend(lic, until, by, reason):
    """A hand extension (a board still approving the payment). Renewal still
    counts from the paid end date."""
    _need_reason(reason)
    before = lic.snapshot()
    lic.extended_until = until
    _save(lic, by, "extended", reason, before)
    return lic


def make_unlimited(lic, by, reason):
    from core.modules import OPTIONAL
    from tenants.models import Licence, Plan
    _need_reason(reason)
    before = lic.snapshot()
    lic.plan = Plan.objects.using("control").filter(code="complete").first()
    _set_modules(lic, [m.key for m in OPTIONAL])
    lic.term = Licence.OPEN
    lic.ends_on = None
    lic.extended_until = None
    lic.staff_user_limit = None
    lic.member_limit = None
    lic.includes_training = True
    _save(lic, by, "unlimited", reason, before)
    return lic


# ---------------------------------------------------------------------------
# Signed licence files, for a church that runs Treasury on its own server
# ---------------------------------------------------------------------------

FILE_FIELDS = ("church_code", "church_name", "plan_code", "plan_name", "modules",
               "readonly_modules", "term", "starts_on", "ends_on", "staff_user_limit",
               "member_limit", "includes_training", "grace_days",
               "readonly_until_day", "archive_after_days", "expiring_days",
               "support_contact", "issued_at")


def _canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def licence_payload(lic, platform=None):
    info = info_from_licence(lic, platform)
    return {
        "church_code": lic.church.code, "church_name": lic.church.name,
        "plan_code": info.plan_code, "plan_name": info.plan_name,
        "modules": sorted(info.modules), "readonly_modules": sorted(info.readonly_modules),
        "term": info.term,
        "starts_on": info.starts_on.isoformat() if info.starts_on else None,
        "ends_on": info.end.isoformat() if info.end else None,
        "staff_user_limit": info.staff_user_limit, "member_limit": info.member_limit,
        "includes_training": info.includes_training, "grace_days": info.grace_days,
        "readonly_until_day": info.readonly_until_day,
        "archive_after_days": info.archive_after_days,
        "expiring_days": info.expiring_days,
        "support_contact": info.support_contact,
        "issued_at": timezone.now().replace(microsecond=0).isoformat(),
    }


def sign(payload, private_key_pem):
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    signature = key.sign(_canonical(payload))
    return json.dumps({"licence": payload,
                       "signature": base64.b64encode(signature).decode()},
                      indent=2, sort_keys=True)


def generate_keypair():
    """(private PEM, public PEM) for a new platform signing key."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo)
    return private, public


def _public_key():
    raw = getattr(settings, "TREASURY_LICENCE_PUBLIC_KEY", "") or ""
    if raw and os.path.exists(raw):
        with open(raw, "rb") as fh:
            raw = fh.read()
    return raw.encode() if isinstance(raw, str) else raw


def verify(text, public_key_pem=None):
    """The licence payload of a signed file. Raises ValueError when the file
    is damaged, altered or signed by anyone but the platform."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    pem = public_key_pem if public_key_pem is not None else _public_key()
    if not pem:
        raise ValueError("No platform public key is set (TREASURY_LICENCE_PUBLIC_KEY).")
    try:
        doc = json.loads(text)
        payload = doc["licence"]
        signature = base64.b64decode(doc["signature"])
        key = serialization.load_pem_public_key(pem)
        key.verify(signature, _canonical(payload))
    except InvalidSignature as exc:
        raise ValueError("The licence file's signature does not match.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"The licence file cannot be read: {exc}") from exc
    return payload


def info_from_payload(payload):
    def day(v):
        return dt.date.fromisoformat(v) if v else None
    return LicenceInfo(
        source="file", plan_code=payload.get("plan_code", ""),
        plan_name=payload.get("plan_name", ""),
        modules=frozenset(payload.get("modules") or ()),
        readonly_modules=frozenset(payload.get("readonly_modules") or ()),
        term=payload.get("term", "open"), starts_on=day(payload.get("starts_on")),
        ends_on=day(payload.get("ends_on")),
        staff_user_limit=payload.get("staff_user_limit"),
        member_limit=payload.get("member_limit"),
        includes_training=bool(payload.get("includes_training")),
        grace_days=int(payload.get("grace_days", DEFAULTS["grace_days"])),
        readonly_until_day=int(payload.get("readonly_until_day",
                                           DEFAULTS["readonly_until_day"])),
        archive_after_days=int(payload.get("archive_after_days",
                                           DEFAULTS["archive_after_days"])),
        expiring_days=int(payload.get("expiring_days", DEFAULTS["expiring_days"])),
        support_contact=payload.get("support_contact", ""),
        church_code=payload.get("church_code", ""))


def from_file(path):
    """The licence in a signed file. A file that is missing, altered or not
    signed by the platform leaves the church read-only, never locked out."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    with _lock:
        hit = _file_cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
    try:
        if mtime is None:
            raise ValueError(f"The licence file {path} is missing.")
        with open(path, encoding="utf-8") as fh:
            info = info_from_payload(verify(fh.read()))
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        logger.error("Licence file not accepted: %s", exc)
        info = LicenceInfo(source="file", plan_name="Unverified licence",
                           problem=str(exc))
    with _lock:
        _file_cache[path] = (mtime, info)
    return info
