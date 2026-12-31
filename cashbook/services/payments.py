"""Payment-instrument lifecycle. Every state change flows through
apply_event(), which (atomically) moves the status, stamps the event's OWN
date field — business dates never overwrite each other — and records a
PaymentEvent row (user, business date, from/to status, reference, comment).
The current status is therefore always the product of the latest lifecycle
event, and the full history is on the instrument's timeline.

None of this touches the ledger: the instrument's source document (the
expense voucher, remittance, refund or transfer) is the accounting; the
instrument tracks HOW and WHEN the money physically moved.
"""
import datetime as dt

from django.core.exceptions import ValidationError
from django.db import transaction as db_tx


# states an instrument never leaves
_FINAL_STATES = {"CANCELLED", "REJECTED", "VOIDED", "REVERSED", "EXPIRED",
                 "STOPPED"}

# event -> (resulting status, date field stamped by the event)
_TRANSITIONS = {
    "APPROVE": ("APPROVED", None),
    "PREPARE": ("PREPARED", "date_prepared"),
    "ISSUE": ("ISSUED", "date_issued"),
    "PRESENT": ("PRESENTED", "date_presented"),
    "CLEAR": ("CLEARED", "date_cleared"),
    "CANCEL": ("CANCELLED", "date_cancelled"),
    "REJECT": ("REJECTED", "date_cancelled"),
    "VOID": ("VOIDED", "date_voided"),
    "REVERSE": ("REVERSED", "date_reversed"),
    "EXPIRE": ("EXPIRED", "date_cancelled"),
}

# events that only make sense on an instrument that reached the bank pipeline
_NEEDS_ISSUED = {"PRESENT", "CLEAR", "REVERSE"}
# events refused on a cleared instrument (money moved — reverse it instead)
_BLOCKED_WHEN_CLEARED = {"APPROVE", "PREPARE", "ISSUE", "PRESENT", "CANCEL",
                         "REJECT", "VOID", "EXPIRE"}

# The moves a person may make from the register, by the state the instrument
# is in now. The service below stays permissive for system callers (imports,
# remittance settlement, tests that walk a cheque straight to issued), but a
# human clicking in the register must follow the approval chain: a draft is
# approved before it is prepared or issued, and a cancelled, voided, reversed,
# rejected or expired instrument is final — it is re-issued, never revived.
REGISTER_MOVES = {
    "APPROVE": {"DRAFT"},
    "PREPARE": {"APPROVED"},
    "ISSUE": {"APPROVED", "PREPARED"},
    "PRESENT": {"ISSUED", "OUTSTANDING"},
    "CLEAR": {"ISSUED", "OUTSTANDING", "PRESENTED"},
    "CANCEL": {"DRAFT", "APPROVED", "PREPARED", "ISSUED", "OUTSTANDING",
               "PRESENTED"},
    "VOID": {"DRAFT", "APPROVED", "PREPARED", "ISSUED", "OUTSTANDING",
             "PRESENTED"},
    "REJECT": {"DRAFT", "APPROVED", "PREPARED"},
    "EXPIRE": {"ISSUED", "OUTSTANDING", "PRESENTED"},
    "REVERSE": {"CLEARED"},
}


def register_move_refusal(inst, event):
    """Why a person may not make this move from the register, or "" if they
    may. Kept beside the transitions so the rule and the buttons agree."""
    event = (event or "").upper()
    allowed = REGISTER_MOVES.get(event)
    if allowed is None or inst.status in allowed:
        return ""
    if inst.status == "DRAFT" and event in ("PREPARE", "ISSUE"):
        return "Approve this payment before it is prepared or issued."
    if inst.status in _FINAL_STATES:
        return (f"This payment is {inst.get_status_display().lower()} — that is "
                f"final. Re-issue a replacement instead of changing it.")
    return (f"A payment that is {inst.get_status_display().lower()} cannot be "
            f"marked {_TRANSITIONS[event][0].lower()}.")


@db_tx.atomic
def apply_event(inst, event, user=None, *, on=None, comment="",
                reference="", bank_transaction=None):
    """Apply one lifecycle event to a payment instrument. Returns the
    PaymentEvent recorded. `on` is the business date (defaults to today);
    for CLEAR it is the bank's clearance date and drives every historical
    reconciliation afterwards."""
    from cashbook.models import PaymentEvent, PaymentInstrument

    event = (event or "").upper()
    if event not in _TRANSITIONS:
        raise ValidationError(f"Unknown payment event '{event}'.")
    new_status, date_field = _TRANSITIONS[event]
    on = on or dt.date.today()

    if inst.status in _FINAL_STATES:
        # a cancelled/voided/reversed cheque never comes back to life — it
        # would reappear as outstanding on every reconciliation, or clear a
        # bank debit that belongs to its replacement
        raise ValidationError(
            f"This payment is {inst.get_status_display().lower()} — that is "
            f"final. Re-issue a replacement instead of changing it.")
    if inst.status == PaymentInstrument.Status.CLEARED \
            and event in _BLOCKED_WHEN_CLEARED:
        raise ValidationError(
            "This payment has already cleared the bank — the money moved. "
            "Reverse it instead of changing its state.")
    if event in _NEEDS_ISSUED and not inst.date_issued:
        raise ValidationError(
            f"Cannot mark an un-issued instrument as {new_status.lower()}.")
    if event == "CLEAR" and inst.date_issued and on < inst.date_issued:
        raise ValidationError(
            "The cleared date cannot be before the issue date.")

    # Clearing in January changes the January register. Backdating that
    # event into locked December, or issuing with a locked, pre-filled
    # cheque date, would also change the earlier reconciliation.
    from core.models import blocked_reasons
    dates = [on]
    if event == "ISSUE":
        dates.append(inst.date_issued)
    if (inst.source_kind == PaymentInstrument.SourceKind.PETTY_CASH
            and event in ("CANCEL", "VOID", "REVERSE", "REJECT")):
        # Cancellation deletes the float top-up. Protect its posting date.
        from cashbook.models import PettyCashTopUp
        dates.extend(PettyCashTopUp.objects.filter(instrument=inst)
                     .values_list("date", flat=True))
    blocked = blocked_reasons(dates, check_sabbath=False)
    if blocked:
        raise ValidationError(next(iter(blocked.values())))

    if event == "CLEAR":
        from cashbook.models import Expense
        for exp in inst.all_expenses:
            if exp.status not in (Expense.Status.APPROVED, Expense.Status.PAID):
                raise ValidationError("Only approved vouchers can be settled by a payment.")
            if (bank_transaction is not None and exp.bank_transaction_id
                    and exp.bank_transaction_id != bank_transaction.pk):
                raise ValidationError("This voucher is already linked to a different debit.")

    from_status = inst.status
    fields = ["status"]
    inst.status = new_status
    if date_field:
        # ISSUE keeps an existing issue date (re-marking never rewrites the
        # original business date); every other event stamps its own field
        if date_field == "date_issued" and inst.date_issued:
            pass
        else:
            setattr(inst, date_field, on)
            fields.append(date_field)
    if event == "APPROVE":
        from django.utils import timezone
        inst.approved_by = user
        inst.approved_at = timezone.now()
        fields += ["approved_by", "approved_at"]
    if event == "CLEAR" and bank_transaction is not None:
        if getattr(bank_transaction, "direction", "DEBIT") != "DEBIT":
            raise ValidationError("Only a bank DEBIT can clear a payment.")
        inst.bank_transaction = bank_transaction
        fields.append("bank_transaction")
        reference = reference or (bank_transaction.core_ref
                                  or f"debit #{bank_transaction.pk}")
    inst.save(update_fields=fields)

    # A petty-cash cheque is TWO movements, not one: money leaves the bank, and
    # money arrives in the tin. Both must be recorded or the books do not add up
    # — record only the cheque and the float is understated; record only the
    # top-up and the bank is overstated.
    #
    # So the top-up is created HERE, when the cheque is issued (which is when the
    # treasurer walks it to the bank and brings the notes back), rather than left
    # for someone to remember to enter separately. A hand that enters one half and
    # forgets the other is exactly what this exists to prevent.
    if event == "ISSUE" and inst.source_kind == PaymentInstrument.SourceKind.PETTY_CASH:
        _replenish_petty_cash(inst, user, on)
    if event in ("CANCEL", "VOID", "REVERSE", "REJECT") \
            and inst.source_kind == PaymentInstrument.SourceKind.PETTY_CASH:
        _unreplenish_petty_cash(inst)

    return PaymentEvent.objects.create(
        payment=inst, event=event, from_status=from_status,
        to_status=new_status, on=on, user=user,
        reference=reference[:120], comment=comment[:200])


def _replenish_petty_cash(inst, user, on):
    """Put the cash from an issued petty-cash cheque into the float.

    Idempotent: re-marking a cheque as issued must not top the float up twice.
    Cancelling or voiding it removes the top-up again — see
    `_unreplenish_petty_cash`, called from the same state machine.
    """
    from cashbook.models import PettyCashTopUp
    if PettyCashTopUp.objects.filter(instrument=inst).exists():
        return
    PettyCashTopUp.objects.create(
        date=on, amount=inst.amount, instrument=inst,
        note=(f"Petty cash replenished by "
              f"{inst.get_method_display().lower()}"
              + (f" {inst.instrument_number}" if inst.instrument_number else "")
              + ".")[:200],
        recorded_by=user)


def _unreplenish_petty_cash(inst):
    """The cheque did not happen after all — take the cash back out of the float.

    A cancelled or voided cheque never became notes in the tin, so a float that
    still counts it is a float that will not reconcile against the money actually
    there.
    """
    from cashbook.models import PettyCashTopUp
    PettyCashTopUp.objects.filter(instrument=inst).delete()


@db_tx.atomic
def reissue(inst, user, *, number="", on=None, comment=""):
    """Cancel a (lost/stale/spoilt) instrument and open a fresh draft copy for
    the same obligation — the standard cancelled-cheque / re-issued-cheque
    flow. The old instrument keeps its full history; the new one references
    it."""
    from cashbook.models import PaymentInstrument
    if inst.status == PaymentInstrument.Status.CLEARED:
        raise ValidationError("A cleared payment cannot be re-issued.")
    on = on or dt.date.today()
    apply_event(inst, "CANCEL", user, on=on,
                comment=comment or "Cancelled for re-issue")
    copy = PaymentInstrument.objects.create(
        method=inst.method, instrument_number=(number or "")[:40],
        payee=inst.payee, amount=inst.amount, bank_account=inst.bank_account,
        source_kind=inst.source_kind, expense=inst.expense,
        remittance_batch=inst.remittance_batch, refund=inst.refund,
        transfer=inst.transfer,
        note=f"Re-issue of {inst.instrument_number or f'payment #{inst.pk}'}"[:200],
        recorded_by=user, status=PaymentInstrument.Status.DRAFT)
    if inst.pk:
        copy.extra_expenses.set(inst.extra_expenses.all())
    from cashbook.models import PaymentEvent
    PaymentEvent.objects.create(
        payment=copy, event=PaymentEvent.Event.REISSUE,
        from_status="", to_status="DRAFT", on=on, user=user,
        reference=(inst.instrument_number or str(inst.pk))[:120],
        comment=f"Replaces cancelled instrument #{inst.pk}")
    return copy


def link_recorded_vouchers(txn, expenses):
    """Settle already recognised vouchers in the caller's locked transaction.

    The bank line remains a real outflow. Only each voucher carries a fund.
    Keep the original bank narration, payment date and journal identity.
    """
    from cashbook.models import Expense
    from giving.models import Transaction

    if not expenses or sum(e.amount for e in expenses) != txn.amount:
        raise ValidationError("The vouchers must cover the entire debit.")
    for expense in expenses:
        if expense.status not in (Expense.Status.APPROVED, Expense.Status.PAID) or expense.bank_transaction_id:
            raise ValidationError("Select approved or paid vouchers without a bank match.")
        expense.bank_transaction = txn
        fields = ["bank_transaction"]
        if expense.status == Expense.Status.APPROVED:
            expense.status = Expense.Status.PAID
            expense.paid_date = txn.date
            fields.extend(["status", "paid_date"])
        # Keep history and cache invalidation. This transition has no effect
        # on the amount, date, account or fund of the posted journal.
        expense._settling_recorded_voucher = True
        try:
            expense.save(update_fields=fields)
        finally:
            del expense._settling_recorded_voucher
    txn.department = None
    txn.allocation_status = Transaction.Status.MANUAL
    txn.save(update_fields=["department", "allocation_status"])


@db_tx.atomic
def clear_for_bank_debit(txn, user, expenses=None):
    """Debit-queue integration: when an imported bank DEBIT is matched to
    expense voucher(s), clear their outstanding payment instruments with the
    DEBIT'S DATE as the cleared date and link the debit for the
    reconciliation trail. Instruments already cleared (or already linked to a
    different debit) are left alone — no duplicates, ever. Returns the
    instruments cleared."""
    from cashbook.models import PaymentInstrument
    from django.db.models import Q
    if expenses is None:
        expenses = list(txn.matched_expenses.all()) \
            if hasattr(txn, "matched_expenses") else []
    exp_ids = [e.pk for e in expenses]
    if not exp_ids:
        return []
    qs = (PaymentInstrument.objects.filter(
            Q(expense_id__in=exp_ids) | Q(extra_expenses__id__in=exp_ids))
          .filter(status__in=PaymentInstrument.OUTSTANDING_STATES,
                  bank_transaction__isnull=True)
          .distinct())
    cleared = []
    for inst in qs:
        apply_event(inst, "CLEAR", user, on=txn.date,
                    bank_transaction=txn,
                    comment="Cleared by matched bank debit")
        cleared.append(inst)
    # Instruments someone already marked cleared by hand in the register have
    # no debit on them yet: this is that debit, so tie it on for the trail.
    # Their status and cleared date stay as the person recorded them.
    for inst in (PaymentInstrument.objects.filter(
                    Q(expense_id__in=exp_ids) | Q(extra_expenses__id__in=exp_ids))
                 .filter(status=PaymentInstrument.Status.CLEARED,
                         bank_transaction__isnull=True)
                 .distinct()):
        inst.bank_transaction = txn
        inst.save(update_fields=["bank_transaction"])
    return cleared


@db_tx.atomic
def auto_clear_cheques_for_debits(txns, user):
    """Clear outstanding cheques the bank has now shown as debited.

    Called from the statement importer, over the DEBIT transactions it has just
    posted. A cheque number is exact — the bank issues each one once, prints it
    in the narration, and it is the same number written on the cheque stub — so a
    number match is not a guess and does not need a human to confirm it.

    The amount must agree as well. A number that matches with a DIFFERENT amount
    is a cheque that was altered, or partly paid, or misread — and that wants
    somebody's eyes on it, not a silent tick. It is left outstanding and shows up
    in the debit queue, where the existing suggestion machinery will offer it.

    An amount-only match is never auto-applied: two cheques for the same amount
    are perfectly ordinary, and guessing between them would clear the wrong one.
    """
    from cashbook.models import Expense, PaymentInstrument
    from statements.services.reconcile import _cheque_numbers

    outstanding = list(
        PaymentInstrument.objects
        .filter(status__in=PaymentInstrument.OUTSTANDING_STATES,
                bank_transaction__isnull=True)
        .exclude(instrument_number=""))
    if not outstanding:
        return []

    cleared = []
    for txn in txns:
        if txn.direction != "DEBIT":
            continue
        narration = (txn.raw_narration or txn.reference or "").upper()
        if not narration:
            continue
        cheque_numbers = _cheque_numbers(narration)
        for inst in outstanding:
            if not _instrument_number_in_narration(inst.instrument_number,
                                                   narration, cheque_numbers):
                continue
            if inst.amount != txn.amount:
                # the number matches but the money does not — leave it for a human
                continue
            if inst.bank_account_id and txn.bank_account_id and inst.bank_account_id != txn.bank_account_id:
                continue
            ids = [e.pk for e in inst.all_expenses]
            expenses = list(Expense.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
            if (len(expenses) != len(ids) or any(e.bank_transaction_id for e in expenses)
                    or (expenses and sum(e.amount for e in expenses) != txn.amount)):
                # A part payment is not proof that every voucher is settled.
                continue
            try:
                apply_event(inst, "CLEAR", user=user, on=txn.date,
                            bank_transaction=txn,
                            comment=f"Cleared automatically: the bank's statement shows "
                                    f"this cheque debited on {txn.date:%d %b %Y}.")
            except ValidationError:
                # Leave the cheque and debit open for review, including if
                # a voucher has since been returned for approval.
                continue
            # Settle the expense(s) the cheque paid and resolve the debit, so a
            # cheque that reconciles exactly leaves the debit queue instead of
            # sitting there asking to be classified by hand. Only when a fund is
            # actually charged (expenses behind the instrument): a bare cheque
            # with no linked expense still clears for the trail, but its debit
            # stays in the queue so a fund is not left uncharged.
            if expenses:
                link_recorded_vouchers(txn, expenses)
            cleared.append(inst)
            outstanding.remove(inst)
            break
    return cleared


def _instrument_number_in_narration(number, narration, cheque_numbers):
    """True when `number` is the cheque/instrument on this `narration`.

    Matched three ways, strongest first, so a bank that prints "CHQ No.000412"
    reconciles against a cheque book recorded as "412" and vice versa:
      * the statement's parsed cheque number (leading zeros stripped) equals it;
      * the number appears literally in the narration;
      * the number with its leading zeros stripped appears in the narration.
    """
    import re
    num = (number or "").strip().upper()
    if not num:
        return False
    bare = num.lstrip("0") or "0"
    if bare in cheque_numbers:
        return True
    # A whole-number match, never a substring: cheque 12 must not "appear" in
    # a narration about 1234 or account 5512. Digits are bounded by
    # non-digits (so "CHQ412" and "No.000412" still match 412); a reference
    # with letters in it (an M-Pesa code) is bounded by non-alphanumerics.
    for v in {num, num.lstrip("0")}:
        if not v:
            continue
        edge = r"\d" if v.isdigit() else r"[0-9A-Z]"
        if v.isdigit():
            # leading zeros the bank pads with are not a different number
            pattern = rf"(?<!{edge})0*{re.escape(v.lstrip('0') or '0')}(?!{edge})"
        else:
            pattern = rf"(?<!{edge}){re.escape(v)}(?!{edge})"
        if re.search(pattern, narration):
            return True
    return False


def suggest_instruments_for_debits(debits):
    """Load candidates once for the page. Ambiguity belongs in the manual picker."""
    from collections import defaultdict
    from cashbook.models import PaymentInstrument
    from statements.services.reconcile import _cheque_numbers, _narration

    by_amount = defaultdict(list)
    payments = PaymentInstrument.objects.filter(
        status__in=PaymentInstrument.OUTSTANDING_STATES, bank_transaction=None,
        amount__in={d.amount for d in debits})
    for inst in payments:
        by_amount[inst.amount].append(inst)
    suggestions = {}
    for debit in debits:
        candidates = [inst for inst in by_amount[debit.amount]
                      if (not inst.bank_account_id or not debit.bank_account_id
                          or inst.bank_account_id == debit.bank_account_id)
                      and inst.date_issued and inst.date_issued <= debit.date]
        narration = _narration(debit).upper()
        numbers = _cheque_numbers(narration)
        if numbers:
            # A different number in the narration (e.g. an account number)
            # cannot override an explicit cheque reference.
            numbered = [p for p in candidates if p.method == "CHEQUE" and p.instrument_number
                        and (p.instrument_number.lstrip("0") or "0") in numbers]
        else:
            numbered = [p for p in candidates if _instrument_number_in_narration(
                p.instrument_number, narration, numbers)]
        if len(numbered) == 1:
            suggestions[debit.pk] = {"inst": numbered[0], "how": "number"}
        elif not numbers and len(candidates) == 1:
            suggestions[debit.pk] = {"inst": candidates[0], "how": "amount"}
    return suggestions


def suggest_instrument_for_debit(txn):
    """Single-item interface for the same conservative queue suggestions."""
    suggestion = suggest_instruments_for_debits([txn])
    if txn.pk in suggestion:
        return suggestion[txn.pk]["inst"], suggestion[txn.pk]["how"]
    return None, None
