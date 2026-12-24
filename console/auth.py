"""Signing platform staff in and out of the console.

The console runs on the platform's own address, which skips the church
middleware (sessions, accounts, CSRF middleware), so it keeps its own login:
a signed, HttpOnly cookie naming the staff member and their session epoch.
Raising the epoch signs them out everywhere. Forms are protected with
Django's csrf_protect on each view.
"""
import datetime as dt
import functools

from django.conf import settings
from django.core import signing
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_protect

COOKIE = "treasury_console"
SALT = "console.session"
#: signed out after this long without a request
IDLE_SECONDS = 8 * 3600
MAX_FAILURES = 5
LOCK_MINUTES = 15
FLASH_COOKIE = "treasury_console_flash"


def client_ip(request):
    return (request.META.get("REMOTE_ADDR") or None)


def audit(request_or_staff, action, church=None, detail=""):
    from console.models import AuditEntry, StaffUser
    staff, ip, who = None, None, "system"
    if isinstance(request_or_staff, StaffUser):
        staff = request_or_staff
    elif isinstance(request_or_staff, str):
        who = request_or_staff or "system"
    elif request_or_staff is not None:
        staff = getattr(request_or_staff, "staff", None)
        ip = client_ip(request_or_staff)
    if staff is not None:
        who = staff.username
    return AuditEntry.objects.using("control").create(
        staff=staff, who=who, action=action, church=church,
        church_code=church.code if church else "", detail=detail, ip=ip)


def _secure():
    return not settings.DEBUG


def login(response, staff):
    value = signing.dumps({"u": staff.pk, "e": staff.session_epoch}, salt=SALT)
    response.set_cookie(COOKIE, value, max_age=IDLE_SECONDS, httponly=True,
                        secure=_secure(), samesite="Lax")
    return response


def logout(response):
    response.delete_cookie(COOKIE, samesite="Lax")
    return response


def staff_for(request):
    """The signed-in staff member, or None."""
    from console.models import StaffUser
    raw = request.COOKIES.get(COOKIE)
    if not raw:
        return None
    try:
        data = signing.loads(raw, salt=SALT, max_age=IDLE_SECONDS)
    except signing.BadSignature:
        return None
    staff = StaffUser.objects.using("control").filter(pk=data.get("u"), is_active=True).first()
    if staff is None or staff.session_epoch != data.get("e"):
        return None
    return staff


def check_login(username, password, code=""):
    """(staff, None) when the details are right, else (None, message). Five
    wrong tries lock the account for 15 minutes."""
    from console.models import StaffUser
    staff = StaffUser.objects.using("control").filter(username=username.strip()).first()
    now = timezone.now()
    wrong = "The username or password is not right."
    if staff is None or not staff.is_active:
        return None, wrong
    if staff.locked_until and staff.locked_until > now:
        return None, "Too many wrong tries. Try again in a few minutes."
    ok = staff.check_password(password)
    if ok and staff.totp_secret:
        import pyotp
        ok = pyotp.TOTP(staff.totp_secret).verify((code or "").replace(" ", ""),
                                                   valid_window=1)
        if not ok:
            wrong = "The code from the authenticator app is not right."
    if not ok:
        staff.failed_logins += 1
        if staff.failed_logins >= MAX_FAILURES:
            staff.locked_until = now + dt.timedelta(minutes=LOCK_MINUTES)
            staff.failed_logins = 0
        staff.save(using="control", update_fields=["failed_logins", "locked_until"])
        return None, wrong
    staff.failed_logins = 0
    staff.locked_until = None
    staff.last_login_at = now
    staff.save(using="control", update_fields=["failed_logins", "locked_until",
                                                "last_login_at"])
    return staff, None


def staff_required(view=None, owner=False):
    """For console views: signed-in staff only (owners only with owner=True),
    with CSRF protection. Refreshes the cookie so it lasts 8 hours from the
    last request."""
    def wrap(fn):
        @csrf_protect
        @functools.wraps(fn)
        def inner(request, *args, **kwargs):
            staff = staff_for(request)
            if staff is None:
                return redirect(f"/console/login/?next={request.path}")
            if owner and not staff.is_owner:
                return HttpResponseForbidden("Only an owner can do this.")
            request.staff = staff
            response = fn(request, *args, **kwargs)
            if not getattr(response, "_console_signed_out", False):
                login(response, staff)
            return response
        return inner
    return wrap(view) if view else wrap


def safe_next(request, fallback="/console/"):
    target = request.GET.get("next") or request.POST.get("next") or ""
    if target.startswith("/console/") and url_has_allowed_host_and_scheme(
            target, allowed_hosts={request.get_host()}):
        return target
    return fallback


def flash(response, text, kind="ok"):
    response.set_cookie(FLASH_COOKIE, signing.dumps({"t": text, "k": kind}, salt="flash"),
                        max_age=60, httponly=True, secure=_secure(), samesite="Lax")
    return response


def take_flash(request, response):
    raw = request.COOKIES.get(FLASH_COOKIE)
    if not raw:
        return None
    response.delete_cookie(FLASH_COOKIE, samesite="Lax")
    try:
        return signing.loads(raw, salt="flash", max_age=120)
    except signing.BadSignature:
        return None
