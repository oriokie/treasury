"""Leader expense claims and advance requests (C1) and their notifications (C3).

A request never posts anything to the books. Paying it goes through the normal
expense or advance screen, and the request follows the record it became.
"""
import logging

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from cashbook.models import Expense, ExpenseAttachment, FundRequest

logger = logging.getLogger(__name__)
S = FundRequest.Status


class RequestError(ValueError):
    pass


# --- notifications -------------------------------------------------------------

def _leader_link(req):
    return reverse("leader_request_detail", args=[req.pk])


def tell_requester(req, message):
    """In-app always; SMS when SMS is on and the request has a phone; Telegram
    when the leader has linked the bot. Never raises: a failed text must not
    undo an approval."""
    from core.models import SiteConfig, TelegramSession
    from core.services.notifications import notify
    notify("REQUEST", message, link=_leader_link(req), recipients=[req.requested_by])
    try:
        cfg = SiteConfig.get()
        if cfg.sms_enabled and req.phone:
            from core.services.sms import send_sms
            send_sms(req.phone, f"{cfg.church_name}: {message}"[:300], cfg)
        if getattr(cfg, "telegram_enabled", False):
            chats = (TelegramSession.objects.filter(user=req.requested_by)
                     .values_list("chat_id", flat=True))
            if chats:
                from core.services.telegram_bot import send_message
                for chat in chats:
                    send_message(chat, message, cfg)
    except Exception:  # pragma: no cover - logged, never raised
        logger.exception("could not notify requester of fund request %s", req.pk)


def _tell_treasurers(req, message):
    from core.services.notifications import notify
    notify("APPROVAL", message, link=reverse("fund_request_detail", args=[req.pk]))


def _what(req):
    return f"{req.get_kind_display().lower()} of {req.amount:,.2f} for {req.description}"


# --- leader actions ------------------------------------------------------------

@transaction.atomic
def submit(*, user, kind, department, amount, description, claimant, category="",
           spent_on=None, needed_by=None, pay_to="", phone="", files=()):
    req = FundRequest.objects.create(
        kind=kind, department=department, amount=amount, description=description[:200],
        claimant=(claimant or user.get_full_name() or user.username)[:120],
        category=category, spent_on=spent_on, needed_by=needed_by,
        pay_to=pay_to[:120], phone=phone[:20], requested_by=user)
    add_files(req, files, user)
    _tell_treasurers(req, f"New {_what(req)} from {req.claimant} ({department.name})")
    return req


def add_files(req, files, user):
    from cashbook.models import FundRequestAttachment
    for f in files:
        FundRequestAttachment.objects.create(request=req, file=f, uploaded_by=user)


@transaction.atomic
def resubmit(req, *, user, **fields):
    if req.status not in (S.SUBMITTED, S.RETURNED):
        raise RequestError("Only a request that is waiting or was returned can be changed.")
    files = fields.pop("files", ())
    for k, v in fields.items():
        setattr(req, k, v)
    was_returned = req.status == S.RETURNED
    # Same rule as a new claim: a claim is for money already spent, so it
    # must carry its receipt, also when an advance request is turned into one.
    if req.kind == FundRequest.Kind.CLAIM and not files and not req.attachments.exists():
        raise RequestError("Attach the receipt: a claim can't be sent without one.")
    req.status = S.SUBMITTED
    req.save()
    add_files(req, files, user)
    if was_returned:
        _tell_treasurers(req, f"Returned {_what(req)} sent back by {req.claimant}")
    return req


def cancel(req):
    if req.status not in (S.SUBMITTED, S.RETURNED):
        raise RequestError("This request has already been acted on and can't be withdrawn.")
    req.status = S.CANCELLED
    req.save()


# --- treasurer actions ---------------------------------------------------------

def _decide(req, user, status, note):
    req.status = status
    req.decision_note = (note or "")[:300]
    req.decided_by = user
    req.decided_at = timezone.now()
    req.save()


def approve(req, user, note=""):
    if req.status != S.SUBMITTED:
        raise RequestError("Only a waiting request can be approved.")
    if req.requested_by_id == user.pk:
        raise RequestError("You can't approve your own request.")
    _decide(req, user, S.APPROVED, note)
    tell_requester(req, f"Your {_what(req)} was approved."
                   + (f" Note: {req.decision_note}" if req.decision_note else ""))


def return_request(req, user, reason):
    reason = (reason or "").strip()
    if not reason:
        raise RequestError("Say why it is being returned, so the leader can fix it.")
    if req.status not in (S.SUBMITTED, S.APPROVED) or req.expense_id or req.advance_id:
        raise RequestError("This request can no longer be returned.")
    _decide(req, user, S.RETURNED, reason)
    tell_requester(req, f"Your {_what(req)} was returned: {reason}")


def _lock_for_payment(req, user, kind):
    """Re-read the request under a row lock and check it may be paid by this
    user. Recording the payment approves a waiting request, so the same rules
    as ``approve`` apply: never your own, and only an approver may approve.
    Two people recording the same request at once: the second waits here,
    then finds it already linked and is refused."""
    from core import roles
    locked = FundRequest.objects.select_for_update().get(pk=req.pk)
    if locked.kind != kind or locked.expense_id or locked.advance_id or not locked.is_open:
        raise RequestError("This request has already been paid or closed.")
    if locked.requested_by_id == user.pk:
        raise RequestError("You can't pay your own request. Ask another treasurer.")
    if locked.status == S.SUBMITTED and not roles.can_approve(user):
        raise RequestError("A treasurer must approve this request before it is paid.")
    return locked


@transaction.atomic
def link_expense(req, exp, user):
    """The treasurer recorded the claim as an expense. Call it in the same
    transaction that saves the expense, so a refusal leaves no expense."""
    req = _lock_for_payment(req, user, FundRequest.Kind.CLAIM)
    req.expense = exp
    if req.status == S.SUBMITTED:
        req.status = S.APPROVED
        req.decided_by, req.decided_at = user, timezone.now()
        tell_requester(req, f"Your {_what(req)} was approved.")
    req.save()
    for att in req.attachments.all():
        ExpenseAttachment.objects.create(expense=exp, file=att.file.name,
                                         label=f"From request #{req.pk}",
                                         uploaded_by=att.uploaded_by)
    sync_from_expense(exp)


@transaction.atomic
def link_advance(req, adv, user):
    """The treasurer issued the advance: the money is out, so it is paid."""
    req = _lock_for_payment(req, user, FundRequest.Kind.ADVANCE)
    req.advance = adv
    req.status = S.PAID
    req.paid_at = timezone.now()
    if not req.decided_by_id:
        req.decided_by, req.decided_at = user, timezone.now()
    req.save()
    tell_requester(req, f"Your {_what(req)} has been paid ({adv.get_method_display()}).")


def sync_from_expense(exp):
    """Keep a claim in step with its expense: paid when the expense is paid,
    returned if the expense is rejected."""
    req = FundRequest.objects.filter(expense_id=exp.pk).first()
    if not req:
        return
    if exp.status == Expense.Status.PAID and req.status != S.PAID:
        req.status = S.PAID
        req.paid_at = timezone.now()
        req.save()
        tell_requester(req, f"Your {_what(req)} has been paid.")
    elif exp.status == Expense.Status.REJECTED and req.status in req.OPEN:
        req.status = S.RETURNED
        req.decision_note = "The expense recorded for this claim was rejected."
        req.expense = None
        req.save()
        tell_requester(req, f"Your {_what(req)} was returned: the expense was rejected.")


def prefill(req):
    """Initial values for the expense or advance screen."""
    return {
        "department": req.department_id, "amount": req.amount,
        "description": req.description, "claimant": req.claimant,
        "payee": req.claimant if not req.pay_to else f"{req.claimant} ({req.pay_to})"[:160],
        "category": req.category or None,
        "date": req.spent_on or timezone.localdate(),
    }
