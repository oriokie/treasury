"""Turn recurring-expense schedules into actual Expense records on their due dates.

Generation is idempotent (it never creates a second expense for the same schedule
and date) and never posts into a locked/closed period.
"""
import datetime as dt
from calendar import monthrange

from core.models import SiteConfig, period_locked
from core.utils import sabbath_week_of
from cashbook.models import Expense, RecurringAdjustment, RecurringExpense
from cashbook.services.expenses import new_expense_status


def due_dates(sched, upto):
    """All due dates for a schedule from its start (or the day after it last
    generated) through `upto`, respecting an optional end date."""
    begin = sched.start_date or dt.date(2000, 1, 1)
    if sched.last_generated and sched.last_generated >= begin:
        begin = sched.last_generated + dt.timedelta(days=1)
    end = upto
    if sched.end_date and sched.end_date < end:
        end = sched.end_date
    out = []
    if begin > end:
        return out
    if sched.frequency == RecurringExpense.Frequency.SABBATH:
        # first Saturday on/after begin (Mon=0 … Sat=5), then weekly
        d = begin + dt.timedelta((5 - begin.weekday()) % 7)
        while d <= end:
            out.append(d)
            d += dt.timedelta(days=7)
    else:  # MONTHLY / QUARTERLY / YEARLY — step by months, anchored to start month
        step = {RecurringExpense.Frequency.MONTHLY: 1,
                RecurringExpense.Frequency.QUARTERLY: 3,
                RecurringExpense.Frequency.YEARLY: 12}.get(sched.frequency, 1)
        anchor = (sched.start_date or begin).month
        y, m = begin.year, begin.month
        while dt.date(y, m, 1) <= end:
            if (m - anchor) % step == 0:
                dom = min(sched.day_of_month or 1, monthrange(y, m)[1])
                d = dt.date(y, m, dom)
                if begin <= d <= end:
                    out.append(d)
            m += 1
            if m > 12:
                m, y = 1, y + 1
    return out


def adjustments(sched):
    """The schedule's moved and skipped instalments, by original due date."""
    if not sched.pk:
        return {}
    return {a.due_date: a for a in RecurringAdjustment.objects.filter(schedule=sched)}


def effective_date(d, adj):
    """When instalment `d` actually falls due, after any move."""
    a = adj.get(d)
    if a and a.kind == RecurringAdjustment.Kind.MOVE and a.moved_to:
        return a.moved_to
    return d


def generate_schedule(sched, upto=None, user=None, held=None, force_dates=()):
    """Create the outstanding Expense records for one schedule. Returns count.

    An instalment that looks as if it was already paid by hand (see
    `possible_duplicates`) is not created: it is appended to `held` as
    ``(sched, date, matches)`` when a list is given, and left due so the page
    can ask whether it is the same payment. Dates in `force_dates` are created
    regardless — the treasurer has said it is a different payment."""
    upto = upto or dt.date.today()
    cfg = SiteConfig.get()
    # The configuration flag — not the role of whoever clicked "Generate" — decides
    # whether generated items are auto-approved. High-value items (at/above the dual
    # approval threshold) are never auto-approved; they wait for treasurer sign-off.
    threshold = cfg.dual_approval_threshold or 0
    high_value = threshold and sched.amount >= threshold
    auto = (not cfg.require_expense_approval) and not high_value
    actor = user or sched.created_by          # who recorded the generation
    # What state the generated row starts in is NOT decided here. That rule
    # lives in `services.expenses.new_expense_status`, which the spreadsheet
    # import and the batch screen both read through `expenses.record`; this
    # path used to restate it as "APPROVED if auto else PENDING", which is the
    # rule minus its first and most easily forgotten clause: money paid out of
    # the petty cash tin has already left the drawer, so the row is PAID, not
    # awaiting somebody's approval. A schedule with `paid_from_petty_cash` ticked
    # therefore generated PENDING rows under the default configuration
    # (`require_expense_approval` defaults on), and `petty_balance_asof` counts
    # only APPROVED/PAID disbursements — so the float went on reporting cash
    # the box no longer held, until someone approved a payment that had already
    # happened.
    #
    # The dual-approval threshold still governs `auto` above, and still holds a
    # high-value bank payment back for sign-off. It cannot hold back a
    # petty-cash one: that money is spent, and recording it as pending would
    # not un-spend it, only hide it from the float.
    #
    # `user=sched.created_by`, not the caller: the schedule's owner is the
    # approver of record. Generation is often run by a cron job with no user at
    # all, and whoever clicks "Generate" is not thereby approving anything.
    status, approver, is_paid = new_expense_status(
        paid_from_petty_cash=sched.paid_from_petty_cash,
        auto_approve=auto, user=sched.created_by)
    adj = adjustments(sched)
    n = 0
    new_last = sched.last_generated
    hit_locked_gap = False

    def _make(d, eff):
        """Create instalment `d` (its original due date), dated `eff` (when it
        actually falls due, after any move). Returns True, False (already
        there) or None (held back as a possible duplicate)."""
        # Keyed on the instalment, not on the date the cash moved. An
        # instalment settled early sits under an earlier `date` but carries
        # `recurring_due_date=d`, so it is recognised here and the schedule does
        # not raise a second charge for the same period.
        if Expense.objects.filter(recurring=sched, recurring_due_date=d).exists():
            return False
        if d not in force_dates:
            dups = list(possible_duplicates(sched, d)[:3])
            if dups:
                if held is not None:
                    held.append((sched, d, dups))
                return None
        Expense.objects.create(
            date=eff, recurring_due_date=d,
            sabbath_week=sabbath_week_of(eff), department=sched.department,
            description=sched.description, amount=sched.amount, category=sched.category,
            # Taken from the schedule rather than hardcoded: a monthly
            # instalment on a capital purchase is scheduled but is not a
            # recurrent cost, and calling it one misstates the analysis.
            expenditure_type=(sched.expenditure_type
                              or Expense.ExpenditureType.RECURRENT),
            claimant=sched.claimant, method=sched.method, status=status,
            # The supplier, and the rest of what a treasurer would have
            # typed. Without these the generated row arrives incomplete and
            # has to be edited by hand, which is what scheduling was for.
            vendor=sched.vendor,
            payee=(sched.payee or (sched.vendor.name if sched.vendor else ""))[:160],
            voucher_no=sched.voucher_no,
            paid_from_petty_cash=sched.paid_from_petty_cash,
            budget_line=sched.budget_line,
            recorded_by=actor, recurring=sched,
            approved_by=approver,
            # A petty-cash row is paid on the day the instalment falls due,
            # which is the day the cash left the tin — the same pairing of
            # status and paid_date `services.expenses.record` writes.
            paid_date=(eff if is_paid else None))
        return True

    for d in due_dates(sched, upto):
        a = adj.get(d)
        if a and a.kind == RecurringAdjustment.Kind.SKIP:
            # Skipped on purpose: nothing to pay for this period.
            if not hit_locked_gap:
                new_last = d if (new_last is None or d > new_last) else new_last
            continue
        eff = effective_date(d, adj)
        if eff > upto:
            # Moved later: not due yet. Stop here so it is picked up when its
            # new date arrives.
            hit_locked_gap = True
            continue
        if period_locked(eff):
            # Do not advance last_generated past a locked period — leave this and
            # all later dates pending so they regenerate once the period unlocks.
            hit_locked_gap = True
            continue
        made = _make(d, eff)
        if made is None:
            # Held back as a possible duplicate. Leave it, and everything after
            # it, due — the same rule as a locked period.
            hit_locked_gap = True
            continue
        if made:
            n += 1
        if not hit_locked_gap:
            new_last = d if (new_last is None or d > new_last) else new_last
    # Instalments brought forward: originally due after `upto`, moved to a date
    # on or before it. They are outside the scan above, so raise them here,
    # without touching last_generated (their original dates are still ahead).
    for d, a in adj.items():
        if a.kind != RecurringAdjustment.Kind.MOVE or not a.moved_to:
            continue
        if d > upto and a.moved_to <= upto and d >= (sched.start_date or d) \
                and not (sched.end_date and d > sched.end_date) \
                and not period_locked(a.moved_to):
            if _make(d, a.moved_to):
                n += 1
    if new_last != sched.last_generated:
        sched.last_generated = new_last
        sched.save(update_fields=["last_generated"])
    return n


def generate_due(upto=None, user=None, held=None):
    """Generate outstanding entries for every active schedule. Returns total count.
    Instalments held back as possible duplicates are appended to `held`."""
    upto = upto or dt.date.today()
    total = 0
    for sched in RecurringExpense.objects.filter(active=True):
        total += generate_schedule(sched, upto, user, held=held)
    return total


def next_due(sched, after=None):
    """The next date this schedule falls due on or after `after` (for display),
    after any moved or skipped instalment."""
    after = after or dt.date.today()
    horizon = after + dt.timedelta(days=370)
    adj = adjustments(sched)
    # Peek from the schedule's own start. Starting the peek at `after` instead
    # moved the anchor month of a quarterly or yearly schedule to whatever
    # month it happened to be, so "Next due" named a month it never falls in.
    dates = sorted(effective_date(d, adj) for d in due_dates(_peek(sched), horizon)
                   if not (d in adj and adj[d].kind == RecurringAdjustment.Kind.SKIP))
    dates = [d for d in dates if d >= after]
    return dates[0] if dates else None


def upcoming_instalments(sched, count=3, after=None):
    """The next few unsettled instalments for a schedule, soonest first, by
    their original due dates (the key a payment records).

    "Unsettled" means no expense yet carries that `recurring_due_date` — so an
    instalment already paid early drops out of the list and cannot be paid
    twice — and it has not been skipped. Ordered by when each actually falls
    due, after any move.
    """
    return [p["key"] for p in plan(sched, count, after)]


def plan(sched, count=6, after=None):
    """The coming unsettled instalments as dicts: `key` (original due date),
    `date` (when it falls due now), `moved`, `reason`. Overdue ones included."""
    after = after or dt.date.today()
    horizon = after + dt.timedelta(days=400)
    settled = set(Expense.objects.filter(recurring=sched)
                  .values_list("recurring_due_date", flat=True))
    adj = adjustments(sched)
    keys = set(due_dates(_peek(sched), horizon))
    # an instalment moved forward from beyond the horizon still counts
    keys |= {d for d, a in adj.items() if a.kind == RecurringAdjustment.Kind.MOVE
             and a.moved_to and a.moved_to <= horizon and d >= sched.start_date
             and not (sched.end_date and d > sched.end_date)}
    out = []
    for d in keys:
        a = adj.get(d)
        if d in settled or (a and a.kind == RecurringAdjustment.Kind.SKIP):
            continue
        out.append({"key": d, "date": effective_date(d, adj),
                    "moved": bool(a and a.kind == RecurringAdjustment.Kind.MOVE),
                    "reason": a.reason if a else ""})
    out.sort(key=lambda p: (p["date"], p["key"]))
    return out[:count]


def skipped_instalments(sched, after=None):
    """Skipped instalments from `after` (default: 60 days ago) onward."""
    after = after or (dt.date.today() - dt.timedelta(days=60))
    return list(RecurringAdjustment.objects.filter(
        schedule=sched, kind=RecurringAdjustment.Kind.SKIP, due_date__gte=after))


def adjust_instalment(sched, due_date, *, action, moved_to=None, reason="", user=None):
    """Move an instalment to another date, skip it, or undo either.

    Refuses an instalment that is not one of the schedule's, or that has
    already been raised or paid — change that expense instead."""
    _check_instalment(sched, due_date, allow_adjusted=True)
    existing = RecurringAdjustment.objects.filter(schedule=sched, due_date=due_date).first()
    if (existing and existing.kind == RecurringAdjustment.Kind.SKIP and action != "skip"
            and sched.last_generated and sched.last_generated >= due_date):
        # Generation stepped over the skipped date and moved its cursor past
        # it. Wind the cursor back so the restored instalment is raised again;
        # later dates are re-checked too, which is harmless because generation
        # never creates an instalment that already exists.
        sched.last_generated = due_date - dt.timedelta(days=1)
        sched.save(update_fields=["last_generated"])
    if action == "restore":
        if existing:
            existing.delete()
        return None
    if action == "skip":
        kind, moved_to = RecurringAdjustment.Kind.SKIP, None
    elif action == "move":
        if not moved_to:
            raise ValueError("Choose the new date.")
        if moved_to == due_date:
            if existing:
                existing.delete()
            return None
        if period_locked(moved_to):
            raise ValueError("That date is in a closed accounting period.")
        if sched.end_date and moved_to > sched.end_date:
            raise ValueError("The new date is after the schedule ends.")
        kind = RecurringAdjustment.Kind.MOVE
    else:
        raise ValueError("Choose what to do with the instalment.")
    obj = existing or RecurringAdjustment(schedule=sched, due_date=due_date)
    obj.kind, obj.moved_to = kind, moved_to
    obj.reason = (reason or "")[:200]
    obj.created_by = user
    obj.save()
    return obj


def pay_early(sched, due_date, on=None, user=None, **kw):
    """Settle a scheduled instalment before its due date.

    Kept for its callers; `record_payment` is the general form (any payment
    date, a cheque number, the duplicate check). Returns the created Expense.
    """
    expense, _inst = record_payment(sched, due_date, on=on, user=user, **kw)
    return expense


# ---------------------------------------------------------------------------
# Paying an instalment, and not paying anybody twice
# ---------------------------------------------------------------------------
#
# A schedule already refuses to raise the same instalment twice: generation and
# `pay_early` both key on `recurring_due_date`. What it could not see was a
# payment made *outside* the schedule. The treasurer pays the caretaker by hand
# on the 28th because the office is closed on the 1st, records it on the
# ordinary expense form, and on the 1st "Generate due" raises the caretaker's
# allowance again. Nothing tied the two together, so nothing flagged it.
#
# `possible_duplicates` is that tie: an expense to the same person, for the same
# amount, near enough to the due date that it is probably the same instalment,
# and not already accounted for by any schedule. Generation holds such an
# instalment back instead of creating it, and the page asks the treasurer
# whether it is the same payment (link it) or a different one (create it).

class PossibleDuplicate(ValueError):
    """Raised when an instalment looks as if it has already been paid by hand."""

    def __init__(self, matches):
        self.matches = list(matches)
        m = self.matches[0]
        who = m.payee or m.claimant or m.description
        super().__init__(
            f"{who} already appears to have been paid {m.amount:,.2f} on "
            f"{m.date:%d %b %Y}"
            f"{' (voucher ' + m.voucher_no + ')' if m.voucher_no else ''}. "
            f"If that was this instalment, link it instead of paying again; if it "
            f"was a different payment, tick “This is a separate payment” and retry.")


# How close to the due date a hand-made payment has to be to count as the same
# instalment: half the gap between instalments, so it can never be mistaken for
# the instalment either side of it.
DUPLICATE_WINDOW_DAYS = {
    RecurringExpense.Frequency.SABBATH: 3,
    RecurringExpense.Frequency.MONTHLY: 14,
    RecurringExpense.Frequency.QUARTERLY: 45,
    RecurringExpense.Frequency.YEARLY: 180,
}


def possible_duplicates(sched, due_date):
    """Expenses recorded outside the schedule that look like this instalment.

    Same amount, paid to the same person (supplier, claimant or payee — whichever
    the schedule names; its description when it names none), within half a
    period of the due date, not rejected, not a transaction charge, and not
    already tied to any schedule's instalment.
    """
    from django.db.models import Q
    w = DUPLICATE_WINDOW_DAYS.get(sched.frequency, 14)
    due_date = effective_date(due_date, adjustments(sched))
    who = Q()
    if sched.vendor_id:
        who |= Q(vendor_id=sched.vendor_id)
    if (sched.claimant or "").strip():
        who |= Q(claimant__iexact=sched.claimant.strip())
    if (sched.payee or "").strip():
        who |= Q(payee__iexact=sched.payee.strip())
    if not who:
        who = Q(description__iexact=sched.description.strip())
    return (Expense.objects
            .filter(who, amount=sched.amount, recurring__isnull=True,
                    charge_for__isnull=True,
                    date__gte=due_date - dt.timedelta(days=w),
                    date__lte=due_date + dt.timedelta(days=w))
            .exclude(status=Expense.Status.REJECTED)
            .order_by("date", "id"))


def _peek(sched):
    """An unsaved copy of the schedule with no generation history, for listing
    every due date it has ever had."""
    return RecurringExpense(
        description=sched.description, department=sched.department,
        amount=sched.amount, frequency=sched.frequency,
        day_of_month=sched.day_of_month, start_date=sched.start_date,
        end_date=sched.end_date, last_generated=None,
        created_by_id=sched.created_by_id)


def _check_instalment(sched, due_date, allow_adjusted=False):
    if not allow_adjusted and RecurringAdjustment.objects.filter(
            schedule=sched, due_date=due_date,
            kind=RecurringAdjustment.Kind.SKIP).exists():
        raise ValueError("That instalment was skipped. Undo the skip to pay it.")
    if sched.end_date and due_date > sched.end_date:
        raise ValueError("That instalment falls after the schedule ends.")
    if due_date not in due_dates(_peek(sched), due_date):
        raise ValueError("That date is not one of this schedule's due dates.")
    if Expense.objects.filter(recurring=sched, recurring_due_date=due_date).exists():
        raise ValueError("That instalment has already been recorded.")


def link_existing(sched, due_date, expense):
    """Record that an expense entered by hand *is* this instalment.

    The expense keeps its own date, amount and status — only the instalment it
    settles is written onto it — so the schedule stops offering that period.
    """
    _check_instalment(sched, due_date)
    if expense.recurring_id:
        raise ValueError("That expense already belongs to a schedule.")
    if expense.status == Expense.Status.REJECTED:
        raise ValueError("That expense was rejected, so it paid nothing.")
    expense.recurring = sched
    expense.recurring_due_date = due_date
    expense.save(update_fields=["recurring", "recurring_due_date"])
    return expense


def duplicate_instrument_number(method, number, bank_account=None, exclude_pk=None):
    """A live payment instrument of the same method, on the same bank account,
    already carrying this number (leading zeros ignored) — or None.

    The same test the payments register applies, so a cheque number written
    from the recurring page cannot be one already on the register.
    """
    from cashbook.models import PaymentInstrument, default_bank_account
    num = (number or "").strip()
    if not num or method == PaymentInstrument.Method.CASH:
        return None
    bare = num.lstrip("0") or "0"
    bank = bank_account or default_bank_account()
    cands = (PaymentInstrument.objects
             .filter(method=method, bank_account=bank,
                     instrument_number__iendswith=bare)
             .exclude(status__in=PaymentInstrument.TERMINAL_STATES))
    if exclude_pk:
        cands = cands.exclude(pk=exclude_pk)
    for c in cands:
        if (c.instrument_number.strip().lstrip("0") or "0").upper() == bare.upper():
            return c
    return None


# Expense.Method -> PaymentInstrument.Method. Cash in hand has no instrument.
_INSTRUMENT_METHOD = {"CHEQUE": "CHEQUE", "BANK": "EFT", "MPESA": "MPESA"}


def _validate_reference(method, reference, bank_account):
    reference = (reference or "").strip()[:40]
    if method == Expense.Method.CHEQUE and not reference:
        raise ValueError("Enter the cheque number. A cheque payment cannot be "
                         "recorded without it.")
    inst_method = _INSTRUMENT_METHOD.get(method)
    if inst_method and reference:
        clash = duplicate_instrument_number(inst_method, reference, bank_account)
        if clash:
            raise ValueError(
                f"{clash.get_method_display()} number {reference} is already on "
                f"the payments register"
                f"{' (' + clash.payee + ', ' + format(clash.amount, ',.2f') + ')' if clash.payee else ''}. "
                f"Check the number.")
    return reference


def _issue_instrument(expense, method, reference, on, user, bank_account):
    from cashbook.models import PaymentInstrument
    inst_method = _INSTRUMENT_METHOD.get(method)
    if not inst_method or expense.paid_from_petty_cash:
        return None
    # A transfer or M-Pesa payment with no reference is still a payment: it is
    # recorded with a blank number (as the expense form does), so the
    # instalment stops showing as unpaid and cannot be paid a second time.
    live = expense.status in (Expense.Status.APPROVED, Expense.Status.PAID)
    inst = PaymentInstrument(
        method=inst_method, instrument_number=reference,
        payee=(expense.payee or expense.claimant or expense.department.name)[:160],
        amount=expense.amount,
        date_issued=on if live else None,
        # An expense still awaiting approval cannot have a payment issued
        # against it: the number is kept on a draft, which a treasurer issues
        # from the payments register once the expense is approved.
        status=(PaymentInstrument.Status.ISSUED if live
                else PaymentInstrument.Status.DRAFT),
        source_kind=PaymentInstrument.SourceKind.EXPENSE,
        expense=expense, recorded_by=user, bank_account=bank_account)
    inst.save()
    return inst


def record_payment(sched, due_date, *, on=None, user=None, method=None,
                   reference="", bank_account=None, allow_duplicate=False):
    """Pay one instalment of a schedule now — early, on the day, or late.

    Two dates are involved and they mean different things:

      * `date` is when the money leaves. Fund balances are kept on a cash basis,
        so this has to be the real payment date.
      * `recurring_due_date` is the instalment being settled. It keeps the
        schedule's own accounting straight and stops the double charge.

    A cheque payment must carry its number, and the number must not already be
    on the payments register. Unless `allow_duplicate`, an instalment that looks
    as if it was already paid by hand raises `PossibleDuplicate`.

    Returns ``(expense, instrument_or_None)``.
    """
    from django.db import transaction
    on = on or dt.date.today()
    if on > dt.date.today():
        raise ValueError("The payment date cannot be in the future.")
    _check_instalment(sched, due_date)
    if period_locked(on):
        raise ValueError("That accounting period is closed.")
    petty = sched.paid_from_petty_cash
    method = Expense.Method.CASH if petty else (method or sched.method)
    if method not in Expense.Method.values:
        raise ValueError("Choose how it was paid.")
    reference = "" if petty else _validate_reference(method, reference, bank_account)
    if not allow_duplicate:
        dups = possible_duplicates(sched, due_date)
        if dups.exists():
            raise PossibleDuplicate(dups)

    cfg = SiteConfig.get()
    threshold = cfg.dual_approval_threshold or 0
    high_value = threshold and sched.amount >= threshold
    # Paying early does not lower the bar for approval: an amount that needs
    # sign-off on its due date still needs it a fortnight sooner.
    auto = (not cfg.require_expense_approval) and not high_value
    status, approver, is_paid = new_expense_status(
        paid_from_petty_cash=petty, auto_approve=auto, user=sched.created_by)
    # A treasurer writing the cheque is approving the payment, as on the
    # expense form, where issuing a payment at entry approves it too.
    # Not for a high-value amount: that needs two treasurers' approval, which
    # one treasurer writing a cheque cannot stand in for.
    if status == Expense.Status.PENDING and reference and user is not None \
            and not high_value:
        from core.roles import is_treasurer
        if is_treasurer(user):
            status, approver = Expense.Status.APPROVED, user
    # Cash handed over now is paid now.
    if status == Expense.Status.APPROVED and method == Expense.Method.CASH:
        status, is_paid = Expense.Status.PAID, True
    actor = user or sched.created_by
    with transaction.atomic():
        expense = Expense.objects.create(
            date=on, recurring_due_date=due_date, sabbath_week=sabbath_week_of(on),
            department=sched.department, description=sched.description,
            amount=sched.amount, category=sched.category,
            expenditure_type=(sched.expenditure_type
                              or Expense.ExpenditureType.RECURRENT),
            claimant=sched.claimant, method=method, status=status,
            vendor=sched.vendor,
            payee=(sched.payee or (sched.vendor.name if sched.vendor else ""))[:160],
            voucher_no=sched.voucher_no,
            paid_from_petty_cash=petty,
            budget_line=sched.budget_line,
            recorded_by=actor, recurring=sched,
            approved_by=approver,
            # `on`, not the due date: paid_date records when the money moved.
            paid_date=(on if is_paid else None))
        inst = _issue_instrument(expense, method, reference, on, actor, bank_account)
    return expense, inst


def pay_instalment(expense, *, method=None, reference="", on=None, user=None,
                   bank_account=None):
    """Pay an instalment the schedule has already raised.

    "Generate due" creates the expense; the money still has to go out. A cash
    payment marks it paid; a cheque, transfer or M-Pesa payment issues the
    instrument on the payments register — and a cheque needs its number.
    Refuses an expense that is not approved yet, or that already has a live
    payment against it, so the same instalment is never paid twice.
    """
    from cashbook.models import PaymentInstrument
    from django.db import transaction
    on = on or dt.date.today()
    if on > dt.date.today():
        raise ValueError("The payment date cannot be in the future.")
    if expense.status == Expense.Status.PAID:
        raise ValueError("That instalment is already paid.")
    if expense.status != Expense.Status.APPROVED:
        raise ValueError("That instalment has not been approved yet — approve it "
                         "before paying it.")
    # The same control as "Mark paid" on the expense: a high-value expense
    # needs two different treasurers' approval before any money goes out.
    threshold = SiteConfig.get().dual_approval_threshold or 0
    if threshold and expense.amount >= threshold and not (
            expense.approved_by_id and expense.second_approved_by_id):
        raise ValueError(
            f"Payments of {threshold:,.2f} or more need two treasurers' approval "
            f"before they are paid. Have a second treasurer co-approve it first.")
    live = PaymentInstrument.live_for_expense(expense).first()
    if live:
        raise ValueError(
            f"That instalment is already being paid by {live.get_method_display()} "
            f"{live.instrument_number or '#' + str(live.pk)} "
            f"({live.get_status_display().lower()}).")
    if period_locked(on):
        raise ValueError("That accounting period is closed.")
    method = Expense.Method.CASH if expense.paid_from_petty_cash else (
        method or expense.method)
    if method not in Expense.Method.values:
        raise ValueError("Choose how it was paid.")
    reference = _validate_reference(method, reference, bank_account)
    with transaction.atomic():
        fields = ["method"]
        expense.method = method
        if method == Expense.Method.CASH:
            expense.status = Expense.Status.PAID
            expense.paid_date = on
            fields += ["status", "paid_date"]
        expense.save(update_fields=fields)
        inst = _issue_instrument(expense, method, reference, on, user, bank_account)
    return inst


def awaiting_payment(sched):
    """Instalments this schedule raised that no money has gone out for yet:
    pending approval, or approved with no live payment instrument (cash ones
    not marked paid). Oldest first."""
    from cashbook.models import PaymentInstrument
    rows = (Expense.objects.filter(recurring=sched,
                                   status__in=[Expense.Status.PENDING,
                                               Expense.Status.APPROVED])
            .exclude(paid_from_petty_cash=True)
            .order_by("recurring_due_date", "date"))
    out = []
    for e in rows:
        if e.status == Expense.Status.APPROVED and e.method != Expense.Method.CASH \
                and e.bank_transaction_id:
            continue
        if PaymentInstrument.live_for_expense(e).exists():
            continue
        out.append(e)
    return out
