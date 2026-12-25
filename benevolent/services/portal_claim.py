"""Opening portal logins in bulk, and members claiming their own (D2).

Both paths end in ``portal.invite``, the one place a portal login is made, so
neither can produce an account the office's own invite could not.

**Bulk invitation** is a plan and then a run. ``bulk_plan`` lists who would be
invited and who would be skipped and why; ``bulk_invite`` re-checks each person
against the same rules at the moment of inviting, so a member who gained an
account or lost their enrolment between the preview and the click is skipped
rather than invited twice or wrongly.

**Claiming** starts from the phone number the church already holds. The person
types that number and their name; only if exactly one enrolled member without
a login matches both is a code sent, and it goes to the number on the roll.
Every answer to the public form is the same sentence whether or not anything
matched, so the form cannot be used to learn who is a member.
"""
import datetime as dt
import secrets

from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import transaction as db_tx
from django.db.models import Q
from django.utils import timezone

from members.models import Member, name_core_tokens, normalize_phone

from ..models import (MemberAccount, PortalAccessLog, PortalClaimCode,
                      SchemeMembership)
from . import portal as portal_svc

MAX_CODES_PER_PHONE = 3
CODE_WINDOW_MINUTES = 15


# ---------------------------------------------------------------------------
# Who may have a login
# ---------------------------------------------------------------------------

def _eligible_members(scheme=None):
    live = SchemeMembership.objects.filter(status__in=SchemeMembership.LIVE_STATUSES)
    if scheme is not None:
        live = live.filter(scheme=scheme)
    return (Member.objects.filter(active=True, pk__in=live.values("member_id"))
            .exclude(pk__in=MemberAccount.objects.values("member_id")))


def _phone_of(member):
    return normalize_phone(member.phone) or normalize_phone(
        getattr(member, "receipt_phone", "") or "")


def skip_reason(member, scheme=None):
    """Why this member cannot be invited now, or "" if they can."""
    if not member.active:
        return "Not active on the roll"
    if MemberAccount.objects.filter(member=member).exists():
        return "Already has a login"
    live = SchemeMembership.objects.filter(
        member=member, status__in=SchemeMembership.LIVE_STATUSES)
    if scheme is not None:
        live = live.filter(scheme=scheme)
    if not live.exists():
        return "Not enrolled in a scheme"
    if not _phone_of(member):
        return "No mobile number on the roll, so they could not set a password"
    return ""


def bulk_plan(scheme=None):
    """{"invite": [members], "skipped": [(member, reason)]} for everyone
    enrolled and live who has no login yet."""
    invite, skipped = [], []
    for m in _eligible_members(scheme).order_by("name"):
        reason = skip_reason(m, scheme)
        (skipped.append((m, reason)) if reason else invite.append(m))
    return {"invite": invite, "skipped": skipped}


def bulk_invite(member_ids, *, actor, scheme=None):
    """Invite each listed member who still qualifies. Returns
    (invited accounts, [(member, reason)] not invited)."""
    invited, refused = [], []
    for m in Member.objects.filter(pk__in=member_ids).order_by("name"):
        reason = skip_reason(m, scheme)
        if reason:
            refused.append((m, reason))
            continue
        try:
            with db_tx.atomic():
                invited.append(portal_svc.invite(m, actor=actor, phone=_phone_of(m)))
        except ValidationError as exc:
            refused.append((m, "; ".join(exc.messages)))
    return invited, refused


# ---------------------------------------------------------------------------
# A member claiming their own login
# ---------------------------------------------------------------------------

def enabled(cfg=None):
    from accounts.password_reset import _sms_really_configured
    from core.models import SiteConfig
    cfg = cfg or SiteConfig.get()
    return bool(cfg.portal_self_claim_enabled and _sms_really_configured())


def _names_match(typed, on_roll):
    """Every word the person typed (two at least) is in the name on the roll,
    titles aside: "Ruth Momanyi" claims "RUTH KERUBO MOMANYI"."""
    typed_tokens = set(name_core_tokens(typed))
    return len(typed_tokens) >= 2 and typed_tokens <= set(name_core_tokens(on_roll))


def find_claimant(phone_raw, name):
    """The one member these details point to, or None. The number must be one
    the church already holds for that member (their phone or a recorded
    alternate)."""
    phone = normalize_phone(phone_raw)
    if not phone:
        return None
    candidates = [m for m in _eligible_members()
                  .filter(Q(phone=phone) | Q(phones__number=phone)).distinct()
                  if _names_match(name, m.name)]
    return candidates[0] if len(candidates) == 1 else None


def _ip(request):
    if request is None:
        return None
    return (request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
            or request.META.get("REMOTE_ADDR"))


def start_claim(phone_raw, name, request=None):
    """Send a code if the details match exactly one member. Returns the member
    the code went to, or None. Callers show the same message either way."""
    member = find_claimant(phone_raw, name)
    if member is None:
        return None
    # The number typed, which find_claimant has confirmed is on this member's
    # record: the code goes to a number the church holds, never a new one.
    phone = normalize_phone(phone_raw)
    since = timezone.now() - dt.timedelta(minutes=CODE_WINDOW_MINUTES)
    if PortalClaimCode.objects.filter(phone=phone, created_at__gte=since).count() \
            >= MAX_CODES_PER_PHONE:
        return None
    PortalClaimCode.objects.filter(member=member, used_at__isnull=True).update(
        used_at=timezone.now())
    raw = f"{secrets.randbelow(900000) + 100000}"
    PortalClaimCode.objects.create(
        member=member, phone=phone, code_hash=make_password(raw),
        expires_at=timezone.now() + dt.timedelta(minutes=PortalClaimCode.TTL_MINUTES),
        ip_address=_ip(request))
    from core.models import SiteConfig
    from core.services.sms import send_sms
    church = SiteConfig.get().church_name or "the church"
    send_sms(phone, f"Your code to open your {church} member portal is {raw}. "
                    f"It expires in {PortalClaimCode.TTL_MINUTES} minutes. If you "
                    "did not ask for this, ignore this message.", system=True, sensitive=True)
    return member


def live_code(member):
    return (PortalClaimCode.objects.filter(
                member=member, used_at__isnull=True, expires_at__gt=timezone.now(),
                attempts__lt=PortalClaimCode.MAX_VERIFY_ATTEMPTS)
            .order_by("-created_at").first())


def check_code(member, raw):
    """The live code row if ``raw`` matches it, else None. Every wrong answer
    is charged to the code, which stops answering after five."""
    code = live_code(member)
    if code is None:
        return None
    if check_password((raw or "").strip(), code.code_hash):
        return code
    PortalClaimCode.objects.filter(pk=code.pk).update(attempts=code.attempts + 1)
    return None


@db_tx.atomic
def finish_claim(member, code, password, request=None):
    """Open the login: invite, set the member's own password, and make it live.
    Raises ValidationError if the member no longer qualifies or the password
    is not acceptable."""
    from django.contrib.auth.password_validation import validate_password
    reason = skip_reason(member)
    if reason:
        raise ValidationError(reason)
    validate_password(password)
    account = portal_svc.invite(member, phone=_phone_of(member), notify=False)
    user = account.user
    validate_password(password, user=user)
    user.set_password(password)
    user.save()
    try:
        from accounts.models import UserProfile
        profile = UserProfile.for_user(user)
        profile.must_change_password = False
        profile.save(update_fields=["must_change_password"])
    except Exception:  # noqa: BLE001
        pass
    PortalClaimCode.objects.filter(pk=code.pk).update(used_at=timezone.now())
    portal_svc.activate(account)
    portal_svc.log_access(account, PortalAccessLog.Action.CLAIMED, request=request,
                          detail="Opened their own portal login with an SMS code")
    return account
