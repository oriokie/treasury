"""Budget vs actual: year-scoped budgets, period proration, variance.

Variance convention (treasurer-friendly):
  variance   = budget − actual     (positive = under budget / remaining;
                                     negative = overspent)
  variance % = variance / budget × 100
"""
import calendar
import datetime as dt
from decimal import Decimal

from django.db.models import Sum, Q

from departments.models import Department, Budget, BudgetLine
from cashbook.models import Expense


def budget_amount(year, dept):
    """Annual budget for a fund in a year. When the year-scoped Budget has
    breakdown lines, the budget is the sum of those lines; otherwise the Budget's
    own amount, falling back to the legacy Department.annual_budget."""
    b = Budget.objects.filter(year=year, department=dept).first()
    if b is not None:
        lines_total = b.lines_total
        if lines_total:
            return lines_total
        return b.amount or Decimal(0)
    return dept.annual_budget or Decimal(0)


def budget_amounts_bulk(year, depts):
    """Same computation as budget_amount(), for many departments at once — a
    small constant number of queries instead of one (plus a second for
    lines_total) per department. Used wherever a budget figure is needed
    alongside every fund at once (e.g. the executive overview's spend-by-fund
    breakdown), which previously queried once per distinct top-level fund.
    Returns {department_id: amount}."""
    from django.db.models import Sum
    depts = list(depts)
    dept_ids = [d.id for d in depts]
    budgets = {b.department_id: b for b in
               Budget.objects.filter(year=year, department_id__in=dept_ids)}
    budget_ids = [b.id for b in budgets.values()]
    lines_sum = {}
    if budget_ids:
        for row in (BudgetLine.objects.filter(budget_id__in=budget_ids)
                    .values("budget_id").annotate(t=Sum("amount"))):
            lines_sum[row["budget_id"]] = row["t"] or Decimal(0)
    out = {}
    for d in depts:
        b = budgets.get(d.id)
        if b is not None:
            lt = lines_sum.get(b.id, Decimal(0))
            out[d.id] = lt if lt else (b.amount or Decimal(0))
        else:
            out[d.id] = d.annual_budget or Decimal(0)
    return out


def fund_budget_position(dept, year=None, exclude_expense_id=None):
    """How much of this year's budget is left for the fund an expense is
    charged to, or None when that fund has no budget for the year.

    Budgets are set on top-level funds and spend on a sub-account counts
    against its parent, exactly as ``budget_vs_actual`` rolls it up, so a
    sub-account is answered for its parent. ``spent`` is approved or paid
    expenses (what Budget vs Actual counts); ``pending`` is expenses awaiting
    approval, which will count once approved. ``exclude_expense_id`` (one id or
    several) leaves out the expense being edited, and its linked charge, so
    it isn't weighed against itself.
    """
    year = year or dt.date.today().year
    top = dept.parent if dept.parent_id else dept
    annual = budget_amount(year, top)
    if not annual:
        return None
    fund_ids = [top.id] + list(Department.objects.filter(parent=top)
                               .values_list("id", flat=True))
    base = Expense.objects.filter(department_id__in=fund_ids,
                                  date__year=year)
    if exclude_expense_id:
        ids = (list(exclude_expense_id) if isinstance(exclude_expense_id, (list, tuple, set))
               else [exclude_expense_id])
        base = base.exclude(pk__in=ids)
    spent = base.filter(status__in=[Expense.Status.APPROVED, Expense.Status.PAID]
                        ).aggregate(t=Sum("amount"))["t"] or Decimal(0)
    pending = base.filter(status=Expense.Status.PENDING
                          ).aggregate(t=Sum("amount"))["t"] or Decimal(0)
    return {"fund": top, "year": year, "budget": annual, "spent": spent,
            "pending": pending, "remaining": annual - spent,
            "available": annual - spent - pending}


def period_range(year, period="ANNUAL", month=None, quarter=None):
    """Return (start, end, fraction_of_year, label) for the chosen period."""
    period = (period or "ANNUAL").upper()
    if period == "MONTH":
        m = int(month or dt.date.today().month)
        last = calendar.monthrange(year, m)[1]
        return (dt.date(year, m, 1), dt.date(year, m, last),
                Decimal(1) / Decimal(12), dt.date(year, m, 1).strftime("%B %Y"))
    if period == "QUARTER":
        q = int(quarter or ((dt.date.today().month - 1) // 3 + 1))
        start_m = (q - 1) * 3 + 1
        end_m = start_m + 2
        last = calendar.monthrange(year, end_m)[1]
        return (dt.date(year, start_m, 1), dt.date(year, end_m, last),
                Decimal(1) / Decimal(4), f"Q{q} {year}")
    return (dt.date(year, 1, 1), dt.date(year, 12, 31), Decimal(1), str(year))


def _actuals_by_top_department(start, end, parent_of=None):
    """Approved/paid expense totals rolled up to the fund each department is
    budgeted in (its parent, or the fund it is budgeted under)."""
    from departments.models import budget_owner_map
    eff = Q(status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
    base = Expense.objects.filter(eff, date__gte=start, date__lte=end)
    if parent_of is None:
        parent_of = budget_owner_map()
    agg = {}
    for r in base.values("department_id").annotate(total=Sum("amount")):
        top = parent_of.get(r["department_id"], r["department_id"])
        agg[top] = agg.get(top, Decimal(0)) + (r["total"] or Decimal(0))
    return agg


def _receipts_by_top_department(start, end, parent_of=None):
    from departments.models import budget_owner_map
    from reports.services.balances import receipts_by_department
    if parent_of is None:
        parent_of = budget_owner_map()
    agg = {}
    for did, v in receipts_by_department(start, end).items():
        top = parent_of.get(did, did)
        agg[top] = agg.get(top, Decimal(0)) + (v or Decimal(0))
    return agg


def budget_vs_actual(year, period="ANNUAL", month=None, quarter=None,
                     include_trust=False):
    """Per top-level fund: budget for the period, actual, variance, %.

    The period's budget follows the months each budget line is planned in
    (an August camp meeting counts in August, not 1/12 in every month). Lines
    entered without months are spread evenly, exactly as before, and a fund
    with only a legacy headline figure is pro-rated by the period's share of
    the year. Each row also carries the period's projected income and actual
    receipts (``income_budget``, ``income_actual``).

    Trust funds are left out unless ``include_trust`` — callers that measure
    operating spending against budget never wanted remittances in it."""
    from reports.services.budget_plan import fund_plan
    start, end, frac, label = period_range(year, period, month, quarter)
    m0, m1 = start.month - 1, end.month
    from departments.models import budget_owner_map
    all_depts = list(Department.objects.all())
    owner = budget_owner_map(all_depts)
    actuals = _actuals_by_top_department(start, end, owner)
    receipts = _receipts_by_top_department(start, end, owner)
    # one row per fund that has its own budget: top-level, not budgeted under another
    top_depts = sorted((d for d in all_depts if d.active and not d.parent_id
                        and not d.budget_under_id
                        and (include_trust or not d.is_trust)), key=lambda d: d.name)
    annual_by_dept = budget_amounts_bulk(year, top_depts)
    planned = {r["dept"].id: r for r in fund_plan(year, with_bf=False, sort=False)["rows"]}
    rows = []
    tot_b = tot_a = tot_ib = tot_ia = Decimal(0)
    for dept in top_depts:
        p = planned.get(dept.id)
        if p is not None and p["has_budget"]:
            budget_period = sum(p["expense"][m0:m1], Decimal(0)).quantize(Decimal("0.01"))
            income_budget = sum(p["income"][m0:m1], Decimal(0)).quantize(Decimal("0.01"))
        else:
            annual = annual_by_dept.get(dept.id, Decimal(0))
            budget_period = (annual * frac).quantize(Decimal("0.01"))
            income_budget = Decimal(0)
        actual = actuals.get(dept.id, Decimal(0))
        income_actual = receipts.get(dept.id, Decimal(0))
        if budget_period == 0 and actual == 0 and income_budget == 0 and income_actual == 0:
            continue
        variance = budget_period - actual
        pct = (variance / budget_period * 100) if budget_period else None
        rows.append({
            "department": dept, "budget": budget_period, "actual": actual,
            "variance": variance, "variance_pct": pct,
            "over": variance < 0,
            "income_budget": income_budget, "income_actual": income_actual,
            "income_pct": (income_actual / income_budget * 100) if income_budget else None,
        })
        tot_b += budget_period
        tot_a += actual
        tot_ib += income_budget
        tot_ia += income_actual
    rows.sort(key=lambda r: r["actual"], reverse=True)
    tot_var = tot_b - tot_a
    totals = {"budget": tot_b, "actual": tot_a, "variance": tot_var,
              "variance_pct": (tot_var / tot_b * 100) if tot_b else None,
              "income_budget": tot_ib, "income_actual": tot_ia,
              "income_pct": (tot_ia / tot_ib * 100) if tot_ib else None}
    return {"rows": rows, "totals": totals, "label": label,
            "start": start, "end": end, "period": (period or "ANNUAL").upper()}


def line_actuals(budget, start, end):
    """Per BudgetLine actuals (only meaningful where a category is set)."""
    eff = Q(status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
    out = []
    for ln in budget.lines.all():
        actual = Decimal(0)
        if ln.category:
            actual = (Expense.objects.filter(
                eff, department=budget.department, category=ln.category,
                date__gte=start, date__lte=end).aggregate(t=Sum("amount"))["t"] or Decimal(0))
        out.append({"line": ln, "actual": actual,
                    "variance": (ln.amount or Decimal(0)) - actual})
    return out


def board_budget(year):
    """Board-facing budget summary for a year: each department's planned budget
    split by source of funds (own / Local Church Budget / other), the church-wide
    totals, and the per-department amounts the Local Church Budget is expected to
    incur (departmental allocations). Prior-year totals are included for pegging."""
    from departments.models import Budget, lcb_fund
    lcb = lcb_fund()
    budgets = (Budget.objects.filter(year=year)
               .select_related("department").prefetch_related("lines__source_fund"))
    py = {b.department_id: b.lines_total
          for b in Budget.objects.filter(year=year - 1).prefetch_related("lines")}
    rows, lcb_alloc = [], []
    tot = {"budget": Decimal(0), "own": Decimal(0), "lcb": Decimal(0),
           "other": Decimal(0), "prior": Decimal(0)}
    for b in budgets:
        own = lcbv = other = Decimal(0)
        lines = list(b.lines.all())
        for ln in lines:
            k = ln.source_kind
            if k == "LCB":
                lcbv += ln.amount
            elif k == "OTHER":
                other += ln.amount
            else:
                own += ln.amount
        total = own + lcbv + other
        if not lines and b.amount:        # headline amount with no breakdown -> own funds
            total = b.amount
            own = b.amount
        if total == 0:
            continue
        prior = py.get(b.department_id, Decimal(0))
        rows.append({"dept": b.department, "total": total, "own": own, "lcb": lcbv,
                     "other": other, "prior": prior, "is_trust": b.department.is_trust})
        tot["budget"] += total; tot["own"] += own; tot["lcb"] += lcbv
        tot["other"] += other; tot["prior"] += prior
        if lcbv:
            lcb_alloc.append({"dept": b.department, "amount": lcbv})
    rows.sort(key=lambda r: (-r["total"], r["dept"].name))
    lcb_alloc.sort(key=lambda r: -r["amount"])
    return {"rows": rows, "totals": tot, "lcb_alloc": lcb_alloc,
            "lcb_fund": lcb, "year": year}
