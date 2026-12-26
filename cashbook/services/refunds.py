"""Expense refunds: money that came back against an expense.

An ExpenseRefund is what the books count. When the money comes back through
the bank, the statement also brings a credit for it, and that credit is the
same money: linking the two keeps the credit out of income, so the refund is
counted once. Unlinking (removing the refund) puts the credit back in the
review queue.
"""
import datetime as dt

from django.core.exceptions import ValidationError
from django.db import transaction as db_tx
from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from cashbook.models import Expense, ExpenseRefund

COUNTED = (Expense.Status.APPROVED, Expense.Status.PAID)
#: How far back the "which expense was this?" list looks before a search.
RECENT_DAYS = 120


def counted_refunds():
    """Refunds that move a fund balance: those on approved or paid expenses."""
    return ExpenseRefund.objects.filter(expense__status__in=COUNTED)


def locked_refund_refusal(expense):
    """Why ``expense`` can't change how it is posted, or None. A refund's
    journal follows its expense, so changing the expense would rewrite the
    month the refund is in, even when the expense's own month is open."""
    from core.models import period_locked
    for day in expense.refunds.values_list("date", flat=True):
        lock = period_locked(day)
        if lock:
            return (f"This expense has a refund dated {day:%d %b %Y}, and {lock} "
                    f"is locked. Unlock that period before changing the expense's "
                    f"amount, fund, category, type or approval.")
    return None


def awaiting_match_q():
    """Refunds that came back through the bank with no credit linked yet. The
    query twin of ExpenseRefund.awaiting_bank_match."""
    return (Q(bank_transaction__isnull=True, to_petty_cash=False)
            & ~Q(method=Expense.Method.CASH))


def refundable_expenses(amount, on, term=""):
    """Expenses a bank credit of ``amount`` on ``on`` could be a refund of."""
    money = DecimalField(max_digits=12, decimal_places=2)
    qs = (Expense.objects.filter(status__in=COUNTED, date__lte=on)
          .select_related("department")
          .annotate(left=F("amount") - Coalesce(Sum("refunds__amount"), Value(0),
                                                output_field=money))
          .filter(left__gte=amount))
    term = (term or "").strip()
    if term:
        match = (Q(description__icontains=term) | Q(claimant__icontains=term)
                 | Q(payee__icontains=term) | Q(voucher_no__icontains=term)
                 | Q(department__name__icontains=term))
        if term.lstrip("#").isdigit():
            match |= Q(pk=int(term.lstrip("#")))
        qs = qs.filter(match)
    else:
        qs = qs.filter(date__gte=on - dt.timedelta(days=RECENT_DAYS))
    return qs.order_by("-date", "-id")


def matching_refunds(txn):
    """Refunds already recorded that this bank credit could be."""
    return (counted_refunds().filter(awaiting_match_q(), amount=txn.amount)
            .select_related("expense", "expense__department")
            .order_by("-date", "-id"))


def available_credits():
    """Only a confirmed, unreceipted bank credit can fund a refund."""
    from giving.models import Transaction
    return Transaction.objects.active().filter(
        channel=Transaction.Channel.BANK, direction=Transaction.Direction.CREDIT,
        allocation_status=Transaction.Status.REVIEW, confirmed=True,
        excluded_from_income=False, is_banking=False, manual_receipt=False,
        processed_via_envelope=False, amount__gt=0)


def queued_credits(amounts):
    """{amount: a bank credit waiting in the review queue for that amount}."""
    return {t.amount: t for t in available_credits().filter(amount__in=set(amounts)).order_by("date")}


@db_tx.atomic
def link_credit(txn, user, *, refund=None, expense=None):
    """Record the bank credit ``txn`` as a refund: either one already on file
    (``refund``) or a new one on ``expense``. Raises ValidationError."""
    from giving.models import Transaction
    from core.models import period_locked
    txn = available_credits().select_for_update().filter(pk=txn.pk).first()
    if txn is None:
        raise ValidationError("Choose a confirmed bank credit still waiting in the review queue.")
    if period_locked(txn.date):
        raise ValidationError("This bank credit belongs to a locked period.")
    if refund is None:
        # hold the expense so two refunds can't both take the same remainder
        expense = Expense.objects.select_for_update().get(pk=expense.pk)
        refund = ExpenseRefund(
            expense=expense, date=txn.date, amount=txn.amount,
            method=Expense.Method.BANK,
            reference=(txn.mpesa_ref or txn.core_ref or txn.reference or "")[:40],
            note=(txn.payer_name or "")[:200], recorded_by=user)
    else:
        refund = ExpenseRefund.objects.select_for_update().get(pk=refund.pk)
        if period_locked(refund.date):
            raise ValidationError("This refund belongs to a locked period.")
        if not refund.awaiting_bank_match or refund.amount != txn.amount:
            raise ValidationError("That refund doesn't match this bank credit.")
    refund.bank_transaction = txn
    refund.full_clean()
    refund.save()           # first, so the ledger knows the credit is this refund
    txn.department = None
    txn.excluded_from_income = True
    txn.allocation_status = Transaction.Status.MANUAL
    txn.claimed_by = user
    txn.claimed_at = timezone.now()
    txn.save(update_fields=["department", "excluded_from_income",
                            "allocation_status", "claimed_by", "claimed_at"])
    return refund


def release_credit(txn_id):
    """The refund this credit was linked to is gone: back to the queue with it."""
    from giving.models import Transaction
    txn = Transaction.objects.filter(pk=txn_id, is_reversed=False).first()
    if txn is None:
        return
    txn.excluded_from_income = False
    txn.allocation_status = Transaction.Status.REVIEW
    txn.claimed_by = None
    txn.claimed_at = None
    txn.save(update_fields=["excluded_from_income", "allocation_status",
                            "claimed_by", "claimed_at"])
