"""The rows behind a report figure (F3).

Each figure a report prints has an entry here that returns the exact rows the
figure was summed from, using the same filters as the report, so the drill-down
total always equals the number that was clicked. ``rows()`` gives a list of
plain dicts (date, what, fund, reference, amount, url), sorted newest first;
a refund that reduced an expense figure appears as a negative row.
"""
from decimal import Decimal

from django.db.models import Q
from django.urls import reverse

from cashbook.models import Expense
from departments.models import Department

PAID = [Expense.Status.APPROVED, Expense.Status.PAID]


def _funds(fund_id, rollup):
    """[ids] for the fund, plus its direct sub-accounts when the report rolled
    them into its row (the monthly report's consolidated rows), or None."""
    if not fund_id:
        return None
    ids = [int(fund_id)]
    if rollup:
        ids += list(Department.objects.filter(parent_id=fund_id).values_list("id", flat=True))
    return ids


def _txn_rows(qs):
    out = []
    for t in qs.select_related("department", "member").order_by("-date", "-id"):
        who = t.member.name if t.member_id else (t.payer_name or "")
        out.append({"date": t.date, "what": who or (t.raw_narration or "")[:60],
                    "fund": t.department.name if t.department_id else "Unallocated",
                    "reference": t.mpesa_ref or t.bank_receipt or t.reference or "",
                    "amount": t.amount, "kind": "Receipt",
                    "url": reverse("transaction_history", args=[t.pk])})
    return out


def _exp_rows(qs, refunds=None):
    out = []
    for e in qs.select_related("department").order_by("-date", "-id"):
        out.append({"date": e.date, "what": e.claimant or e.description or e.get_category_display(),
                    "fund": e.department.name if e.department_id else "",
                    "reference": e.voucher_no or "", "amount": e.amount, "kind": "Expense",
                    "url": reverse("expense_detail", args=[e.pk])})
    for r in (refunds if refunds is not None else []):
        out.append({"date": r.date, "what": f"Refund: {r.expense.claimant or r.expense.get_category_display()}",
                    "fund": r.expense.department.name if r.expense.department_id else "",
                    "reference": r.reference or "", "amount": -r.amount, "kind": "Refund",
                    "url": reverse("expense_detail", args=[r.expense_id])})
    out.sort(key=lambda r: (r["date"], r["amount"]), reverse=True)
    return out


def _period(f, start, end, field="date"):
    if start:
        f &= Q(**{f"{field}__gte": start})
    if end:
        f &= Q(**{f"{field}__lte": end})
    return f


# --- the monthly report (reports.services.balances.department_summary) -------

def _receipts(start, end, funds):
    from reports.services.balances import _credit_filter, _txn
    qs = _txn().filter(_credit_filter(start, end))
    # The monthly report's rows are funds, so its totals leave out credits
    # with no fund; the list behind a total must leave them out too.
    qs = qs.filter(department_id__in=funds) if funds is not None \
        else qs.filter(department__isnull=False)
    return _txn_rows(qs)


def _fund_expenses(start, end, funds, operating=False):
    from reports.services.balances import _exp, _refunds
    f = _period(Q(status__in=PAID), start, end)
    if operating:
        f &= ~Q(doc_class=Expense.DocClass.LIABILITY)
    qs = _exp().filter(f)
    rf = _refunds().filter(_period(Q(expense__status__in=PAID), start, end)) \
        .select_related("expense", "expense__department")
    if funds is not None:
        qs = qs.filter(department_id__in=funds)
        rf = rf.filter(expense__department_id__in=funds)
    else:
        qs = qs.filter(department__isnull=False)
        rf = rf.filter(expense__department__isnull=False)
    return _exp_rows(qs, list(rf))


# --- income & expenditure (reports.views.overview.IncomeExpenditureView) ------

def _ie_credits(start, end, trust):
    from giving.models import Transaction
    qs = Transaction.objects.confirmed_credits().filter(
        _period(Q(), start, end), department__is_trust=trust, excluded_from_income=False)
    return _txn_rows(qs)


def _ie_expenses(start, end, kind):
    f = _period(Q(status__in=PAID), start, end)
    qs = Expense.objects.filter(f)
    if kind == "operating":
        qs = qs.exclude(doc_class=Expense.DocClass.LIABILITY).exclude(
            expenditure_type=Expense.ExpenditureType.CAPITAL)
    elif kind == "capital":
        qs = qs.filter(expenditure_type=Expense.ExpenditureType.CAPITAL).exclude(
            doc_class=Expense.DocClass.LIABILITY)
    elif kind == "remittance":
        qs = qs.filter(category=Expense.Category.REMITTANCE)
    return _exp_rows(qs)


FIGURES = {
    "receipts": ("Receipts", lambda s, e, f: _receipts(s, e, f)),
    "expenses": ("Expenses", lambda s, e, f: _fund_expenses(s, e, f)),
    "expenses_operating": ("Operating expenses",
                           lambda s, e, f: _fund_expenses(s, e, f, operating=True)),
    "ie_income": ("Local income", lambda s, e, f: _ie_credits(s, e, False)),
    "ie_trust": ("Trust funds collected", lambda s, e, f: _ie_credits(s, e, True)),
    "ie_expense": ("Operating expenditure", lambda s, e, f: _ie_expenses(s, e, "operating")),
    "ie_capital": ("Capital additions", lambda s, e, f: _ie_expenses(s, e, "capital")),
    "ie_remittances": ("Remitted to the field",
                       lambda s, e, f: _ie_expenses(s, e, "remittance")),
}


def rows(key, start=None, end=None, fund_id=None, rollup=False):
    """(label, rows, total). Raises KeyError for an unknown figure."""
    label, build = FIGURES[key]
    out = build(start, end, _funds(fund_id, rollup))
    return label, out, sum((r["amount"] for r in out), Decimal(0))
