"""Automatic bank reconciliation with confidence scoring.

Matches unreconciled bank DEBIT lines (statement withdrawals) to the internal
Expense each most likely pays, scoring on amount, date, reference/cheque and
payee/narration overlap. High-confidence matches are linked automatically;
medium-confidence matches are queued for a treasurer to confirm.

The score is transparent and additive so every figure can be explained:
    exact amount ............ 50   (required — a payment must equal the debit)
    same date ............... 25 / within 3 days 15 / within 10 days 8
    cheque/voucher in narration  20
    payee/description in narration 10
Capped at 100.  AUTO link ≥ 90,  REVIEW ≥ 55,  ignored below.
"""
import re

from django.core.exceptions import ValidationError
from django.db import transaction as db_tx
from django.utils import timezone

from cashbook.models import Expense
from core.models import blocked_reasons
from giving.models import Transaction
from statements.models import ReconciliationMatch
from statements.services.periods import LockedBankPeriod, require_open_periods

AUTO_THRESHOLD = 90
REVIEW_THRESHOLD = 55


def _narration(debit):
    return " ".join(filter(None, [debit.raw_narration, debit.mpesa_ref,
                                   debit.reference, debit.payer_name])).lower()


# cheque numbers in bank narrations: "CHQ No.000411", "CHEQUE 000411", "chq412"
_CHQ_RE = re.compile(r"(?:chq|cheque|chk)\s*(?:no\.?)?\s*0*(\d{3,})", re.I)


def _cheque_numbers(text):
    """Cheque numbers found in a narration, normalised (leading zeros stripped)."""
    return {m.group(1).lstrip("0") or "0" for m in _CHQ_RE.finditer(text or "")}


def _voucher_number(expense):
    """The expense's cheque/voucher number as bare digits (leading zeros stripped)."""
    v = "".join(ch for ch in (expense.voucher_no or "") if ch.isdigit())
    return (v.lstrip("0") or "0") if v else ""


def score(debit, expense):
    """Return (confidence, reason). Amount must match exactly or score is 0."""
    if debit.amount != expense.amount:
        return 0, ""
    pts, reasons = 50, ["exact amount"]
    days = abs((debit.date - expense.date).days)
    if days == 0:
        pts += 25; reasons.append("same date")
    elif days <= 3:
        pts += 15; reasons.append(f"within {days}d")
    elif days <= 14:
        pts += 8; reasons.append(f"within {days}d")
    narr = _narration(debit)
    # A cheque number is a near-unique handle: when the statement's cheque number
    # matches the expense's voucher/cheque number and the amount ties out, this is
    # a definitive clearing — score it strongly so the cheque auto-reconciles even
    # though it clears a few days after it was written.
    vno = _voucher_number(expense)
    if vno and vno in _cheque_numbers(narr):
        pts += 45; reasons.append(f"cheque no. {expense.voucher_no}")
    elif expense.voucher_no and expense.voucher_no.lower() in narr:
        pts += 20; reasons.append(f"cheque/voucher {expense.voucher_no}")
    tokens = [w for w in re.split(r"\W+", f"{expense.claimant} {expense.description}".lower())
              if len(w) > 3]
    if any(tok in narr for tok in tokens):
        pts += 10; reasons.append("payee in narration")
    return min(pts, 100), "; ".join(reasons)


def candidates_for(debit, expenses):
    best, best_reason, best_exp = 0, "", None
    for exp in expenses:
        c, reason = score(debit, exp)
        if c > best:
            best, best_reason, best_exp = c, reason, exp
    return best, best_reason, best_exp


def unmatched_debits():
    """One row per open bank debit regardless of how many vouchers it settled."""
    return (Transaction.objects.filter(Transaction.review_debits(), matched_expenses__isnull=True)
            .exclude(recon_matches__status__in=(ReconciliationMatch.Status.AUTO,
                                                ReconciliationMatch.Status.REVIEW,
                                                ReconciliationMatch.Status.CONFIRMED)))


def _standalone_vouchers():
    # A registered payment may cover several funds. Leave the whole instrument
    # to the debit queue or numbered cheque import, never score its parts.
    from cashbook.models import PaymentInstrument
    live = PaymentInstrument.objects.filter(
        status__in=(*PaymentInstrument.OUTSTANDING_STATES, PaymentInstrument.Status.CLEARED))
    return (Expense.objects.filter(bank_transaction=None,
                                   status__in=(Expense.Status.APPROVED, Expense.Status.PAID))
            .exclude(payments__in=live).exclude(covering_payments__in=live))


@db_tx.atomic
def _link(debit, expense, user=None):
    """Link an expense to its bank debit (mirrors the manual debit-match)."""
    # Suggestions can outlive a close, reversal, edit or another match.
    debit = Transaction.objects.select_for_update().get(pk=debit.pk)
    expense = _standalone_vouchers().select_for_update().filter(pk=expense.pk).first()
    if not expense:
        raise ValidationError("Review this voucher and any registered payment in Bank debits.")
    require_open_periods(debit.date, expense.date)
    if (debit.is_reversed or debit.is_reversal or debit.direction != Transaction.Direction.DEBIT
            or debit.channel != Transaction.Channel.BANK or debit.allocation_status != Transaction.Status.REVIEW
            or debit.amount != expense.amount or Expense.objects.filter(bank_transaction=debit).exists()):
        raise ValidationError("The debit or expense has changed. Review this match again.")
    from cashbook.services.payments import link_recorded_vouchers
    link_recorded_vouchers(debit, [expense])


def run_auto_reconcile(user=None):
    """Scan unreconciled debits, create ReconciliationMatch rows, auto-link the
    high-confidence ones. Returns a summary dict."""
    debits = list(unmatched_debits())
    expenses = list(_standalone_vouchers())
    locked = blocked_reasons((obj.date for rows in (debits, expenses) for obj in rows),
                             check_sabbath=False)
    auto = review = skipped = stale = 0
    for debit in debits:
        if debit.date in locked:
            skipped += 1
            continue
        conf, reason, exp = candidates_for(debit, expenses)
        if not exp or conf < REVIEW_THRESHOLD:
            continue
        # Do not fall through to a weaker candidate when the best match is locked.
        if exp.date in locked:
            skipped += 1
            continue
        status = (ReconciliationMatch.Status.AUTO if conf >= AUTO_THRESHOLD
                  else ReconciliationMatch.Status.REVIEW)
        try:
            with db_tx.atomic():
                linked = status == ReconciliationMatch.Status.AUTO
                if linked:
                    _link(debit, exp, user)
                ReconciliationMatch.objects.create(
                    transaction=debit, expense=exp, confidence=conf, reason=reason,
                    status=status, confirmed_by=user if linked else None,
                    confirmed_at=timezone.now() if linked else None)
        except LockedBankPeriod:
            skipped += 1
            continue
        except ValidationError:
            stale += 1
            continue
        if linked:
            expenses.remove(exp)        # don't reuse a linked expense
            auto += 1
        else:
            review += 1
    return {"auto": auto, "review": review, "locked": skipped, "stale": stale}


@db_tx.atomic
def confirm(match, user):
    match = ReconciliationMatch.objects.select_for_update().get(pk=match.pk)
    if match.status != ReconciliationMatch.Status.REVIEW or not match.expense_id:
        raise ValidationError("This match is no longer awaiting confirmation.")
    _link(match.transaction, match.expense, user)
    match.status = ReconciliationMatch.Status.CONFIRMED
    match.confirmed_by = user
    match.confirmed_at = timezone.now()
    match.save(update_fields=["status", "confirmed_by", "confirmed_at"])


@db_tx.atomic
def reject(match):
    match = ReconciliationMatch.objects.select_for_update().get(pk=match.pk)
    if match.status not in (ReconciliationMatch.Status.AUTO, ReconciliationMatch.Status.REVIEW):
        raise ValidationError("This match has already been reviewed.")
    # if it had been auto-linked, unlink the expense
    if match.status == ReconciliationMatch.Status.AUTO and match.expense:
        debit = Transaction.objects.select_for_update().get(pk=match.transaction_id)
        exp = Expense.objects.select_for_update().get(pk=match.expense_id)
        if exp.bank_transaction_id == debit.pk:
            require_open_periods(exp.date, debit.date)
            exp.bank_transaction = None
            exp.save(update_fields=["bank_transaction"])
            if not Expense.objects.filter(bank_transaction=debit).exists():
                debit.department = None
                debit.allocation_status = Transaction.Status.REVIEW
                debit.save(update_fields=["department", "allocation_status"])
    match.status = ReconciliationMatch.Status.REJECTED
    match.save(update_fields=["status"])
