"""The annual budget as a plan: projected income and expenses per fund, by
month, with the balance each fund is expected to close the year on.

This is the one place the budget document, the budget page and the budget
review read a year's plan from, so they always agree:

    balance = brought forward (1 January) + projected income
              − projected expenses + support from other funds − support given

"Support" is an expense line that another fund pays for (a Youth line funded
by the Local Church Budget, say): it is spent in Youth's plan but comes out of
the LCB's money, so it lowers the LCB's balance, not Youth's.

Sub-accounts are rolled into their top-level fund, as every other budget
report does.
"""
import datetime as dt
from collections import defaultdict
from decimal import Decimal

from departments.models import (Budget, Department, MONTHS_SHORT, budget_owner_map,
                                lcb_fund_ids)

ZERO = Decimal(0)
QUARTERS = [("Q1", range(0, 3)), ("Q2", range(3, 6)), ("Q3", range(6, 9)),
            ("Q4", range(9, 12))]


def _z12():
    return [ZERO] * 12


def _add(a, b):
    return [x + y for x, y in zip(a, b)]


def quarters_of(months):
    return [sum((months[i] for i in rng), ZERO) for _, rng in QUARTERS]


def _top_map():
    """Each fund's budgeting home: its parent, or the fund it is budgeted
    under (see ``budget_owner_map``)."""
    return budget_owner_map()


def _blank_row(dept):
    return {"dept": dept, "bf": ZERO, "income": _z12(), "expense": _z12(),
            "support_in": ZERO, "support_out": ZERO,
            "income_lines": [], "expense_lines": [], "has_budget": False,
            "folded": []}


def _finish(row):
    row["income_total"] = sum(row["income"], ZERO)
    row["expense_total"] = sum(row["expense"], ZERO)
    row["net_support"] = row["support_in"] - row["support_out"]
    row["balance"] = (row["bf"] + row["income_total"] - row["expense_total"]
                      + row["net_support"])
    row["income_q"] = quarters_of(row["income"])
    row["expense_q"] = quarters_of(row["expense"])
    row["is_trust"] = row["dept"].is_trust
    row["negative"] = row["balance"] < 0
    return row


def _sort_key(lcb_ids):
    def key(row):
        d = row["dept"]
        return (0 if d.is_trust else 1 if d.id in lcb_ids else 2, d.name.upper())
    return key


def fund_plan(year, consolidated=True, with_bf=True, sort=True):
    """Every fund's plan for ``year``.

    Returns ``{"year", "rows", "totals", "months", "quarters", "cash"}`` where
    each row carries the fund, its brought-forward, twelve monthly income and
    expense amounts, quarter totals, the lines behind them, and the projected
    closing balance. ``cash`` is the whole church's month-end position if
    everything happens as planned.
    """
    from reports.services.balances import brought_forward_map

    depts = {d.id: d for d in Department.objects.all()}
    # sub-accounts count in their parent; a fund budgeted under another fund
    # counts in that fund. Budgets are made for these owners only.
    top = budget_owner_map(depts.values())

    def owner(dept_id):
        return top.get(dept_id, dept_id) if consolidated else dept_id

    budgets = list(Budget.objects.filter(year=year)
                   .select_related("department")
                   .prefetch_related("lines", "income_lines"))
    rows = {}

    def row_for(dept_id):
        oid = owner(dept_id)
        if oid not in rows:
            rows[oid] = _blank_row(depts[oid])
        return rows[oid]

    for b in budgets:
        r = row_for(b.department_id)
        inc_lines = list(b.income_lines.all())
        exp_lines = list(b.lines.all())
        if inc_lines or exp_lines or b.amount:
            r["has_budget"] = True
        for ln in inc_lines:
            r["income"] = _add(r["income"], ln.month_amounts())
            r["income_lines"].append({"line": ln, "fund": b.department,
                                      "months": ln.month_amounts()})
        if not exp_lines and b.amount:
            # a headline figure with no breakdown: planned spend over the year
            from departments.models import spread_evenly
            r["expense"] = _add(r["expense"], spread_evenly(b.amount))
        for ln in exp_lines:
            if ln.source_fund_id in depts:
                ln.source_fund = depts[ln.source_fund_id]   # cached, no query
            months = ln.month_amounts()
            r["expense"] = _add(r["expense"], months)
            r["expense_lines"].append({"line": ln, "fund": b.department,
                                       "months": months})
            if ln.source_fund_id and owner(ln.source_fund_id) != owner(b.department_id):
                r["support_in"] += ln.amount
                row_for(ln.source_fund_id)["support_out"] += ln.amount

    # brought forward on 1 January for every fund that has a plan or money
    ids = [d.id for d in depts.values()]
    bf = brought_forward_map(ids, dt.date(year, 1, 1)) if with_bf else {}
    for did, val in bf.items():
        if not val:
            continue
        d = depts[did]
        if did not in rows and owner(did) not in rows and not d.active:
            continue
        row_for(did)["bf"] += val

    if consolidated:
        for d in depts.values():
            if not d.parent_id and d.budget_under_id and d.budget_under_id in rows:
                rows[d.budget_under_id]["folded"].append(d)
    out = [_finish(r) for r in rows.values()
           if r["has_budget"] or r["bf"] or r["support_out"]]
    if sort:
        out.sort(key=_sort_key(lcb_fund_ids()))

    t_inc = _z12()
    t_exp = _z12()
    for r in out:
        t_inc = _add(t_inc, r["income"])
        t_exp = _add(t_exp, r["expense"])
    totals = {
        "bf": sum((r["bf"] for r in out), ZERO),
        "income": t_inc, "expense": t_exp,
        "income_total": sum(t_inc, ZERO), "expense_total": sum(t_exp, ZERO),
        "income_q": quarters_of(t_inc), "expense_q": quarters_of(t_exp),
        "balance": sum((r["balance"] for r in out), ZERO),
    }
    running = totals["bf"]
    cash = []
    for i in range(12):
        running += t_inc[i] - t_exp[i]
        cash.append({"month": MONTHS_SHORT[i], "income": t_inc[i],
                     "expense": t_exp[i], "net": t_inc[i] - t_exp[i],
                     "closing": running})
    return {"year": year, "rows": out, "totals": totals,
            "months": MONTHS_SHORT, "quarters": [q for q, _ in QUARTERS],
            "cash": cash}


def grouped_lines(plan, kind):
    """Breakdown lines for the document, grouped by fund then month order:
    ``[{"dept", "lines": [{"name", "fund", "when", "amount", "first_month"}],
    "total"}]``. ``kind`` is "income" or "expense"."""
    key = "income_lines" if kind == "income" else "expense_lines"
    groups = []
    for r in plan["rows"]:
        items = []
        for it in r[key]:
            ln = it["line"]
            nz = [i for i, v in enumerate(it["months"]) if v]
            items.append({"name": ln.name, "fund": it["fund"], "when": ln.when_label,
                          "amount": ln.amount, "months": it["months"],
                          "first_month": nz[0] if nz else 12,
                          "source": (getattr(ln, "source_fund", None)
                                     if getattr(ln, "source_fund_id", None) else None)})
        if not items:
            continue
        items.sort(key=lambda x: (x["first_month"], x["name"].lower()))
        groups.append({"dept": r["dept"], "lines": items,
                       "total": sum((x["amount"] for x in items), ZERO)})
    return groups


def rolled_up_lines(plan, dept_id, kind="expense"):
    """One fund's lines added up by name (twelve "Wages" lines become one
    "Wages 565,200"), largest first: the shape of the LCB breakdown table."""
    key = "income_lines" if kind == "income" else "expense_lines"
    acc = defaultdict(lambda: ZERO)
    for r in plan["rows"]:
        if r["dept"].id != dept_id:
            continue
        for it in r[key]:
            acc[it["line"].name.strip()] += it["line"].amount
    items = sorted(acc.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    return [{"name": k, "amount": v} for k, v in items]



def _fmt(v):
    v = Decimal(v or 0)
    s = f"{abs(v):,.0f}"
    return f"({s})" if v < 0 else s


def plan_checks(year, plan=None):
    """Things worth fixing before the board approves the budget. Returns a
    list of ``{"key", "title", "help", "items": [str]}``; empty when all is well."""
    from departments.models import BudgetIncomeLine, BudgetLine
    plan = plan or fund_plan(year)
    checks = []

    dups = []
    for model, label in ((BudgetIncomeLine, "income"), (BudgetLine, "expense")):
        seen = defaultdict(list)
        for ln in model.objects.filter(budget__year=year).select_related("budget__department"):
            key = (ln.budget.department_id, ln.name.strip().lower(),
                   tuple(str(Decimal(str(v))) for v in ln.month_amounts()))
            seen[key].append(ln)
        for lns in seen.values():
            if len(lns) > 1:
                ln = lns[0]
                dups.append(f"{ln.budget.department.name}: {label} line \u201c{ln.name}\u201d "
                            f"{_fmt(ln.amount)} ({ln.when_label}) appears {len(lns)} times")
    if dups:
        checks.append({"key": "duplicates", "title": "Lines that appear more than once",
                       "help": "Same fund, same name, same months and amounts. Remove the "
                               "extra copies unless they really are separate items.",
                       "items": dups})

    neg = [f"{r['dept'].name}: {_fmt(r['bf'])} B/F + {_fmt(r['income_total'])} income "
           f"\u2212 {_fmt(r['expense_total'])} expenses = {_fmt(r['balance'])}"
           for r in plan["rows"] if r["has_budget"] and r["balance"] < 0]
    if neg:
        checks.append({"key": "negative", "title": "Funds planned to close below zero",
                       "help": "These funds plan to spend more than they bring forward and "
                               "expect to receive. Raise the income, cut the spending, or "
                               "fund lines from another fund.",
                       "items": neg})

    short = [f"{c['month']}: month-end position {_fmt(c['closing'])}"
             for c in plan["cash"] if c["closing"] < 0]
    if short:
        checks.append({"key": "cash", "title": "Months where the church as a whole runs short",
                       "help": "All funds together, if every line happens in the month planned.",
                       "items": short})

    zero = []
    for model, label in ((BudgetIncomeLine, "income"), (BudgetLine, "expense")):
        for ln in model.objects.filter(budget__year=year, amount=0).select_related("budget__department"):
            zero.append(f"{ln.budget.department.name}: {label} line \u201c{ln.name}\u201d")
    if zero:
        checks.append({"key": "zero", "title": "Lines with no amount", "help": "",
                       "items": zero})
    return checks


def baseline_snapshot(plan):
    """The figures kept when the board approves a budget."""
    funds = {}
    for r in plan["rows"]:
        funds[str(r["dept"].id)] = {
            "name": r["dept"].name, "bf": str(r["bf"]),
            "income": [str(v) for v in r["income"]],
            "expense": [str(v) for v in r["expense"]],
            "net_support": str(r["net_support"]),
        }
    t = plan["totals"]
    return {"funds": funds, "totals": {
        "bf": str(t["bf"]), "income": str(t["income_total"]),
        "expense": str(t["expense_total"]), "balance": str(t["balance"])}}


def baseline_months(baseline, dept_id, kind):
    """Twelve approved monthly amounts for a fund, or None if not in the
    baseline. ``kind`` is "income" or "expense"."""
    f = (baseline or {}).get("funds", {}).get(str(dept_id))
    if not f:
        return None
    return [Decimal(v) for v in f.get(kind, [])] or None


# ---------------------------------------------------------------------------
# Budget review: the plan against what actually happened
# ---------------------------------------------------------------------------

def _pct(a, b):
    return (Decimal(a) / Decimal(b) * 100) if b else None


def _receipts_by_top_month(year, as_at, top):
    """{top_id: [12 monthly receipts]} from January to ``as_at`` (the last
    month is cut off at ``as_at``, as every other figure in the review is)."""
    import calendar
    from reports.services.balances import receipts_by_department
    out = defaultdict(_z12)
    for m in range(1, as_at.month + 1):
        last = min(dt.date(year, m, calendar.monthrange(year, m)[1]), as_at)
        for did, v in receipts_by_department(dt.date(year, m, 1), last).items():
            out[top.get(did, did)][m - 1] += v or ZERO
    return out


def actuals_by_home(start, end, top=None):
    """``department_summary`` rows keyed by budget home: each top-level fund's
    row, with any fund budgeted under it added in (and listed among its
    ``children`` like a sub-account)."""
    from reports.services.balances import department_summary
    if top is None:
        top = _top_map()
    summary = department_summary(start, end)
    out = {}
    for r in summary:
        did = r["department"].id
        if top.get(did, did) == did:
            out[did] = {**r, "children": list(r.get("children") or [])}
    for r in summary:
        did = r["department"].id
        home = top.get(did, did)
        if home == did:
            continue
        h = out.get(home)
        if h is None:
            h = out[home] = {
                "department": Department.objects.get(pk=home), "opening": ZERO,
                "receipts": ZERO, "expenses": ZERO, "transfers_in": ZERO,
                "transfers_out": ZERO, "closing": ZERO, "children": []}
        for k in ("opening", "receipts", "expenses", "transfers_in",
                  "transfers_out", "closing"):
            h[k] = (h.get(k) or ZERO) + (r.get(k) or ZERO)
        h["children"].append(r)
    return out


def budget_review(year, as_at=None, fund_id=None):
    """Projected vs actual for every fund, from 1 January to ``as_at``.

    Each row has the full-year projection, the projection **to date** (the
    months January..as_at's month, following each line's months), the actual
    income and expenses, opening and closing balances, and percentages of
    both. ``monthly`` compares one fund month by month (the Trust Fund unless
    ``fund_id`` names another). ``takeaways`` are drafted from the figures.
    """
    from departments.models import BudgetRevision, BudgetYear

    today = dt.date.today()
    if as_at is None:
        as_at = min(today, dt.date(year, 12, 31))
    as_at = max(min(as_at, dt.date(year, 12, 31)), dt.date(year, 1, 1))
    m_to = as_at.month
    start = dt.date(year, 1, 1)
    plan = fund_plan(year)
    planned = {r["dept"].id: r for r in plan["rows"]}
    top = _top_map()
    actual_rows = actuals_by_home(start, as_at, top)

    rows = []
    ids = list(planned) + [i for i in actual_rows if i not in planned]
    for did in ids:
        p = planned.get(did)
        a = actual_rows.get(did)
        dept = p["dept"] if p else a["department"]
        inc_m = p["income"] if p else _z12()
        exp_m = p["expense"] if p else _z12()
        proj_inc = sum(inc_m, ZERO)
        proj_exp = sum(exp_m, ZERO)
        ytd_inc = sum(inc_m[:m_to], ZERO)
        ytd_exp = sum(exp_m[:m_to], ZERO)
        opening = a["opening"] if a else (p["bf"] if p else ZERO)
        act_inc = a["receipts"] if a else ZERO
        act_exp = a["expenses"] if a else ZERO
        transfers = (a["transfers_in"] - a["transfers_out"]) if a else ZERO
        closing = a["closing"] if a else opening
        if not any((proj_inc, proj_exp, opening, act_inc, act_exp, transfers)):
            continue
        children = []
        for c in (a["children"] if a else []):
            if any((c["opening"], c["receipts"], c["expenses"], c["closing"])):
                children.append(c)
        rows.append({
            "dept": dept, "is_trust": dept.is_trust,
            "proj_income": proj_inc, "proj_expense": proj_exp,
            "ytd_income": ytd_inc, "ytd_expense": ytd_exp,
            "income": act_inc, "expense": act_exp, "transfers": transfers,
            "opening": opening, "closing": closing,
            "budgeted_closing": p["balance"] if p else opening,
            "pct_income": _pct(act_inc, proj_inc), "pct_income_ytd": _pct(act_inc, ytd_inc),
            "pct_expense": _pct(act_exp, proj_exp), "pct_expense_ytd": _pct(act_exp, ytd_exp),
            "over_budget": bool(proj_exp and act_exp > proj_exp),
            "unbudgeted_spend": bool(act_exp and not proj_exp),
            "children": children,
        })
    rows.sort(key=_sort_key(lcb_fund_ids()))

    def tsum(k):
        return sum((r[k] for r in rows), ZERO)

    t = {k: tsum(k) for k in ("proj_income", "proj_expense", "ytd_income", "ytd_expense",
                              "income", "expense", "transfers", "opening", "closing",
                              "budgeted_closing")}
    t["pct_income"] = _pct(t["income"], t["proj_income"])
    t["pct_income_ytd"] = _pct(t["income"], t["ytd_income"])
    t["pct_expense"] = _pct(t["expense"], t["proj_expense"])
    t["pct_expense_ytd"] = _pct(t["expense"], t["ytd_expense"])
    t["proj_net"] = t["proj_income"] - t["proj_expense"]
    t["net"] = t["income"] - t["expense"]
    t["closing_diff"] = t["closing"] - t["budgeted_closing"]

    # one fund month by month (default: the Trust Fund)
    pick = None
    if fund_id:
        pick = next((r for r in rows if r["dept"].id == int(fund_id)), None)
    if pick is None:
        pick = next((r for r in rows if r["is_trust"] and r["proj_income"]), None)
    monthly = None
    if pick is not None:
        rec = _receipts_by_top_month(year, as_at, top).get(pick["dept"].id, _z12())
        pm = planned.get(pick["dept"].id)
        inc_m = pm["income"] if pm else _z12()
        mrows = [{"month": MONTHS_SHORT[i], "budget": inc_m[i], "actual": rec[i],
                  "diff": rec[i] - inc_m[i]} for i in range(m_to)]
        monthly = {"dept": pick["dept"], "rows": mrows,
                   "budget": sum((r["budget"] for r in mrows), ZERO),
                   "actual": sum((r["actual"] for r in mrows), ZERO)}
        monthly["diff"] = monthly["actual"] - monthly["budget"]
        monthly["pct_year"] = _pct(monthly["actual"], pick["proj_income"])

    by = BudgetYear.objects.filter(year=year).first()
    revisions = list(BudgetRevision.objects.filter(year=year)) if by else []
    approved = None
    if by and by.baseline.get("totals"):
        bt = by.baseline["totals"]
        approved = {"income": Decimal(bt["income"]), "expense": Decimal(bt["expense"]),
                    "bf": Decimal(bt["bf"]), "balance": Decimal(bt["balance"])}

    data = {"year": year, "as_at": as_at, "month_label": f"Jan\u2013{MONTHS_SHORT[m_to - 1]}",
            "rows": rows, "totals": t, "monthly": monthly, "budget_year": by,
            "approved": approved, "revisions": revisions,
            "sub_accounts": [r for r in rows if len(r["children"]) > 1],
            "fund_choices": [r["dept"] for r in rows if r["proj_income"]]}
    data["takeaways"] = review_takeaways(data)
    return data


def _m(v):
    """Millions for headlines: 14,789,565 -> "14.79M"; small figures in full."""
    v = Decimal(v or 0)
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:,.2f}M"
    return _fmt(v)


def review_takeaways(d):
    """Plain sentences a treasurer would write about the figures."""
    t = d["totals"]
    rows = d["rows"]
    out = []
    net = t["net"]
    out.append(
        f"From 1 January to {d['as_at'].day} {d['as_at']:%B} the church received {_m(t['income'])} and "
        f"spent {_m(t['expense'])}, a {'surplus' if net >= 0 else 'deficit'} of {_m(abs(net))}. "
        f"With {_m(t['opening'])} brought forward, all funds together hold {_m(t['closing'])}, "
        f"against {_m(t['budgeted_closing'])} budgeted for the year end.")
    if t["proj_income"]:
        s = (f"Income is {t['pct_income']:.1f}% of the year's target of {_m(t['proj_income'])}")
        if t["ytd_income"]:
            s += (f", and {t['pct_income_ytd']:.1f}% of the {_m(t['ytd_income'])} planned for "
                  f"{d['month_label']}")
        out.append(s + ".")
    short = sorted((r for r in rows if r["ytd_income"] > r["income"]),
                   key=lambda r: r["income"] - r["ytd_income"])[:3]
    if short:
        out.append("Largest income shortfalls against plan to date: " + "; ".join(
            f"{r['dept'].name} {_m(r['ytd_income'] - r['income'])} short" for r in short) + ".")
    neg = [r for r in rows if r["closing"] < 0]
    for r in sorted(neg, key=lambda r: r["closing"])[:4]:
        out.append(f"{r['dept'].name} closes at {_fmt(r['closing'])}: it spent "
                   f"{_fmt(r['expense'])} against {_fmt(r['opening'])} brought forward and "
                   f"{_fmt(r['income'])} received.")
    over = [r for r in rows if r["over_budget"]]
    if over:
        out.append("Spending above the full-year budget: " + "; ".join(
            f"{r['dept'].name} {r['pct_expense']:.0f}%" for r in over) + ".")
    unb = [r for r in rows if r["unbudgeted_spend"]]
    if unb:
        out.append("Spending with no budget set: " + "; ".join(
            f"{r['dept'].name} {_fmt(r['expense'])}" for r in unb) + ".")
    big = sorted((r for r in rows if not r["is_trust"] and r["closing"] > 0),
                 key=lambda r: -r["closing"])[:2]
    if big:
        out.append("Largest balances held: " + " and ".join(
            f"{r['dept'].name} {_fmt(r['closing'])}" +
            (f" (spending at {r['pct_expense']:.1f}% of budget)" if r["pct_expense"] is not None else "")
            for r in big) + ".")
    none = [r["dept"].name for r in rows if r["proj_income"] and not r["income"]]
    if none:
        out.append("No income recorded yet for " + ", ".join(none) + ".")
    mo = d.get("monthly")
    if mo and mo["budget"]:
        out.append(f"{mo['dept'].name}: {_m(mo['actual'])} received against "
                   f"{_m(mo['budget'])} planned for {d['month_label']} "
                   f"({_pct(mo['actual'], mo['budget']):.1f}%).")
    if d.get("approved") and d["approved"]["income"] != t["proj_income"]:
        a = d["approved"]
        out.append(f"The budget was revised after approval: income target "
                   f"{_m(a['income'])} \u2192 {_m(t['proj_income'])}, expenses "
                   f"{_m(a['expense'])} \u2192 {_m(t['proj_expense'])}.")
    return out
