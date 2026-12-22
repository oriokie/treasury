"""Budget items for a fund and year, with what has been spent against each.

ONE definition of "spent against this budget item" and therefore of what is
left on it. Two screens ask that question — the fund's Budget & goals page
(`FundBudgetView`) and the expense form's Budget item picker
(`BudgetItemsJSONView`) — and the second used to answer only half of it: it
returned each item's budgeted amount and nothing about the spend, so a
treasurer choosing "Catering — 30,000" had no way to see that 28,000 of it
was already committed.

Keeping the arithmetic here rather than in either view is the standing lesson
of this codebase: a rule implemented twice drifts, and the copy nobody tested
is the one that is wrong (#137b).
"""
import datetime as dt
from decimal import Decimal

from django.db.models import Q

# "Spent" is reports.services.spend: approved and paid expenses less refunds.
# PENDING deliberately does NOT count: an unapproved claim has not committed the
# budget, and the fund-balance basis (reports.services.balances.fund_balance_parts)
# draws the line in the same place, so the two figures on the expense form agree
# about what "spent" means.


def budget_item_rows(dept, year):
    """[{line, budget, spent, remaining, pct}] for one fund and year, ordered
    by name. `remaining` may be negative — an item can be overspent, and
    hiding that would defeat the point of showing it."""
    from cashbook.models import BudgetLine
    from reports.services import spend as net_spend

    lines = list(BudgetLine.objects
                 .filter(department_id=getattr(dept, "pk", dept), year=year)
                 .order_by("name"))
    if not lines:
        return []
    # net of refunds: money returned on an item can be spent on it again
    spend = net_spend.by("budget_line", Q(budget_line__in=lines))
    rows = []
    for b in lines:
        spent = spend.get(b.id) or Decimal(0)
        rows.append({
            "line": b,
            "budget": b.amount,
            "spent": spent,
            "remaining": b.amount - spent,
            # capped for a progress bar; 999 rather than unbounded so a wildly
            # overspent item can't stretch a layout
            "pct": int(min(spent / b.amount * 100, 999)) if b.amount else 0,
        })
    return rows


def untagged_spend(dept, year):
    """Spend on this fund in `year` tagged to no budget item, so a budget page
    never implies the item list accounts for everything."""
    from reports.services import spend as net_spend
    return net_spend.total(
        Q(department_id=getattr(dept, "pk", dept), budget_line__isnull=True),
        dt.date(year, 1, 1), dt.date(year, 12, 31))
