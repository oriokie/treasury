"""What was spent, net of refunds: the one place reports get it from.

A refund (``cashbook.ExpenseRefund``) is money that came back on an expense.
It is a contra to that expense, dated when the money returned, so a figure for
"spent in March" is the expenses approved or paid in March less the refunds
received in March, whichever month the original expense was in. The general
ledger and the fund balances work that way; every report figure that sums
expenses has to as well, or it will not agree with them.

Each function takes ``where``, a Q written against ``Expense``. The same
condition picks the refunds, through the expense each one belongs to, so a
caller cannot narrow one side and forget the other.
"""
from decimal import Decimal

from django.db.models import Q, Sum
from django.db.models.functions import ExtractMonth, ExtractYear

from cashbook.models import Expense, ExpenseRefund

COUNTED = (Expense.Status.APPROVED, Expense.Status.PAID)

#: Church expenditure: leaves out liability settlements (remittances to the
#: field, loan repayments), which pay off a debt rather than spend anything.
NOT_LIABILITY = ~Q(doc_class=Expense.DocClass.LIABILITY)
CAPITAL = NOT_LIABILITY & Q(expenditure_type=Expense.ExpenditureType.CAPITAL)
RECURRENT = NOT_LIABILITY & ~Q(expenditure_type=Expense.ExpenditureType.CAPITAL)
REMITTANCE = Q(category=Expense.Category.REMITTANCE)


def through_expense(q):
    """The condition ``q`` on an expense, restated for its refunds."""
    out = Q()
    out.connector, out.negated = q.connector, q.negated
    out.children = [through_expense(c) if isinstance(c, Q)
                    else (f"expense__{c[0]}", c[1]) for c in q.children]
    return out


def _dated(start, end):
    q = Q()
    if start:
        q &= Q(date__gte=start)
    if end:
        q &= Q(date__lte=end)
    return q


def expenses(where=Q(), start=None, end=None):
    """The approved or paid expenses behind a figure."""
    from reports.services import asat
    return asat.expenses().filter(_dated(start, end), where, status__in=COUNTED)


def refunds(where=Q(), start=None, end=None):
    """The refunds behind the same figure, by the date the money came back."""
    from reports.services import asat
    return asat.base(ExpenseRefund).filter(
        _dated(start, end), through_expense(where), expense__status__in=COUNTED)


def total(where=Q(), start=None, end=None):
    """Spent less refunded."""
    spent = expenses(where, start, end).aggregate(t=Sum("amount"))["t"] or Decimal(0)
    back = refunds(where, start, end).aggregate(t=Sum("amount"))["t"] or Decimal(0)
    return spent - back


def _net(spent, back):
    """{key: spent - refunded} from two grouped querysets of (key, amount)."""
    out = {}
    for key, amount in spent:
        out[key] = out.get(key, Decimal(0)) + (amount or Decimal(0))
    for key, amount in back:
        out[key] = out.get(key, Decimal(0)) - (amount or Decimal(0))
    return {k: v for k, v in out.items() if v}


def by(field, where=Q(), start=None, end=None):
    """{value of ``field``: net spend}, leaving out anything that nets to nil.

    A value can be negative: a refund received in this period for something
    bought in an earlier one."""
    return _net(
        expenses(where, start, end).order_by().values_list(field)
        .annotate(t=Sum("amount")),
        refunds(where, start, end).order_by().values_list(f"expense__{field}")
        .annotate(t=Sum("amount")))


def ranked(field, where=Q(), start=None, end=None):
    """``by`` as (value, net spend) pairs, largest first."""
    return sorted(by(field, where, start, end).items(), key=lambda kv: -kv[1])


def by_month(where=Q(), start=None, end=None):
    """{(year, month): net spend}."""
    def grouped(qs):
        return (((r["y"], r["m"]), r["t"]) for r in
                qs.order_by().annotate(y=ExtractYear("date"), m=ExtractMonth("date"))
                .values("y", "m").annotate(t=Sum("amount")))
    return _net(grouped(expenses(where, start, end)),
                grouped(refunds(where, start, end)))


def by_year(where=Q(), start=None, end=None):
    """{year: net spend}."""
    out = {}
    for (year, _), amount in by_month(where, start, end).items():
        out[year] = out.get(year, Decimal(0)) + amount
    return out
