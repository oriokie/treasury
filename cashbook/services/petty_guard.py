"""Settings → Approvals → "Block petty cash disbursements that exceed the float
on hand" (``SiteConfig.enforce_petty_float``, on by default).

Advances, top-ups and float-to-bank deposits have always been checked against
the float. An ordinary expense ticked "paid from petty cash" never was, and the
setting was read nowhere (recommendation #139). This is the one check every
petty-cash expense path calls: the expense form, its edit, approval, the batch
screen, the spreadsheet import and paying a bill from the tin.

Call it inside ``services.locks.petty_float_lock()`` so two people cannot both
spend the same notes.
"""
from decimal import Decimal

from django.utils import timezone

ZERO = Decimal("0")


def enabled(cfg=None):
    from core.models import SiteConfig
    cfg = cfg or SiteConfig.get()
    return bool(cfg.enforce_petty_float)


def shortfall(entries, *, exclude_ids=(), cfg=None):
    """The sentence refusing these petty-cash outflows, or None if the float
    covers them (or the setting is off).

    ``entries`` is ``[(date, amount), ...]``, charges included. The float is
    checked on each entry's date and on today, so a back-dated payment cannot
    leave today's tin below zero. ``exclude_ids`` are expenses being edited:
    their current draw on the float is given back before the check."""
    from cashbook.models import Expense
    from cashbook.services.treasury_position import petty_balance_asof
    entries = [(d, Decimal(str(a or 0))) for d, a in entries if d and a]
    entries = [(d, a) for d, a in entries if a > 0]
    if not entries or not enabled(cfg):
        return None
    # Every entry's own date, and today whatever the entries' dates are: a mix
    # of back-dated and future-dated rows must not skip today's tin.
    days = sorted({d for d, _ in entries} | {timezone.localdate()})
    given_back = list(Expense.objects.filter(
        pk__in=list(exclude_ids), paid_from_petty_cash=True,
        status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
        .values_list("date", "amount")) if exclude_ids else []
    for day in days:
        held = petty_balance_asof(day)          # with the edited expenses still in it
        avail = held + sum((a for d, a in given_back if d <= day), ZERO)
        need = sum((a for d, a in entries if d <= day), ZERO)
        after = avail - need
        # Refuse only a write that leaves the tin short AND worse off than it is
        # now, so an edit to a record from before the float was short (a
        # description, a category) still saves, as overdrawn() allows.
        if after < 0 and after < held:
            return (f"The petty-cash float holds only KSh {avail:,.2f} on {day:%d %b %Y}, "
                    f"not enough for KSh {need:,.2f} paid from petty cash. Top up the "
                    f"float first, or untick “paid from petty cash”. (This check is "
                    f"Settings → Approvals → block petty cash disbursements that exceed "
                    f"the float.)")
    return None


def expense_entries(exp, charge=None):
    """The outflows one expense (and its charge) takes from the tin."""
    total = Decimal(str(exp.amount or 0)) + Decimal(str(charge or 0))
    return [(exp.date, total)] if exp.paid_from_petty_cash else []


def snapshot(dates):
    """Float balances on these dates (and today), before a write."""
    from cashbook.services.treasury_position import petty_balance_asof
    dates = {d for d in dates if d}
    if not dates:
        return {}
    days = dates | {timezone.localdate()}
    return {d: petty_balance_asof(d) for d in days}


def overdrawn(before, cfg=None):
    """After a write: the sentence refusing it if it took the float below zero
    on any day in ``before`` (from ``snapshot``), else None. A day that was
    already below zero only refuses if the write took it further down."""
    from cashbook.services.treasury_position import petty_balance_asof
    if not before or not enabled(cfg):
        return None
    for day in sorted(before):
        after = petty_balance_asof(day)
        if after < 0 and after < before[day]:
            return (f"the petty-cash float would be KSh {-after:,.2f} short on "
                    f"{day:%d %b %Y} (it holds KSh {max(before[day], ZERO):,.2f}). Top up "
                    f"the float first, or untick “paid from petty cash”. (Settings → "
                    f"Approvals → block petty cash disbursements that exceed the float.)")
    return None
