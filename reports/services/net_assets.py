"""Statement of Changes in Net Assets: how each class of net assets moved
over a period: opening + surplus/(deficit) +/- capital reclassification +/-
transfers = closing, for general (unallocated) funds, designated development
funds and property. Shared by the legacy page (/reports/changes-in-net-assets/)
and the report registry (``changes_net_assets_v2``); moved here verbatim from
ChangesInNetAssetsView."""
import datetime as _dt
from decimal import Decimal

from django.db.models import Q

from cashbook.models import Expense
from reports.services import balances


def changes_in_net_assets(start, end):
    s, e = start, end
    rows = balances.department_summary(s, e)
    local = [r for r in rows if not r["is_trust"]]

    def is_alloc(r):
        return r["department"].category == "DEVELOPMENT"

    eff = Q(status__in=[Expense.Status.APPROVED, Expense.Status.PAID],
            date__gte=s, date__lte=e)

    def cap_for(alloc):
        qs = (Expense.objects.filter(eff, expenditure_type=Expense.ExpenditureType.CAPITAL,
              department__fund_type="LOCAL").exclude(doc_class=Expense.DocClass.LIABILITY))
        tot = Decimal(0)
        for x in qs.select_related("department"):
            if (x.department.category == "DEVELOPMENT") == alloc:
                tot += x.amount
        return tot

    def col(alloc):
        sub = [r for r in local if is_alloc(r) == alloc]
        opening = sum((r["opening"] for r in sub), Decimal(0))
        receipts = sum((r["receipts"] for r in sub), Decimal(0))
        expenses = sum((r["expenses"] for r in sub), Decimal(0))
        transfers = sum((r["net_transfer"] for r in sub), Decimal(0))
        closing = sum((r["closing"] for r in sub), Decimal(0))
        capital = cap_for(alloc)
        op_surplus = receipts - (expenses - capital)   # surplus before capital
        return {"opening": opening, "op_surplus": op_surplus, "capital": capital,
                "transfers": transfers, "closing": closing}

    un, al = col(False), col(True)
    cap_total = un["capital"] + al["capital"]
    day_before = s - _dt.timedelta(days=1)
    from core.metrics import metrics as _m
    # For a period that has not finished, every as-at asset figure is stated
    # at today, not at the period end — otherwise closing net book value
    # would carry a full year of depreciation while the income and
    # expenditure beside it show only what has actually happened.
    as_at = min(e, _dt.date.today())
    nbv_open = _m.net_book_value(day_before)
    nbv_close = _m.net_book_value(as_at)
    # Depreciation is a posted figure now, so read it rather than deriving it.
    # It used to be the balancing number (closing NBV less opening less
    # additions), which silently swept up disposals AND donated assets — a
    # donation raised NBV and so read as negative depreciation.
    # depreciation is only charged up to today: for a period that has not
    # finished, projecting the remaining months would overstate it against
    # the income and expenditure beside it, which are actuals
    donated = _m.donated_assets(s, as_at)
    # what actually joined the register — capital spending still held as work
    # in progress has not, so it is not an addition
    additions = _m.asset_additions_at_cost(s, as_at)
    # the charge runs from the opening position (the day before the period),
    # because that is the date the opening net book value is stated at
    depr = _m.depreciation_expense(day_before, as_at) if as_at >= s else Decimal(0)
    disposals = _m.disposed_carrying_value(s, as_at)
    # every line is now a real figure, so the movement is a genuine check
    # rather than one line absorbing whatever is left over
    unexplained = nbv_open + additions - depr - disposals - nbv_close
    prop = {"opening": nbv_open, "additions": additions, "capital": cap_total,
            "donated": donated, "depr": depr, "disposals": disposals,
            # deductions, negative so money_acct brackets them in the house style
            "depr_charge": -depr, "disposals_out": -disposals,
            "unexplained": unexplained, "closing": nbv_close}

    t_open = un["opening"] + al["opening"] + nbv_open
    t_opsurplus = un["op_surplus"] + al["op_surplus"]
    t_transfers = un["transfers"] + al["transfers"]
    t_close = un["closing"] + al["closing"] + nbv_close
    return {"un": un, "al": al, "prop": prop, "cap_total": cap_total,
            "donated": donated, "disposals": disposals, "depr": depr,
            "nbv_open": nbv_open, "nbv_close": nbv_close,
            "t_open": t_open, "t_opsurplus": t_opsurplus,
            "t_transfers": t_transfers, "t_close": t_close}
