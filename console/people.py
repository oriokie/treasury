"""The churches' users, seen from the console: find one, see why they can't
sign in, and reset their sign-in.

What keeps a reset from being a way into a church:

- Staff never see or choose a password. The link to choose one goes to the
  address already on the user's own account, and staff can't change that
  address from here.
- Email addresses and phone numbers are shown masked.
- Each reset needs a reason, is in both audit logs, is listed under the
  church's Administration, Support access, and is emailed to the church's treasurers.
- A user the church itself suspended or deactivated stays that way: only the
  church can bring them back.

So a reset doesn't need the treasurer's permission that changing a church's
records needs. It couldn't: the person locked out is often the treasurer.
"""
import datetime as dt
import logging

from django.conf import settings
from django.utils import timezone

from console.support import USER_PREFIX

logger = logging.getLogger(__name__)

#: how the church's own log marks what support did (see church_views)
LOG_PREFIX = "Treasury support"

STEPS = [("link", "Email them a link to choose a new password"),
         ("two_factor", "Turn off two-factor sign-in"),
         ("unlock", "Clear the wait after wrong passwords"),
         ("sign_out", "Sign them out everywhere")]


class PeopleError(Exception):
    pass


def mask_email(email):
    """jo***@gmail.com: enough to recognise, not enough to use."""
    name, at, domain = (email or "").partition("@")
    if not at:
        return ""
    return f"{name[:2] if len(name) > 2 else name[:1]}***@{domain}"


def _users():
    from django.contrib.auth.models import User
    return (User.objects.exclude(username__startswith=USER_PREFIX)
            .select_related("profile", "two_factor").prefetch_related("groups"))


def _locked_out():
    """{username, lower case: when they can try again} for sign-ins the church
    is refusing after too many wrong passwords."""
    from axes.models import AccessAttempt
    wait = dt.timedelta(hours=settings.AXES_COOLOFF_TIME)
    out = {}
    for a in AccessAttempt.objects.filter(
            failures_since_start__gte=settings.AXES_FAILURE_LIMIT,
            attempt_time__gt=timezone.now() - wait):
        key = (a.username or "").lower()
        out[key] = max(out.get(key, a.attempt_time + wait), a.attempt_time + wait)
    return out


def _row(u, locked):
    """Plain values: nothing here reads the church's database later on."""
    from members.models import mask_phone
    profile = getattr(u, "profile", None)
    tf = getattr(u, "two_factor", None)
    until = locked.get(u.username.lower())
    suspended = bool(profile and profile.locked)
    state = ("off" if not u.is_active else "suspended" if suspended
             else "locked" if until else "new" if u.last_login is None else "ok")
    return {"pk": u.pk, "username": u.username, "name": u.get_full_name() or u.username,
            "roles": ["Administrator"] if u.is_superuser
            else sorted(g.name for g in u.groups.all()),
            "email": mask_email(u.email), "has_email": bool(u.email),
            "phone": mask_phone(profile.phone if profile else ""),
            "last_login": u.last_login, "joined": u.date_joined,
            "two_factor": tf.get_method_display() if tf and tf.confirmed else "",
            "state": state, "locked_until": until,
            "can_reset": u.is_active and not suspended}


#: words for each state, and its pill
STATES = {"ok": ("Active", "green"), "new": ("Never signed in", "amber"),
          "locked": ("Locked out", "red"), "suspended": ("Suspended by the church", "grey"),
          "off": ("Deactivated by the church", "grey")}


def _label(row):
    row["state_label"], row["tone"] = STATES[row["state"]]
    return row


def _use(church):
    from tenants import context
    if church.is_training and not church.is_active:
        raise PeopleError("This training copy is closed.")
    if context.database_missing(church):
        raise PeopleError("The church database is missing. Check its location or restore it.")
    return context.use(church)


def office_users(church, limit=200):
    """The church's office users (not member portal logins), for its page."""
    from django.db.models import Q
    from core.roles import OFFICE_ROLES
    with _use(church):
        locked = _locked_out()
        qs = (_users().filter(Q(is_superuser=True) | Q(groups__name__in=OFFICE_ROLES))
              .distinct().order_by("-is_active", "username"))
        return [_label(_row(u, locked)) for u in qs[:limit]]


def _phone_digits():
    """The phone on file without its spacing: numbers are kept as typed."""
    from django.db.models import F, Value
    from django.db.models.functions import Replace
    expr = F("profile__phone")
    for mark in " -().\u00a0":
        expr = Replace(expr, Value(mark), Value(""))
    return expr


def _search(text, locked_only, limit):
    from django.db.models import Q
    locked = _locked_out()
    qs = _users().order_by("-is_active", "username")
    if locked_only:
        if not locked:
            return []
        q = Q()
        for name in locked:
            q |= Q(username__iexact=name)
        qs = qs.filter(q)
    if text:
        q = Q(username__icontains=text) | Q(email__iexact=text)
        words = Q()
        for w in text.split():
            words &= Q(first_name__icontains=w) | Q(last_name__icontains=w)
        q |= words
        digits = "".join(c for c in text if c.isdigit())
        if len(digits) >= 9:
            qs = qs.annotate(phone_digits=_phone_digits())
            q |= Q(phone_digits__endswith=digits[-9:])
        qs = qs.filter(q)
    return [_label(_row(u, locked)) for u in qs[:limit]]


def search(churches, text="", locked_only=False, limit=30):
    """Matches in each church's own database, one church at a time. An email
    or phone number matches only when it is complete, so a search can't be
    used to work one out. Returns (rows, names of churches not reached)."""
    rows, missed = [], []
    for church in churches:
        try:
            with _use(church):
                found = _search(text, locked_only, limit)
        except Exception:  # noqa: BLE001 - one church's database being down
            logger.exception("User search in %s failed", church.code)
            missed.append(church.name)
            continue
        rows += [dict(r, church=church) for r in found]
    return rows, missed


def detail(church, pk):
    """One user, with what the church's own log says about them, or None."""
    from accounts.models import UserAdminLogEntry
    from axes.models import AccessAttempt
    with _use(church):
        u = _users().filter(pk=pk).first()
        if u is None:
            return None
        row = _label(_row(u, _locked_out()))
        row["failed"] = sum(a.failures_since_start for a in
                            AccessAttempt.objects.filter(username__iexact=u.username))
        row["suspended_why"] = u.profile.locked_reason if row["state"] == "suspended" else ""
        row["log"] = [{"at": e.created_at, "what": e.get_action_display(), "detail": e.detail,
                       "by": e.actor.username if e.actor else ""}
                      for e in UserAdminLogEntry.objects.filter(target_user=u)
                      .select_related("actor")[:15]]
        return row


def find_login(username, email, pk=None):
    """The one login in the current church that someone who can't sign in
    means: ``pk`` when their password was just accepted, else the username,
    or an email address, exactly as typed. None when there isn't one."""
    if pk:
        return _users().filter(pk=pk).first()
    for field, value in (("username__iexact", username), ("email__iexact", username),
                         ("email__iexact", email)):
        found = list(_users().filter(**{field: value})[:2]) if value else []
        if len(found) == 1:
            return found[0]
    return None


def contact(church, pk):
    """(name, email) of one user, for a case staff log on their behalf."""
    with _use(church):
        u = _users().filter(pk=pk).first()
        return (u.get_full_name() or u.username, u.email) if u else None


# ---------------------------------------------------------------- resets

def reset(church, pk, staff, steps, reason, request=None):
    """Do the chosen ``steps`` for one user. Returns a sentence saying what
    was done. The link is sent first, so when it can't be, nothing changes."""
    from accounts.models import TwoFactor, log_user_admin_action
    from accounts.sessions import end_all
    from console.auth import audit
    steps = [k for k, _ in STEPS if k in steps]
    reason = (reason or "").strip()
    if not steps:
        raise PeopleError("Choose what to reset.")
    if not reason:
        raise PeopleError("Give a reason: the church sees it.")
    if church.status != church.ACTIVE:
        raise PeopleError("The church is closed, so nobody can sign in to it.")
    if church.is_training and "link" in steps:
        raise PeopleError("A training copy never sends email. Reset the password in the "
                          "real church, then reset the copy.")
    host = church.domains.using("control").order_by("-is_primary", "host").first()
    done = []
    with _use(church):
        u = _users().filter(pk=pk).first()
        if u is None:
            raise PeopleError("No such user.")
        if not _row(u, {})["can_reset"]:
            raise PeopleError("The church has suspended or deactivated this user. Only the "
                              "church can bring them back, under Users & roles.")

        def log(action, what):
            log_user_admin_action(None, u, action, request=request,
                                  detail=f"{LOG_PREFIX} ({staff}) {what}: {reason}")

        if "link" in steps:
            _send_link(church, host, u, staff)
            done.append("emailed them a link to choose a new password")
            log("PASSWORD_RESET", "emailed a link to choose a new password")
        if "two_factor" in steps:
            if TwoFactor.objects.filter(user=u).delete()[0]:
                done.append("turned off two-factor sign-in")
                log("TWO_FA_DISABLED", "turned off two-factor sign-in")
        if "unlock" in steps:
            from axes.utils import reset as clear_attempts
            if clear_attempts(username=u.username):
                done.append("cleared the wait after wrong passwords")
                log("LOGIN_LOCKOUT_CLEARED", "cleared the wait after wrong passwords")
        if "sign_out" in steps:
            n = end_all(u)
            done.append(f"signed them out of {n} browser{'' if n == 1 else 's'}")
            log("SESSIONS_TERMINATED", "signed them out everywhere")
        if not done:
            return u.username, ""
        _tell_church(church, u, staff, done, reason)
        username = u.username
    text = f"{', '.join(done[:-1])} and {done[-1]}" if len(done) > 1 else done[0]
    audit(request or staff, "user.reset", church, f"{username}: {text}. {reason}")
    return username, text


def _send_link(church, host, user, staff):
    from console.seed import setup_link
    from tenants.letter import Button, Facts, Letter
    if not user.email:
        raise PeopleError("There is no email address on this account, so nothing was changed. "
                          "Another treasurer can add one, or set a password, under Users & roles.")
    if host is None:
        raise PeopleError("The church has no address to link to.")
    if settings.EMAIL_BACKEND.rsplit(".", 2)[-2] in ("console", "dummy"):
        raise PeopleError("Email isn't set up on this server, so nothing was changed.")
    letter = Letter("Choose a new password", f"Dear {user.get_full_name() or user.username}", [
        f"Treasury support ({staff}) sent you this link to choose a new password for "
        f"{church.name}.",
        Facts([("Your username", user.username)]),
        Button("Choose a new password", setup_link(user, host.host),
               "the link works once, for 3 days"),
        "If you didn't ask for this, ignore it: your password stays as it is. Please "
        "tell your church treasurer."])
    try:
        letter.send(f"Choose a new password for {church.name}", [user.email])
    except Exception as exc:  # noqa: BLE001 - nothing has changed yet
        logger.exception("Password link for %s failed", church.code)
        raise PeopleError("The email could not be sent, so nothing was changed. Check the "
                          "email settings.") from exc


def _tell_church(church, user, staff, done, reason):
    """The church's treasurers, and the user, learn what support did."""
    from django.db.models import Q
    from core.roles import TREASURER
    from tenants.letter import Facts, Letter
    # A superuser counts as a treasurer, as in core.roles.is_treasurer().
    to = set(_users().filter(Q(is_superuser=True) | Q(groups__name=TREASURER), is_active=True)
             .exclude(email="").values_list("email", flat=True))
    if user.email:
        to.add(user.email)
    letter = Letter("Support helped someone sign in", f"Dear {church.name}", [
        f"Treasury support ({staff}) reset a sign-in at {church.name}.",
        Facts([("User", f"{user.get_full_name() or user.username} ({user.username})"),
               ("What was done", "; ".join(done)), ("Reason", reason)]),
        "Support never sees or sets passwords. Every reset is listed under Administration, "
        "Support access. If nobody at your church asked for this, please tell us."])
    for address in sorted(to):
        try:
            letter.send(f"Sign-in reset at {church.name}", [address])
        except Exception:  # noqa: BLE001 - the reset is done and logged
            logger.exception("Reset notice for %s failed", church.code)
