"""Support login: platform staff entering a church.

1. In the console, staff press "Open as support" on a church's page and give
   a reason. A SupportSession is created with a one-time entry token that
   works for 5 minutes, and the browser goes to the church's own address.
2. The church's /support/enter/ page checks the token, signs the browser in
   as that staff member's support user in the church (one per staff member,
   with no password) and records the visit in both audit logs.
3. On every request, SupportMiddleware checks the session is still live:
   ended, expired, or (for edits) the treasurer's grant withdrawn, and the
   browser is signed out. View-only sessions can't change anything
   (LicenceMiddleware refuses every change, and full data downloads).
4. Everyone in the church sees a banner while support is inside.

Edit rights need a live SupportGrant in the church's database, which only a
treasurer can give, for a set number of hours.
"""
import datetime as dt
import threading
import time

from django.utils import timezone

from tenants.context import database_missing

SESSION_KEY = "treasury_support_session"
USER_PREFIX = "treasury-support-"
ENTRY_MINUTES = 5
_banner_cache = {}
_banner_lock = threading.Lock()
BANNER_TTL = 30


class SupportError(Exception):
    pass


def support_username(staff):
    return f"{USER_PREFIX}{staff.username}"[:150]


def is_support_user(user):
    return bool(user and user.is_authenticated and user.username.startswith(USER_PREFIX))


# ---------------------------------------------------------------- console side

def church_grant(church):
    """The church's live grant for edits, or None (read in its database)."""
    from accounts.models import SupportGrant
    from tenants import context
    if database_missing(church):
        raise SupportError("The church database is missing. Check its location or restore it.")
    with context.use(church):
        grant = SupportGrant.live()
        if grant is None:
            return None
        return {"expires_at": grant.expires_at, "by": grant.granted_by.get_full_name()
                or grant.granted_by.username, "hours": grant.hours}


def start(staff, church, mode, reason):
    """A new support session and its entry address."""
    from console.auth import audit
    from console.models import PlatformSettings, SupportSession
    if mode not in (SupportSession.VIEW, SupportSession.EDIT):
        raise SupportError("Choose view only or with edit rights.")
    if not reason or not reason.strip():
        raise SupportError("Give a reason: it is shown to the church.")
    if church.status != church.ACTIVE:
        raise SupportError("The church is not active.")
    host = church.domains.using("control").order_by("-is_primary", "host").first()
    if host is None:
        raise SupportError("The church has no address.")
    if database_missing(church):
        raise SupportError("The church database is missing. Check its location or restore it.")
    hours = PlatformSettings.get().support_hours or 2
    expires = timezone.now() + dt.timedelta(hours=hours)
    if mode != SupportSession.VIEW:
        grant = church_grant(church)
        if grant is None:
            raise SupportError("The church's treasurer hasn't allowed support to make "
                               "changes. They can under Administration, Support access.")
        expires = min(expires, grant["expires_at"])
    token, digest = SupportSession.new_token()
    session = SupportSession.objects.using("control").create(
        staff=staff, church=church, mode=mode, reason=reason.strip(),
        token_hash=digest, expires_at=expires)
    audit(staff, f"support.start_{mode}", church, reason.strip())
    return session, f"https://{host.host}/support/enter/?t={token}"


def end(session, by):
    from console.auth import audit
    if session.ended_at is None:
        session.ended_at = timezone.now()
        session.ended_by = by
        session.save(using="control", update_fields=["ended_at", "ended_by"])
        audit(by if isinstance(by, str) else by, "support.end", session.church,
              f"Session {session.pk} ended.")
        forget_banner(session.church_id)


def forget_banner(church_id):
    with _banner_lock:
        _banner_cache.pop(church_id, None)


# ---------------------------------------------------------------- church side

def live_sessions_for(church):
    """Support sessions inside ``church`` now, cached for 30 seconds."""
    from console.models import SupportSession
    now = time.monotonic()
    with _banner_lock:
        hit = _banner_cache.get(church.pk)
        if hit and hit[0] > now:
            return hit[1]
    rows = list(SupportSession.objects.using("control").select_related("staff")
                .filter(church_id=church.pk, ended_at__isnull=True,
                        entered_at__isnull=False, expires_at__gt=timezone.now()))
    with _banner_lock:
        _banner_cache[church.pk] = (now + BANNER_TTL, rows)
    return rows


def enter(request, token):
    """Check the entry token and sign the browser in as support. Returns the
    SupportSession, or raises SupportError."""
    from django.contrib.auth import login
    from django.contrib.auth.models import User
    from accounts.models import SupportGrant, SupportVisit, log_user_admin_action
    from accounts.twofactor import VERIFIED
    from console.auth import audit
    from console.models import SupportSession, token_hash
    from tenants import context

    church = context.current()
    if church is None or not token:
        raise SupportError("This link is not valid here.")
    now = timezone.now()
    session = (SupportSession.objects.using("control").select_related("staff")
               .filter(token_hash=token_hash(token), church_id=church.pk).first())
    if session is None or not session.is_live(now) or session.entered_at is not None \
            or session.created_at < now - dt.timedelta(minutes=ENTRY_MINUTES):
        raise SupportError("This support link has expired or was used already. "
                           "Start a new session from the console.")
    if not session.staff.is_active:
        raise SupportError("This staff account is switched off.")
    # anything but view only needs the treasurer's grant (fail closed)
    if session.mode != SupportSession.VIEW and SupportGrant.live(now) is None:
        raise SupportError("The church's treasurer has withdrawn support access.")
    claimed = SupportSession.objects.using("control").filter(
        pk=session.pk, entered_at__isnull=True).update(entered_at=now)
    if not claimed:
        raise SupportError("This support link was used already.")
    staff = session.staff
    user, _ = User.objects.get_or_create(username=support_username(staff))
    user.first_name = "Treasury support"
    user.last_name = f"({staff.full_name or staff.username})"[:150]
    user.email = ""
    user.is_active = True
    user.is_superuser = True
    user.is_staff = False
    user.set_unusable_password()
    user.save()
    user.groups.clear()
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session[SESSION_KEY] = session.pk
    request.session[VERIFIED] = True
    mode = session.get_mode_display().lower()
    SupportVisit.objects.create(staff_name=staff.full_name or staff.username,
                                mode=session.mode, reason=session.reason,
                                session_ref=str(session.pk))
    log_user_admin_action(None, user, "SUPPORT_ENTERED",
                          detail=f"{staff.full_name or staff.username}, {mode}: "
                                 f"{session.reason}"[:300], request=request)
    audit(staff, "support.entered", church, f"Session {session.pk}, {mode}.")
    forget_banner(church.pk)
    return session


def leave(request, session, why="signed out"):
    """End the session in both logs and sign the browser out."""
    from django.contrib.auth import logout
    from accounts.models import SupportVisit, log_user_admin_action
    user = getattr(request, "user", None)
    if session is not None:
        end(session, by=session.staff.username if why == "signed out" else "system")
        SupportVisit.objects.filter(session_ref=str(session.pk), ended_at__isnull=True) \
            .update(ended_at=timezone.now())
    if user is not None and is_support_user(user):
        log_user_admin_action(None, user, "SUPPORT_LEFT", detail=why[:300], request=request)
        _switch_off_if_unused(user, session)
    logout(request)


def _switch_off_if_unused(user, session):
    """The support user can't sign in without a live session anyway; switch
    it off too once its last session has ended."""
    from console.models import SupportSession
    from tenants import context
    church = context.current()
    if church is None:
        return
    others = SupportSession.objects.using("control").filter(
        church_id=church.pk, staff__username=user.username[len(USER_PREFIX):],
        ended_at__isnull=True, entered_at__isnull=False, expires_at__gt=timezone.now())
    if session is not None:
        others = others.exclude(pk=session.pk)
    if not others.exists():
        user.is_active = False
        user.save(update_fields=["is_active"])


class SupportMiddleware:
    """Keeps a support browser inside its session's limits; does nothing at
    all for the church's own users."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.support_session = None
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            sid = request.session.get(SESSION_KEY)
            if sid or is_support_user(user):
                refusal = self._check(request, user, sid)
                if refusal is not None:
                    return refusal
        return self.get_response(request)

    def _check(self, request, user, sid):
        from django.shortcuts import redirect
        from tenants import context
        session, why = None, None
        church = context.current()
        if not context.multi_church() or church is None:
            why = "support sessions only work in multi-church mode"
        elif not sid or not is_support_user(user):
            why = "not a support session"
        else:
            from console.models import SupportSession
            session = (SupportSession.objects.using("control").select_related("staff")
                       .filter(pk=sid).first())
            if session is None or session.church_id != church.pk:
                why, session = "session not found", None
            elif session.ended_at is not None:
                why = "the session was ended"
            elif session.expires_at <= timezone.now():
                why = "the session expired"
            elif not session.staff.is_active:
                why = "the staff account was switched off"
            elif session.mode != SupportSession.VIEW:
                from accounts.models import SupportGrant
                if SupportGrant.live() is None:
                    why = "the treasurer withdrew support access"
        if why is None:
            request.support_session = session
            return None
        leave(request, session, why=why)
        return redirect("/accounts/login/?support_ended=1")


def banner(request):
    """Context processor: the support banner, for the church's users and for
    support itself."""
    from tenants import context
    church = context.current()
    if church is None or not context.multi_church():
        return {}
    mine = getattr(request, "support_session", None)
    if mine is not None:
        return {"SUPPORT_SELF": mine}
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return {}
    try:
        rows = live_sessions_for(church)
    except Exception:  # noqa: BLE001 - a banner must never break a page
        return {}
    return {"SUPPORT_INSIDE": rows} if rows else {}
