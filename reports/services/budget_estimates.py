"""Estimates for next year's budget, worked out from this year.

For each fund that has its own budget (main funds; sub-accounts and funds set
to "Budget under" another are counted in that fund) it puts side by side:

* last year's actual income and expenses,
* this year's budget, and what has actually come in and gone out so far,
* the **expected outturn** for this year: actual to date plus the plan for the
  rest of the year (for a fund with no plan, the actual to date scaled up to a
  full year),
* a **suggested estimate** for next year (the expected outturn, rounded to the
  nearest 1,000), next year's expected brought-forward balance, and whatever
  next year's budget already holds.

The suggestion is a starting point for the committee, not a forecast model:
every figure behind it is on the page.
"""
import calendar
import datetime as dt
from decimal import ROUND_HALF_UP, Decimal

from departments.models import Budget, BudgetYear, lcb_fund_ids

from .budget_plan import _sort_key, _top_map, _z12, actuals_by_home, fund_plan

ZERO = Decimal(0)
ROUND_TO = Decimal(1000)


def round_estimate(v):
    """Nearest 1,000 (half up); small non-zero figures stay as they are."""
    v = Decimal(v or 0)
    if abs(v) < ROUND_TO:
        return v.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return ((v / ROUND_TO).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) * ROUND_TO


def _rest_of_year_weights(as_at):
    """Twelve weights: 0 for months fully past, the share of the month still
    to come for ``as_at``'s month, 1 for months after it."""
    w = [ZERO] * 12
    m = as_at.month
    days = calendar.monthrange(as_at.year, m)[1]
    w[m - 1] = Decimal(days - as_at.day) / Decimal(days)
    for i in range(m, 12):
        w[i] = Decimal(1)
    return w


def _pct_change(new, old):
    return ((Decimal(new) - Decimal(old)) / Decimal(old) * 100) if old else None


def budget_estimates(year, as_at=None):
    """Next year's (``year + 1``) estimates from ``year``, as at ``as_at``."""
    today = dt.date.today()
    if as_at is None:
        as_at = min(today, dt.date(year, 12, 31))
    as_at = max(min(as_at, dt.date(year, 12, 31)), dt.date(year, 1, 1))
    start = dt.date(year, 1, 1)
    full_year = as_at == dt.date(year, 12, 31)
    days_in_year = (dt.date(year, 12, 31) - start).days + 1
    elapsed = Decimal((as_at - start).days + 1) / Decimal(days_in_year)
    weights = _rest_of_year_weights(as_at)

    top = _top_map()
    plan = {r["dept"].id: r for r in fund_plan(year)["rows"]}
    nxt = {r["dept"].id: r for r in fund_plan(year + 1, with_bf=False, sort=False)["rows"]}
    act = actuals_by_home(start, as_at, top)
    prev = actuals_by_home(dt.date(year - 1, 1, 1), dt.date(year - 1, 12, 31), top)

    rows = []
    for did in list(dict.fromkeys(list(plan) + list(act))):
        p, a, pv, n = plan.get(did), act.get(did), prev.get(did), nxt.get(did)
        dept = p["dept"] if p else a["department"]
        inc_m = p["income"] if p else _z12()
        exp_m = p["expense"] if p else _z12()
        b_inc, b_exp = sum(inc_m, ZERO), sum(exp_m, ZERO)
        a_inc = a["receipts"] if a else ZERO
        a_exp = a["expenses"] if a else ZERO
        transfers = (a["transfers_in"] - a["transfers_out"]) if a else ZERO
        opening = a["opening"] if a else (p["bf"] if p else ZERO)
        rest_inc = sum((v * w for v, w in zip(inc_m, weights)), ZERO)
        rest_exp = sum((v * w for v, w in zip(exp_m, weights)), ZERO)
        if full_year:
            o_inc, o_exp = a_inc, a_exp
            basis = "actual"
        elif p and (b_inc or b_exp):
            o_inc, o_exp = a_inc + rest_inc, a_exp + rest_exp
            basis = "plan"
        else:
            o_inc = a_inc / elapsed if elapsed else a_inc
            o_exp = a_exp / elapsed if elapsed else a_exp
            basis = "pace"
        o_inc, o_exp = o_inc.quantize(Decimal("1")), o_exp.quantize(Decimal("1"))
        bf_next = opening + o_inc - o_exp + transfers
        s_inc, s_exp = round_estimate(o_inc), round_estimate(o_exp)
        pv_inc = pv["receipts"] if pv else ZERO
        pv_exp = pv["expenses"] if pv else ZERO
        if not any((b_inc, b_exp, a_inc, a_exp, pv_inc, pv_exp, opening)):
            continue
        rows.append({
            "dept": dept, "is_trust": dept.is_trust, "basis": basis,
            "prev_income": pv_inc, "prev_expense": pv_exp,
            "budget_income": b_inc, "budget_expense": b_exp,
            "actual_income": a_inc, "actual_expense": a_exp,
            "outturn_income": o_inc, "outturn_expense": o_exp,
            "opening": opening, "transfers": transfers, "bf_next": bf_next,
            "suggest_income": s_inc, "suggest_expense": s_exp,
            "suggest_balance": bf_next + s_inc - s_exp,
            "next_income": n["income_total"] if n else ZERO,
            "next_expense": n["expense_total"] if n else ZERO,
            "has_next": bool(n and n["has_budget"]),
            "income_vs_budget": _pct_change(o_inc, b_inc),
            "expense_vs_budget": _pct_change(o_exp, b_exp),
            "income_lines": p["income_lines"] if p else [],
            "expense_lines": p["expense_lines"] if p else [],
            "flags": _flags(b_inc, b_exp, o_inc, o_exp, bf_next, s_inc, s_exp),
        })
    rows.sort(key=_sort_key(lcb_fund_ids()))

    keys = ("prev_income", "prev_expense", "budget_income", "budget_expense",
            "actual_income", "actual_expense", "outturn_income", "outturn_expense",
            "opening", "transfers", "bf_next", "suggest_income", "suggest_expense",
            "suggest_balance", "next_income", "next_expense")
    totals = {k: sum((r[k] for r in rows), ZERO) for k in keys}
    nby = BudgetYear.objects.filter(year=year + 1).first()
    return {
        "year": year, "next_year": year + 1, "as_at": as_at, "full_year": full_year,
        "elapsed_pct": (elapsed * 100).quantize(Decimal("1")),
        "rows": rows, "totals": totals,
        "next_budget_year": nby,
        "next_approved": bool(nby and nby.is_approved),
        "funds_without_next": [r["dept"] for r in rows
                               if not r["has_next"] and (r["budget_income"] or r["budget_expense"])],
        "any_next": any(r["has_next"] for r in rows),
    }


def _flags(b_inc, b_exp, o_inc, o_exp, bf_next, s_inc, s_exp):
    out = []
    if b_exp and o_exp > b_exp * Decimal("1.10"):
        out.append("Spending is heading more than 10% over this year's budget")
    if b_inc and o_inc < b_inc * Decimal("0.90"):
        out.append("Income is heading more than 10% below this year's budget")
    if b_inc and o_inc > b_inc * Decimal("1.10"):
        out.append("Income is heading more than 10% above this year's budget")
    if bf_next < 0:
        out.append("Expected to start next year below zero")
    if bf_next + s_inc - s_exp < 0:
        out.append("At these estimates it would close next year below zero")
    return out


def start_next_year(year, user=None):
    """Copy ``year``'s lines into ``year + 1`` for every main fund that has no
    lines there yet. Lines planned on a sub-account or a fund budgeted under
    the main fund are counted with it and copied onto the main fund. Months
    are kept; amounts are this year's (the committee adjusts them). Returns
    (funds_started, lines_copied)."""
    from collections import defaultdict
    from departments.models import (BudgetIncomeLine, BudgetLine, Department,
                                    budget_owner_map)
    owner = budget_owner_map()
    started = set()
    for b in Budget.objects.filter(year=year + 1).prefetch_related("lines", "income_lines"):
        if b.lines.all() or b.income_lines.all():
            started.add(owner.get(b.department_id, b.department_id))
    groups = defaultdict(list)
    for b in (Budget.objects.filter(year=year).select_related("department")
              .prefetch_related("lines", "income_lines")):
        groups[owner.get(b.department_id, b.department_id)].append(b)
    funds = lines = 0
    for home_id, budgets in groups.items():
        src_lines = [ln for b in budgets for ln in b.lines.all()]
        src_inc = [ln for b in budgets for ln in b.income_lines.all()]
        if home_id in started or not (src_lines or src_inc):
            continue
        nb, _ = Budget.objects.get_or_create(year=year + 1,
                                             department=Department.objects.get(pk=home_id))
        for ln in src_lines:
            BudgetLine.objects.create(budget=nb, name=ln.name, category=ln.category,
                                      amount=ln.amount, source_fund=ln.source_fund,
                                      quarter=ln.quarter, monthly=list(ln.monthly or []))
        for ln in src_inc:
            BudgetIncomeLine.objects.create(budget=nb, name=ln.name, amount=ln.amount,
                                            note=ln.note, monthly=list(ln.monthly or []))
        nb.amount = sum((ln.amount for ln in src_lines), ZERO)
        nb.note = nb.note or f"Started from {year}"
        nb.save(update_fields=["amount", "note"])
        funds += 1
        lines += len(src_lines) + len(src_inc)
    return funds, lines
