"""Support cases: a church raises one from Help and support in its own site,
staff answer it in the console, and both see the same conversation (except
staff's internal notes).

Everything is in the control database. A church only ever reaches its own
cases: every church-side read starts from ``for_church_user``."""
import datetime as dt
import logging
import statistics

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from console.models import CaseFile, CaseMessage, PlatformSettings, StaffUser, SupportCase
from tenants.letter import Button, Letter, Quote

logger = logging.getLogger(__name__)

MAX_FILES = 3
MAX_FILE_BYTES = 2 * 1024 * 1024
#: what can be attached, and what it is served as. Never HTML or SVG, which
#: could run script on the address that serves them.
FILE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
              "gif": "image/gif", "webp": "image/webp", "pdf": "application/pdf",
              "csv": "text/csv", "txt": "text/plain",
              "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
#: a church can't flood the console: new cases in 24 hours
MAX_CASES_A_DAY = 30
#: and from its sign-in page, which anyone can reach. Counted apart, so filling
#: this one up never stops a signed-in user from asking.
MAX_SIGNIN_CASES_A_DAY = 10


class CaseError(Exception):
    """Refused, with a message for whoever is asking."""


def _qs():
    return SupportCase.objects.using("control")


def extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


# ---------------------------------------------------------------- writing

def check_files(files):
    files = [f for f in files if f]
    if len(files) > MAX_FILES:
        raise CaseError(f"Attach up to {MAX_FILES} files at a time.")
    for f in files:
        if extension(f.name) not in FILE_TYPES:
            raise CaseError(f"{f.name}: attach a picture, PDF, Word, Excel, CSV or text file.")
        if f.size > MAX_FILE_BYTES:
            raise CaseError(f"{f.name} is too large: 2 MB at most.")
    return files


def _add(case, kind, author, body, files=()):
    message = CaseMessage.objects.using("control").create(
        case=case, kind=kind, author=author[:150], body=body)
    for f in files:
        name = f.name.replace("\\", "/").rsplit("/", 1)[-1]
        # a long name is cut in the middle, keeping its extension
        CaseFile.objects.using("control").create(
            message=message, name=name if len(name) <= 150 else name[:140] + "." + extension(name),
            size=f.size, data=f.read())
    return message


def _text(body):
    body = (body or "").strip()
    if not body:
        raise CaseError("Write a message.")
    return body[:20000]


def open_case(church, *, subject, body, category, priority, raised_by, church_user_id=None,
              email="", page="", files=(), staff=None, from_signin=False, staff_note=""):
    """A new case. ``staff`` is set when staff log it for the church, and
    ``from_signin`` when it comes from someone who couldn't sign in.
    ``staff_note`` is added as an internal note."""
    subject = (subject or "").strip()[:150]
    if not subject:
        raise CaseError("Give the case a short title.")
    body = _text(body)
    files = check_files(files)
    if category not in dict(SupportCase.CATEGORIES):
        category = "question"
    if priority not in dict(SupportCase.PRIORITIES):
        priority = SupportCase.NORMAL
    now = timezone.now()
    today = _qs().filter(church=church, logged_by="", from_signin=from_signin,
                         created_at__gt=now - dt.timedelta(days=1))
    if from_signin and today.count() >= MAX_SIGNIN_CASES_A_DAY:
        raise CaseError("Many people have asked from this page today, so it is closed until "
                        "tomorrow. Please ask your church treasurer.")
    if staff is None and not from_signin and today.count() >= MAX_CASES_A_DAY:
        raise CaseError("Your church has raised many cases today. Add to one of them, "
                        "or call support.")
    with transaction.atomic(using="control"):
        case = SupportCase(church=church, subject=subject, category=category,
                           priority=priority, raised_by=(raised_by or church.name)[:150],
                           church_user_id=church_user_id, raised_by_email=email or "",
                           page=(page or "")[:300], waiting_since=now, updated_at=now,
                           logged_by=staff.username if staff else "", assigned_to=staff,
                           from_signin=from_signin)
        case.save(using="control")
        # what a caller said is the church's message, whoever typed it in
        _add(case, CaseMessage.CHURCH, case.raised_by, body, files)
        if staff:
            _add(case, CaseMessage.EVENT, str(staff), "Logged this case for the church.")
        if staff_note:
            _add(case, CaseMessage.NOTE, "Treasury", staff_note)
    if staff is None:
        _tell_staff(case, "New case", body)
    return case


def church_reply(case, *, author, body, files=()):
    """The church adds to its case. A solved one opens again."""
    body, files = _text(body), check_files(files)
    now = timezone.now()
    with transaction.atomic(using="control"):
        _add(case, CaseMessage.CHURCH, author, body, files)
        case.status = SupportCase.OPEN
        case.solved_at = None
        case.waiting_since = case.waiting_since or now
        case.updated_at = now
        case.save(using="control", update_fields=["status", "solved_at", "waiting_since",
                                                  "updated_at"])
    _tell_staff(case, "Reply on", body)


def staff_reply(case, staff, body, files=(), solved=False):
    """Returns True when the church was emailed about it."""
    body, files = _text(body), check_files(files)
    now = timezone.now()
    with transaction.atomic(using="control"):
        _add(case, CaseMessage.STAFF, str(staff), body, files)
        case.status = SupportCase.SOLVED if solved else SupportCase.WAITING
        case.solved_at = now if solved else None
        case.waiting_since = None
        case.first_reply_at = case.first_reply_at or now
        case.church_unread = True
        case.updated_at = now
        if case.assigned_to_id is None:
            case.assigned_to = staff
        case.save(using="control")
    return _tell_church(case, staff, body)


def note(case, staff, body, files=()):
    """Only staff see it; the church isn't told and is still waiting."""
    body, files = _text(body), check_files(files)
    _add(case, CaseMessage.NOTE, str(staff), body, files)


def event(case, who, text):
    """Something done for the case, shown to both sides."""
    _add(case, CaseMessage.EVENT, str(who), text)


def solve(case, who):
    if case.status != SupportCase.SOLVED:
        case.status = SupportCase.SOLVED
        case.solved_at = case.updated_at = timezone.now()
        case.waiting_since = None
        case.save(using="control", update_fields=["status", "solved_at", "updated_at",
                                                  "waiting_since"])
        event(case, who, "Marked this as solved.")


def reopen(case, who):
    if case.status == SupportCase.SOLVED:
        case.status = SupportCase.OPEN
        case.solved_at = None
        case.waiting_since = case.updated_at = timezone.now()
        case.save(using="control", update_fields=["status", "solved_at", "updated_at",
                                                  "waiting_since"])
        event(case, who, "Opened this again.")


# ---------------------------------------------------------------- email

def _send(subject, body, to):
    from django.core.mail import send_mail
    to = [a for a in to if a]
    if not to:
        return False
    try:
        return bool(send_mail(" ".join(subject.split()), body,
                              getattr(settings, "DEFAULT_FROM_EMAIL", None), to))
    except Exception:  # noqa: BLE001 - the case is saved either way
        logger.exception("Case email failed")
        return False


def _tell_staff(case, what, body):
    """The person it is assigned to, else the alert address, else the owners."""
    ps = PlatformSettings.get()
    to = []
    if case.assigned_to_id and case.assigned_to.is_active:
        to = [case.assigned_to.email]
    if not any(to):
        to = [ps.alert_email]
    if not any(to):
        to = list(StaffUser.objects.using("control").filter(is_owner=True, is_active=True)
                  .values_list("email", flat=True))
    link = f"{ps.console_url.rstrip('/')}/console/cases/{case.pk}/" if ps.console_url else ""
    urgent = "URGENT: " if case.priority == SupportCase.URGENT else ""
    _send(f"{urgent}{what} {case.number}, {case.church.name}: {case.subject}",
          f"{case.raised_by}, {case.church.name}\n\n{body}\n\n"
          + (f"Answer it: {link}\n" if link else ""), to)


def _tell_church(case, staff, body):
    host = case.church.domains.using("control").order_by("-is_primary", "host").first()
    link = f"https://{host.host}/support/cases/{case.pk}/" if host else ""
    solved = case.status == SupportCase.SOLVED
    blocks = [f"{staff} from Treasury support replied:", Quote(body)]
    if case.from_signin:
        # they can't open the case, and the address is only what was typed:
        # don't say whether the login they named exists
        if host:
            blocks += [f"If you still can't sign in, write again and give the number "
                       f"{case.number}.",
                       Button("Write again", f"https://{host.host}/support/cant-sign-in/",
                              "please don't reply to this email")]
    elif link and case.church_user_id:
        blocks.append(Button("See the case or reply", link, "please don't reply to this email"))
    letter = Letter(case.subject, f"Dear {case.raised_by}", blocks,
                    footer=f"Case {case.number}, {case.church.name}")
    try:
        return bool(letter.send(
            f"{'Solved' if solved else 'Reply'}: {case.subject} ({case.number})",
            [case.raised_by_email]))
    except Exception:  # noqa: BLE001 - the reply is saved either way
        logger.exception("Case email failed")
        return False


# ---------------------------------------------------------------- reading: staff

def _late_q(now=None):
    now = now or timezone.now()
    ps = PlatformSettings.get()
    return Q(status=SupportCase.OPEN) & (
        Q(priority=SupportCase.URGENT,
          waiting_since__lt=now - dt.timedelta(hours=ps.case_hours_urgent))
        | Q(priority=SupportCase.NORMAL,
            waiting_since__lt=now - dt.timedelta(hours=ps.case_hours_normal)))


def late_ids(cases):
    """Which of these cases have waited longer than they should."""
    return set(_qs().filter(_late_q(), pk__in=[c.pk for c in cases])
               .values_list("pk", flat=True))


def counts():
    """For the menu and the Overview: cases needing a reply, and of those the
    late and the urgent ones."""
    needs = _qs().filter(status=SupportCase.OPEN)
    return {"open": needs.count(), "late": needs.filter(_late_q()).count(),
            "urgent": needs.filter(priority=SupportCase.URGENT).count()}


#: the list's filters, in the order of its chips
VIEWS = [("open", "Need our reply"), ("late", "Late"), ("mine", "Mine"),
         ("unassigned", "Nobody's yet"), ("waiting", "Waiting for the church"),
         ("solved", "Solved"), ("all", "All")]


def view_filter(view, staff):
    active = ~Q(status=SupportCase.SOLVED)
    return {"open": Q(status=SupportCase.OPEN), "late": _late_q(),
            "mine": active & Q(assigned_to=staff),
            "unassigned": active & Q(assigned_to__isnull=True),
            "waiting": Q(status=SupportCase.WAITING),
            "solved": Q(status=SupportCase.SOLVED), "all": Q()}[view]


def search_q(text):
    q = (Q(subject__icontains=text) | Q(raised_by__icontains=text)
         | Q(church__name__icontains=text) | Q(church__code__iexact=text))
    digits = text.lower().removeprefix("c-").strip()
    if digits.isdecimal() and len(digits) < 12:
        q |= Q(pk=int(digits))
    return q


def speed(days=30):
    """How quickly cases of the last ``days`` got their first reply (the
    middle one, in hours), and how many were solved."""
    since = timezone.now() - dt.timedelta(days=days)
    gaps = [(b - a).total_seconds() / 3600 for a, b in
            _qs().filter(created_at__gt=since, first_reply_at__isnull=False)
            .values_list("created_at", "first_reply_at")]
    return {"first_reply": statistics.median(gaps) if gaps else None,
            "solved": _qs().filter(solved_at__gt=since).count()}


# ---------------------------------------------------------------- reading: the church

def available(church):
    """Cases are raised from a real church in multi-church mode. A training
    copy has made-up names, and nothing leaves it."""
    from tenants import context
    return church is not None and context.multi_church() and not church.is_training


def for_church_user(church, user):
    """The cases ``user`` may see: a treasurer sees all of the church's,
    anyone else those they raised."""
    from core.roles import is_treasurer
    qs = _qs().filter(church_id=church.pk)
    return qs if is_treasurer(user) else qs.filter(church_user_id=user.pk)


def church_messages(case):
    """The conversation as the church sees it: never the internal notes."""
    return (case.messages.using("control").exclude(kind=CaseMessage.NOTE)
            .prefetch_related(_files_without_data()))


def staff_messages(case):
    return case.messages.using("control").prefetch_related(_files_without_data())


def _files_without_data():
    from django.db.models import Prefetch
    return Prefetch("files", CaseFile.objects.using("control").defer("data"))


def file_response(f):
    from django.http import HttpResponse
    from django.utils.http import content_disposition_header
    kind = FILE_TYPES.get(extension(f.name), "application/octet-stream")
    response = HttpResponse(bytes(f.data), content_type=kind)
    response["Content-Disposition"] = content_disposition_header(
        not kind.startswith("image/"), f.name)
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["Cache-Control"] = "private, max-age=300"
    return response
