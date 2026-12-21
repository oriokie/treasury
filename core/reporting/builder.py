"""Report Builder: data-driven components the Report Designer can configure
entirely from saved data.

The original designer palette could only *arrange* fixed components: every
table, KPI band and chart was shaped in Python, so a treasurer who wanted "tithe
as a share of income" or "the ten largest funds, as a bar chart" had to ask a
developer. This module closes that gap without giving up the platform's rule
that figures come only from the Financial Metrics Registry:

* **Measures** are named single figures (total income, tithe, NBV, members …).
  Each one reads a registered metric through ``ReportContext`` (or totals the
  rows of one, e.g. closing balances across ``fund_summary``). The designer
  offers these by key; a saved definition can never name anything else.
* **Datasets** are named tables (funds, income channels, expense categories,
  monthly collections …). Each is a thin reshaping of one registered metric
  into flat rows with typed columns.
* Three designer-safe components put them to work:

  - ``metric_cards``  choose any measures as KPI cards, each optionally
    compared with the prior period / same period last year, or combined with a
    second measure (A − B, A + B, A ÷ B, A as % of B);
  - ``data_table``    choose a dataset, its columns and their order, filter
    rows by conditions (optionally bound to a report filter), group and
    subtotal, sort, keep the top N, add a total row;
  - ``data_chart``    the same dataset controls, drawn as a bar, horizontal
    bar, stacked bar, line, area, pie or doughnut chart, with "the rest" folded
    into an "Other" slice.

Everything a component accepts is validated up front by ``validate_params``
(the designer shows each problem as a sentence and refuses to save), and the
components themselves never raise on odd input: an unknown column is skipped,
a bad number is ignored. The arithmetic here is presentation-level (sums,
differences and ratios of registry figures): no accounting rule is defined in
this module.
"""
from __future__ import annotations

import datetime as _dt
from decimal import Decimal, InvalidOperation

from core.reporting.charts import PALETTE, ChartSpec
from core.reporting.components import ComponentSection, component_registry
from core.reporting.engine import Column, Row, SectionData


def _dec(v):
    if v is None or v == "":
        return Decimal(0)
    if isinstance(v, Decimal):
        return v
    if isinstance(v, bool):
        return Decimal(int(v))
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _sum_rows(rows, field, pred=None):
    total = Decimal(0)
    for r in rows:
        if pred is None or pred(r):
            total += _dec(r.get(field))
    return total


# ===========================================================================
# Measures: single figures, each from the metrics registry via the context
# ===========================================================================

def _metric(name, sub=None):
    def fn(ctx):
        v = ctx.metric(name)
        if sub is not None and isinstance(v, dict):
            v = v.get(sub)
        return v
    return fn


def _fund_total(field, pred=None):
    def fn(ctx):
        return _sum_rows(ctx.fund_summary(), field, pred)
    return fn


#: key -> (label, group, unit, fn(ctx), basis)
#:   unit:  "money" | "count"
#:   basis: "period" (depends on start..end) or "as_at" (a balance at the end
#:          date) — shown in the designer so a reader knows what a card means.
MEASURES = {
    # Income
    "total_income": ("Total income", "Income", "money", _metric("total_income"), "period"),
    "tithe": ("Tithe", "Income", "money", _metric("tithe"), "period"),
    "fund_receipts": ("Receipts into funds", "Income", "money", _fund_total("receipts"), "period"),
    "donated_assets": ("Donated assets", "Income", "money", _metric("donated_assets"), "period"),
    "disposal_gain_loss": ("Gain / (loss) on disposals", "Income", "money", _metric("disposal_gain_loss"), "period"),
    # Expenditure
    "total_payments": ("Total payments", "Expenditure", "money", _metric("total_payments"), "period"),
    "operating_expense": ("Operating expenditure", "Expenditure", "money", _metric("operating_expense"), "period"),
    "capital_expenditure": ("Capital expenditure", "Expenditure", "money", _metric("capital_expenditure"), "period"),
    "fund_expenses": ("Expenses charged to funds", "Expenditure", "money", _fund_total("expenses"), "period"),
    "depreciation_expense": ("Depreciation", "Expenditure", "money", _metric("depreciation_expense"), "period"),
    "pending_expense_claims": ("Expense claims awaiting payment", "Expenditure", "money", _metric("pending_expense_claims", "total"), "as_at"),
    # Funds & cash
    "fund_opening_total": ("Fund balances b/f", "Funds & cash", "money", _fund_total("opening"), "period"),
    "fund_closing_total": ("Fund balances c/f", "Funds & cash", "money", _fund_total("closing"), "period"),
    "local_closing": ("Local funds c/f", "Funds & cash", "money", _fund_total("closing", lambda r: not r.get("is_trust")), "period"),
    "trust_closing": ("Trust funds c/f", "Funds & cash", "money", _fund_total("closing", lambda r: r.get("is_trust")), "period"),
    "opening_cash_position": ("Opening cash position", "Funds & cash", "money", _metric("opening_cash_position"), "as_at"),
    "petty_cash_balance": ("Petty cash balance", "Funds & cash", "money", _metric("petty_cash_balance"), "as_at"),
    "cash_in_transit": ("Cash in transit", "Funds & cash", "money", _metric("cash_in_transit"), "as_at"),
    "pending_receipts_total": ("Bank receipts pending allocation", "Funds & cash", "money", _metric("pending_receipts_total"), "as_at"),
    "unpresented_payments_total": ("Unpresented payments", "Funds & cash", "money", _metric("unpresented_payments_total"), "as_at"),
    # Trust
    "trust_to_remit": ("Trust still to remit", "Trust", "money", _metric("trust_to_remit"), "period"),
    "remittances_total": ("Remitted to conference", "Trust", "money", _metric("remittances_total"), "period"),
    # Balances & obligations
    "staff_advances_outstanding": ("Staff advances outstanding", "Balances", "money", _metric("staff_advances_outstanding"), "as_at"),
    "payables_outstanding": ("Payables outstanding", "Balances", "money", _metric("payables_outstanding"), "as_at"),
    "accruals_outstanding": ("Accruals outstanding", "Balances", "money", _metric("accruals_outstanding"), "as_at"),
    "prepayments_unexpired": ("Unexpired prepayments", "Balances", "money", _metric("prepayments_unexpired"), "as_at"),
    "loans_outstanding": ("Loans outstanding", "Balances", "money", _metric("loans_outstanding", "total"), "as_at"),
    # Assets
    "net_book_value": ("Fixed assets (NBV)", "Assets", "money", _metric("net_book_value"), "as_at"),
    "fixed_assets_cost": ("Fixed assets at cost", "Assets", "money", _metric("fixed_assets_cost"), "as_at"),
    "accumulated_depreciation": ("Accumulated depreciation", "Assets", "money", _metric("accumulated_depreciation"), "as_at"),
    "asset_additions_at_cost": ("Asset additions", "Assets", "money", _metric("asset_additions_at_cost"), "period"),
    # Members
    "active_member_count": ("Active members", "Members", "count", _metric("active_member_count"), "as_at"),
    "giver_count": ("Members who gave", "Members", "count", _metric("giver_count"), "period"),
}

CALC_OPS = {
    "sub": "minus",
    "add": "plus",
    "div": "divided by",
    "pct": "as % of",
}

COMPARE_CHOICES = {
    "": "No comparison",
    "prior": "Prior period",
    "last_year": "Same period last year",
}


def measure_value(ctx, key):
    """The value of a measure for this context's period; None if unknown or
    if the underlying metric fails (a card shows a dash, the report renders)."""
    spec = MEASURES.get(key)
    if spec is None:
        return None
    try:
        v = spec[3](ctx)
    except Exception:  # noqa: BLE001 — one failing figure must not sink a report
        from core.utils import log_exception
        log_exception("core/reporting/builder.py measure " + key)
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return Decimal(str(v))
    return v if isinstance(v, Decimal) else (None if v is None else _dec(v))


def _shift_context(ctx, mode):
    """A sibling context for the comparison window: the prior equal-length
    period, or the same dates one year earlier. None when ctx has no period."""
    from core.reporting.context import ReportContext
    if not (ctx.start and ctx.end):
        return None
    if mode == "prior":
        length = ctx.end - ctx.start
        end = ctx.start - _dt.timedelta(days=1)
        start = end - length
    elif mode == "last_year":
        def _back(d):
            try:
                return d.replace(year=d.year - 1)
            except ValueError:            # 29 Feb
                return d.replace(year=d.year - 1, day=28)
        start, end = _back(ctx.start), _back(ctx.end)
    else:
        return None
    return ReportContext.for_period(start, end, scope=ctx.scope, label=ctx.label)


def _fmt_money(v, places=0):
    v = _dec(v)
    s = f"{abs(v):,.{places}f}"
    return f"−{s}" if v < 0 else s


# ===========================================================================
# Datasets: named tables, each one registered metric reshaped into flat rows
# ===========================================================================

def _ds_funds(ctx, filters):
    consolidated = filters.get("consolidated", True)
    if consolidated in ("", None):
        consolidated = True
    out = []
    for r in ctx.fund_summary(consolidated=bool(consolidated)):
        dept = r["department"]
        parent = getattr(dept, "parent", None)
        out.append({
            "fund": dept.name,
            "parent": parent.name if parent else dept.name,
            "fund_type": "Trust" if r.get("is_trust") else "Local",
            "opening": _dec(r.get("opening")),
            "receipts": _dec(r.get("receipts")),
            "expenses": _dec(r.get("expenses")),
            "transfers": _dec(r.get("net_transfer")),
            "closing": _dec(r.get("closing")),
            "movement": _dec(r.get("closing")) - _dec(r.get("opening")),
        })
    return out


def _ds_income_channels(ctx, filters):
    out = []
    for r in ctx.income_by_channel() or []:
        out.append({"channel": str(r.get("channel") or r.get("label") or "—").title(),
                    "total": _dec(r.get("total")),
                    "count": int(r.get("count") or r.get("n") or 0)})
    return out


def _ds_expense_categories(ctx, filters):
    return [{"category": r.get("name") or "Uncategorised", "amount": _dec(r.get("amount"))}
            for r in (ctx.metric("expense_by_category") or [])]


def _ds_expenses_by_fund(ctx, filters):
    exp = ctx.expenses_by_department() or {}
    names, kinds = {}, {}
    for r in ctx.fund_summary(consolidated=False):
        names[r["department"].id] = r["department"].name
        kinds[r["department"].id] = "Trust" if r.get("is_trust") else "Local"
    return [{"fund": names.get(k, "Unassigned"), "fund_type": kinds.get(k, "—"),
             "amount": _dec(v)} for k, v in exp.items() if _dec(v)]


def _ds_monthly(ctx, filters):
    data = ctx.metric("collections_summary_monthly") or {}
    rows = data.get("rows", []) if isinstance(data, dict) else data
    return [{"month": r.get("label"), "collections": _dec(r.get("collections")),
             "trust": _dec(r.get("trust")), "local": _dec(r.get("local")),
             "expenditure": _dec(r.get("expenditure")), "net": _dec(r.get("net"))}
            for r in rows or []]


def _ds_giving_groups(ctx, filters):
    data = ctx.metric("giving_by_group") or {}
    items = data.items() if isinstance(data, dict) else []
    return [{"group": str(k or "Unassigned").title(), "total": _dec(v)} for k, v in items]


def _ds_trust(ctx, filters):
    out = []
    for r in ctx.trust_summary() or []:
        out.append({"fund": r["department"].name,
                    "collected": _dec(r.get("collected")),
                    "remitted": _dec(r.get("remitted")),
                    "to_remit": _dec(r.get("to_remit")),
                    "liability": _dec(r.get("total_liability"))})
    return out


def _ds_dev_groups(ctx, filters):
    out = []
    for r in ctx.metric("dev_group_progress") or []:
        g = r.get("group")
        out.append({"group": getattr(g, "name", None) or str(g),
                    "collected": _dec(r.get("collected")),
                    "target": _dec(r.get("target")),
                    "balance": _dec(r.get("balance")),
                    "pct": _dec(r.get("pct"))})
    return out


def _ds_assets(ctx, filters):
    data = ctx.metric("assets_by_class") or {}
    return [{"asset_class": k, "count": int((v or {}).get("count") or 0),
             "cost": _dec((v or {}).get("cost")), "nbv": _dec((v or {}).get("nbv"))}
            for k, v in (data.items() if isinstance(data, dict) else [])]


def _ds_budget(ctx, filters):
    out = []
    for r in ctx.fund_summary(consolidated=False):
        dept = r["department"]
        budget = getattr(dept, "annual_budget", None)
        if not budget:
            continue
        actual = _dec(r.get("expenses"))
        out.append({"fund": dept.name, "budget": _dec(budget), "actual": actual,
                    "variance": _dec(budget) - actual,
                    "pct": (actual / _dec(budget) * 100).quantize(Decimal("0.1"))
                    if _dec(budget) else Decimal(0)})
    return out


def _c(key, label, kind="money"):
    return {"key": key, "label": label, "kind": kind}


#: key -> {label, description, columns, fn, metric}
#:   column kind: "text" | "money" | "count" | "percent"
DATASETS = {
    "funds": {
        "default_value": "closing",
        "label": "Fund balances", "metric": "fund_summary", "fn": _ds_funds,
        "description": "One row per fund: b/f, receipts, expenses, transfers, c/f.",
        "columns": [_c("fund", "Fund", "text"), _c("parent", "Parent fund", "text"),
                    _c("fund_type", "Type", "text"), _c("opening", "B/f"),
                    _c("receipts", "Receipts"), _c("expenses", "Expenses"),
                    _c("transfers", "Transfers"), _c("closing", "C/f"),
                    _c("movement", "Movement")],
    },
    "income_channels": {
        "default_value": "total",
        "label": "Income by channel", "metric": "income_by_channel", "fn": _ds_income_channels,
        "description": "Envelope, cash and bank income with entry counts.",
        "columns": [_c("channel", "Channel", "text"), _c("total", "Total"),
                    _c("count", "Entries", "count")],
    },
    "expense_categories": {
        "default_value": "amount",
        "label": "Expenditure by category", "metric": "expense_by_category", "fn": _ds_expense_categories,
        "description": "Spending grouped by expense category.",
        "columns": [_c("category", "Category", "text"), _c("amount", "Amount")],
    },
    "expenses_by_fund": {
        "default_value": "amount",
        "label": "Expenditure by fund", "metric": "expenses_by_department", "fn": _ds_expenses_by_fund,
        "description": "Spending charged to each fund.",
        "columns": [_c("fund", "Fund", "text"), _c("fund_type", "Type", "text"),
                    _c("amount", "Amount")],
    },
    "monthly": {
        "default_value": "collections",
        "label": "Collections & spending by month", "metric": "collections_summary_monthly", "fn": _ds_monthly,
        "description": "Per month: collections (trust / local), expenditure and net.",
        "columns": [_c("month", "Month", "text"), _c("collections", "Collections"),
                    _c("trust", "Trust"), _c("local", "Local"),
                    _c("expenditure", "Expenditure"), _c("net", "Net")],
    },
    "giving_groups": {
        "default_value": "total",
        "label": "Giving by member group", "metric": "giving_by_group", "fn": _ds_giving_groups,
        "description": "Income by demographic group (Youth, AMM, AWM …).",
        "columns": [_c("group", "Group", "text"), _c("total", "Total")],
    },
    "trust": {
        "default_value": "to_remit",
        "label": "Trust funds", "metric": "trust_summary", "fn": _ds_trust,
        "description": "Collected, remitted and still to remit per trust fund.",
        "columns": [_c("fund", "Fund", "text"), _c("collected", "Collected"),
                    _c("remitted", "Remitted"), _c("to_remit", "To remit"),
                    _c("liability", "Total liability")],
    },
    "dev_groups": {
        "default_value": "collected",
        "label": "Development groups", "metric": "dev_group_progress", "fn": _ds_dev_groups,
        "description": "Collected against target for each development group.",
        "columns": [_c("group", "Group", "text"), _c("collected", "Collected"),
                    _c("target", "Target"), _c("balance", "Balance"),
                    _c("pct", "% of target", "percent")],
    },
    "assets": {
        "default_value": "nbv",
        "label": "Fixed assets by class", "metric": "assets_by_class", "fn": _ds_assets,
        "description": "Count, cost and net book value per asset class.",
        "columns": [_c("asset_class", "Class", "text"), _c("count", "Assets", "count"),
                    _c("cost", "Cost"), _c("nbv", "Net book value")],
    },
    "budget": {
        "default_value": "actual",
        "label": "Budget vs actual", "metric": "fund_summary", "fn": _ds_budget,
        "description": "Funds with an annual budget: budget, actual, variance, % used.",
        "columns": [_c("fund", "Fund", "text"), _c("budget", "Budget"),
                    _c("actual", "Actual"), _c("variance", "Variance"),
                    _c("pct", "% used", "percent")],
    },
}

CONDITION_OPS = {
    "eq": "is", "ne": "is not", "contains": "contains", "not_contains": "does not contain",
    "gt": ">", "ge": "≥", "lt": "<", "le": "≤", "nonzero": "is not zero",
}

CHART_TYPES = {
    "bar": "Bar", "hbar": "Horizontal bar", "stacked": "Stacked bar",
    "line": "Line", "area": "Area", "pie": "Pie", "doughnut": "Doughnut",
}

AGGREGATES = {"sum": "Sum", "avg": "Average", "count": "Count", "max": "Max", "min": "Min"}


def _columns_of(ds_key):
    ds = DATASETS.get(ds_key)
    return {c["key"]: c for c in ds["columns"]} if ds else {}


def _resolve_value(raw, filters):
    """A condition value may name a report filter as ``@name`` so the reader
    can change it from the filter bar; an empty filter switches the condition
    off (returns the sentinel ``_SKIP``)."""
    if isinstance(raw, str) and raw.startswith("@"):
        v = (filters or {}).get(raw[1:])
        if v is None or v == "":
            return _SKIP
        return v
    return raw


_SKIP = object()


def _matches(row, cond, cols, filters):
    col = cond.get("column")
    op = cond.get("op") or "eq"
    if col not in cols:
        return True
    value = _resolve_value(cond.get("value"), filters)
    if value is _SKIP:
        return True
    cell = row.get(col)
    numeric = cols[col]["kind"] != "text"
    if op == "nonzero":
        return _dec(cell) != 0 if numeric else bool(cell)
    if numeric and op in ("eq", "ne", "gt", "ge", "lt", "le"):
        a, b = _dec(cell), _dec(value)
    else:
        a, b = str(cell or "").strip().lower(), str(value or "").strip().lower()
    if op == "eq":
        return a == b
    if op == "ne":
        return a != b
    if op == "contains":
        return str(b) in str(a)
    if op == "not_contains":
        return str(b) not in str(a)
    if op == "gt":
        return a > b
    if op == "ge":
        return a >= b
    if op == "lt":
        return a < b
    if op == "le":
        return a <= b
    return True


def _aggregate(values, how):
    vals = [_dec(v) for v in values]
    if how == "count":
        return Decimal(len(vals))
    if not vals:
        return Decimal(0)
    if how == "avg":
        return (sum(vals, Decimal(0)) / len(vals)).quantize(Decimal("0.01"))
    if how == "max":
        return max(vals)
    if how == "min":
        return min(vals)
    return sum(vals, Decimal(0))


def query_dataset(ctx, filters, params):
    """Fetch → filter → group → sort → limit a dataset per ``params``.
    Returns (columns, rows, others) where ``others`` is the list of rows cut by
    the limit (charts fold them into "Other"). Never raises on odd params."""
    ds = DATASETS.get(params.get("dataset"))
    if ds is None:
        return [], [], []
    cols = _columns_of(params["dataset"])
    rows = ds["fn"](ctx, filters or {})

    for cond in params.get("conditions") or []:
        if isinstance(cond, dict):
            rows = [r for r in rows if _matches(r, cond, cols, filters)]

    group_by = params.get("group_by")
    if group_by in cols and cols[group_by]["kind"] == "text":
        how = params.get("aggregate") if params.get("aggregate") in AGGREGATES else "sum"
        groups, order = {}, []
        for r in rows:
            g = r.get(group_by) or "—"
            if g not in groups:
                groups[g] = []
                order.append(g)
            groups[g].append(r)
        grouped = []
        for g in order:
            out = {group_by: g}
            for key, c in cols.items():
                if c["kind"] != "text":
                    out[key] = _aggregate([r.get(key) for r in groups[g]], how)
            grouped.append(out)
        rows = grouped
        visible = {group_by} | {k for k, c in cols.items() if c["kind"] != "text"}
        cols = {k: c for k, c in cols.items() if k in visible}

    sort_by = params.get("sort_by")
    if sort_by not in cols and params.get("limit"):
        # "top N" with no sort chosen means the N largest, not the first N
        sort_by = params.get("_default_sort") if params.get("_default_sort") in cols else \
            next((k for k, c in cols.items() if c["kind"] != "text"), None)
    if sort_by in cols:
        desc = params.get("sort_dir", "desc") != "asc"
        if cols[sort_by]["kind"] == "text":
            rows = sorted(rows, key=lambda r: str(r.get(sort_by) or "").lower(), reverse=desc)
        else:
            rows = sorted(rows, key=lambda r: _dec(r.get(sort_by)), reverse=desc)

    others = []
    try:
        limit = int(params.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0 and len(rows) > limit:
        rows, others = rows[:limit], rows[limit:]
    return cols, rows, others


# ===========================================================================
# Components
# ===========================================================================

class MetricCardsComponent(ComponentSection):
    """KPI cards whose figures the designer chooses. ``cards`` is a list of
    ``{measure, label?, compare?, op?, measure_b?}``."""
    key = "metric_cards"
    title = "Key figures"

    def __init__(self, cards=None, key=None, title=None, layout=None, permission=None):
        super().__init__(key=key or "metric_cards", title=title if title is not None else "",
                         layout=layout, permission=permission)
        self._cards = [c for c in (cards or []) if isinstance(c, dict)]

    def _value(self, ctx, card):
        a = measure_value(ctx, card.get("measure"))
        op = card.get("op")
        if op in CALC_OPS and card.get("measure_b"):
            b = measure_value(ctx, card.get("measure_b"))
            if a is None or b is None:
                return None
            if op == "sub":
                return a - b
            if op == "add":
                return a + b
            if b == 0:
                return None
            if op == "div":
                return (a / b).quantize(Decimal("0.01"))
            if op == "pct":
                return (a / b * 100).quantize(Decimal("0.1"))
        return a

    def _unit(self, card):
        if card.get("op") == "pct":
            return "percent"
        if card.get("op") == "div":
            return "ratio"
        spec = MEASURES.get(card.get("measure"))
        return spec[2] if spec else "money"

    def render(self, ctx, filters):
        rows = []
        for card in self._cards:
            spec = MEASURES.get(card.get("measure"))
            if spec is None:
                continue
            label = (card.get("label") or "").strip()
            if not label:
                label = spec[0]
                if card.get("op") in CALC_OPS and MEASURES.get(card.get("measure_b")):
                    label = f"{spec[0]} {CALC_OPS[card['op']]} {MEASURES[card['measure_b']][0]}"
            value = self._value(ctx, card)
            unit = self._unit(card)
            cells = {"label": label, "value": value if value is not None else Decimal(0)}
            if value is None:
                cells["display"] = "—"
            elif unit == "percent":
                cells["display"] = f"{value:,.1f}%"
            elif unit == "ratio":
                cells["display"] = f"{value:,.2f}×"
            elif unit == "count":
                cells["display"] = f"{value:,.0f}"

            mode = card.get("compare")
            if mode in ("prior", "last_year") and value is not None:
                other_ctx = _shift_context(ctx, mode)
                prev = self._value(other_ctx, card) if other_ctx else None
                if prev is not None:
                    diff = value - prev
                    arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "■")
                    when = "prior period" if mode == "prior" else "last year"
                    if unit in ("percent", "ratio"):
                        cells["sub"] = f"{arrow} {abs(diff):,.1f} pts vs {when}"
                    elif prev:
                        pct = abs(diff) / abs(prev) * 100
                        cells["sub"] = f"{arrow} {pct:,.0f}% vs {when} ({_fmt_money(prev)})"
                    else:
                        cells["sub"] = f"{arrow} vs {when} (nil)"
            rows.append(Row(cells=cells))
        if not rows:
            return None
        return SectionData(key=self.key, title=self.title, kind="kpi",
                           columns=[Column("label", "Metric"),
                                    Column("value", "Value", numeric=True)],
                           rows=rows)


def _table_column(c):
    # only money is numeric: the renderers format numeric cells as money, so
    # counts and percentages travel as ready-formatted display strings
    return Column(c["key"], c["label"], numeric=c["kind"] == "money")


def _cell(v, kind):
    if kind == "percent":
        return f"{_dec(v):,.1f}%"
    if kind == "count":
        return f"{int(_dec(v)):,}"
    return v


class DataTableComponent(ComponentSection):
    """A table over a chosen dataset with chosen columns, conditions, grouping,
    sorting, a row limit and an optional total row."""
    key = "data_table"
    title = "Table"

    def __init__(self, dataset=None, columns=None, conditions=None, group_by="",
                 aggregate="sum", sort_by="", sort_dir="desc", limit=None,
                 show_total=True, note="", key=None, title=None, layout=None,
                 permission=None):
        ds = DATASETS.get(dataset)
        super().__init__(key=key or "data_table",
                         title=title or (ds["label"] if ds else "Table"),
                         layout=layout, permission=permission)
        self._p = {"dataset": dataset, "conditions": conditions or [],
                   "group_by": group_by, "aggregate": aggregate,
                   "sort_by": sort_by, "sort_dir": sort_dir, "limit": limit}
        self._columns = [c for c in (columns or []) if isinstance(c, str)]
        self._show_total = show_total not in (False, "false", "0", "", None)
        self._note = note or ""
        self.declared_metrics = (ds["metric"],) if ds else ()

    def render(self, ctx, filters):
        cols, rows, others = query_dataset(ctx, filters, self._p)
        if not cols:
            return None
        chosen = [k for k in self._columns if k in cols] or list(cols)
        if self._p.get("group_by") in cols and self._p["group_by"] not in chosen:
            chosen.insert(0, self._p["group_by"])
        columns = [_table_column(cols[k]) for k in chosen]
        out = [Row(cells={k: _cell(r.get(k), cols[k]["kind"]) for k in chosen}) for r in rows]
        total = None
        if self._show_total and rows:
            cells = {}
            first_text = next((k for k in chosen if cols[k]["kind"] == "text"), None)
            for k in chosen:
                if cols[k]["kind"] in ("money", "count"):
                    cells[k] = _cell(_sum_rows(rows, k), cols[k]["kind"])
                else:
                    cells[k] = ""
            if first_text:
                cells[first_text] = "Total"
            total = Row(cells=cells, emphasis=True)
        note = self._note
        if others:
            extra = f"Showing the top {len(rows)} of {len(rows) + len(others)} rows."
            note = f"{note} {extra}".strip()
        return SectionData(key=self.key, title=self.title, columns=columns,
                           rows=out, total=total, kind="table", note=note)


class DataChartComponent(ComponentSection):
    """A chart over a chosen dataset: one label column, one or more value
    columns, any of the CHART_TYPES; rows past the limit fold into "Other"."""
    key = "data_chart"
    title = "Chart"

    def __init__(self, dataset=None, chart_type="bar", label_column="",
                 value_columns=None, conditions=None, group_by="", aggregate="sum",
                 sort_by="", sort_dir="desc", limit=None, other=True,
                 show_legend=True, key=None, title=None, layout=None,
                 permission=None):
        ds = DATASETS.get(dataset)
        super().__init__(key=key or "data_chart",
                         title=title or (ds["label"] if ds else "Chart"),
                         layout=layout, permission=permission)
        self._p = {"dataset": dataset, "conditions": conditions or [],
                   "group_by": group_by, "aggregate": aggregate,
                   "sort_by": sort_by, "sort_dir": sort_dir, "limit": limit}
        self._type = chart_type if chart_type in CHART_TYPES else "bar"
        self._label = label_column
        self._values = [v for v in (value_columns or []) if isinstance(v, str)]
        self._other = other not in (False, "false", "0", "", None)
        self._legend = show_legend not in (False, "false", "0", "", None)
        self.declared_metrics = (ds["metric"],) if ds else ()

    def render(self, ctx, filters):
        p = dict(self._p)
        if self._values:
            p["_default_sort"] = self._values[0]
        cols, rows, others = query_dataset(ctx, filters, p)
        if not cols or not rows:
            return None
        label_col = self._label if self._label in cols else (
            self._p.get("group_by") if self._p.get("group_by") in cols else
            next((k for k, c in cols.items() if c["kind"] == "text"), None))
        values = [v for v in self._values if v in cols and cols[v]["kind"] != "text"]
        if not values:
            values = [next((k for k, c in cols.items() if c["kind"] != "text"), None)]
            values = [v for v in values if v]
        if not label_col or not values:
            return None
        pie = self._type in ("pie", "doughnut")
        if pie:
            values = values[:1]
        labels = [str(r.get(label_col) or "—") for r in rows]
        series = [[float(_dec(r.get(v))) for r in rows] for v in values]
        if others and self._other:
            labels.append("All others")
            for i, v in enumerate(values):
                series[i].append(float(_sum_rows(others, v)))

        ctype = {"hbar": "bar", "stacked": "stackedBar", "area": "line"}.get(self._type, self._type)
        datasets = []
        for i, v in enumerate(values):
            d = {"label": cols[v]["label"], "data": series[i]}
            if self._type == "area":
                d.update({"fill": True, "backgroundColor": PALETTE[i % len(PALETTE)] + "55",
                          "borderColor": PALETTE[i % len(PALETTE)]})
            datasets.append(d)
        options = {"plugins": {"legend": {"display": self._legend and (pie or len(values) > 1),
                                          "position": "bottom"}}}
        if self._type == "hbar":
            options["indexAxis"] = "y"
        spec = ChartSpec(self.key, ctype, labels, datasets, self.title,
                         options=options, metrics_used=list(self.declared_metrics))
        # the numbers behind the chart travel with it as columns/rows, so the
        # CSV and Excel exports (which can't draw) still carry the figures;
        # the HTML page draws the chart and ignores these rows
        columns = [Column("label", cols[label_col]["label"])] + [
            Column(v, cols[v]["label"], numeric=True) for v in values]
        table_rows = [Row(cells={"label": lbl, **{v: Decimal(str(series[i][j]))
                                                  for i, v in enumerate(values)}})
                      for j, lbl in enumerate(labels)]
        return SectionData(key=self.key, title=self.title, columns=columns,
                           rows=table_rows, kind="chart",
                           extra={"chart": spec.to_config(), "chart_type": ctype,
                                  "metrics_used_chart": spec.metrics_used})


# ===========================================================================
# Parameter validation (called by reports.services.designer)
# ===========================================================================

def _validate_dataset_params(params, *, chart=False):
    problems = []
    ds_key = params.get("dataset")
    if not ds_key:
        return ["choose the data to show"]
    if ds_key not in DATASETS:
        return [f"unknown data source '{ds_key}'"]
    cols = _columns_of(ds_key)

    def _known(name, label):
        v = params.get(name)
        if v not in (None, "") and v not in cols:
            problems.append(f"{label} '{v}' isn't a column of {DATASETS[ds_key]['label']}")

    for name in ("columns", "value_columns", "conditions"):
        if params.get(name) is not None and not isinstance(params.get(name), list):
            problems.append(f"'{name}' must be a list")
    if problems:
        return problems
    for c in params.get("columns") or []:
        if c not in cols:
            problems.append(f"column '{c}' isn't part of {DATASETS[ds_key]['label']}")
    for c in params.get("value_columns") or []:
        if c not in cols:
            problems.append(f"value '{c}' isn't part of {DATASETS[ds_key]['label']}")
        elif cols[c]["kind"] == "text":
            problems.append(f"'{cols[c]['label']}' is text and can't be charted as a value")
    _known("sort_by", "Sort column")
    _known("label_column", "Label column")
    gb = params.get("group_by")
    if gb not in (None, ""):
        if gb not in cols:
            problems.append(f"Group-by column '{gb}' isn't part of {DATASETS[ds_key]['label']}")
        elif cols[gb]["kind"] != "text":
            problems.append(f"group by a text column, not '{cols[gb]['label']}'")
    if params.get("aggregate") not in (None, "") and params["aggregate"] not in AGGREGATES:
        problems.append(f"unknown summary '{params['aggregate']}'")
    if params.get("sort_dir") not in (None, "", "asc", "desc"):
        problems.append("sort direction must be 'asc' or 'desc'")
    lim = params.get("limit")
    if lim not in (None, ""):
        try:
            if int(lim) < 0:
                raise ValueError
        except (TypeError, ValueError):
            problems.append("row limit must be a whole number")
    for i, cond in enumerate(params.get("conditions") or [], 1):
        if not isinstance(cond, dict):
            problems.append(f"condition {i} must be an object")
            continue
        if cond.get("column") not in cols:
            problems.append(f"condition {i}: choose a column")
        if cond.get("op", "eq") not in CONDITION_OPS:
            problems.append(f"condition {i}: unknown comparison '{cond.get('op')}'")
    if chart and params.get("chart_type") not in (None, "") and params["chart_type"] not in CHART_TYPES:
        problems.append(f"unknown chart type '{params['chart_type']}'")
    return problems


def validate_metric_cards(params):
    cards = params.get("cards")
    if not isinstance(cards, list) or not cards:
        return ["add at least one figure"]
    problems = []
    for i, c in enumerate(cards, 1):
        if not isinstance(c, dict):
            problems.append(f"card {i} must be an object")
            continue
        if c.get("measure") not in MEASURES:
            problems.append(f"card {i}: choose a figure" if not c.get("measure")
                            else f"card {i}: unknown figure '{c.get('measure')}'")
        if c.get("compare") not in (None, "", "prior", "last_year"):
            problems.append(f"card {i}: unknown comparison '{c.get('compare')}'")
        if c.get("op") not in (None, ""):
            if c["op"] not in CALC_OPS:
                problems.append(f"card {i}: unknown calculation '{c['op']}'")
            elif c.get("measure_b") not in MEASURES:
                problems.append(f"card {i}: choose the second figure for the calculation")
    return problems


def validate_data_table(params):
    return _validate_dataset_params(params)


def validate_data_chart(params):
    return _validate_dataset_params(params, chart=True)


def catalogue():
    """Everything the designer's editors need, as plain JSON."""
    groups = {}
    for key, (label, group, unit, _fn, basis) in MEASURES.items():
        groups.setdefault(group, []).append(
            {"key": key, "label": label, "unit": unit, "basis": basis})
    return {
        "measures": groups,
        "calc_ops": CALC_OPS,
        "compare": COMPARE_CHOICES,
        "datasets": [{"key": k, "label": d["label"], "description": d["description"],
                      "columns": d["columns"], "default_value": d.get("default_value")}
                     for k, d in DATASETS.items()],
        "condition_ops": CONDITION_OPS,
        "chart_types": CHART_TYPES,
        "aggregates": AGGREGATES,
    }


def _register():
    reg = component_registry
    if reg.has("metric_cards"):
        return
    reg.register("metric_cards", lambda **k: MetricCardsComponent(**k),
                 label="KPI cards (choose figures)", category="Build your own",
                 description="Pick any headline figures: income, tithe, balances, "
                             "assets, members. Compare with the prior period or "
                             "last year, or combine two figures (A − B, A as % of B).",
                 params_schema=[{"name": "cards", "label": "Figures",
                                 "kind": "cards", "required": True}],
                 validate_params=validate_metric_cards, unique_key=True)
    reg.register("data_table", lambda **k: DataTableComponent(**k),
                 label="Table (choose data)", category="Build your own",
                 description="Choose the data, the columns and their order; "
                             "filter rows, group and subtotal, sort, keep the top N.",
                 params_schema=[{"name": "dataset", "label": "Data",
                                 "kind": "query", "required": True}],
                 validate_params=validate_data_table, unique_key=True)
    reg.register("data_chart", lambda **k: DataChartComponent(**k),
                 label="Chart (choose data)", category="Build your own",
                 description="Bar, line, area, pie or doughnut chart of any data "
                             "source, with filtering, grouping and top-N.",
                 params_schema=[{"name": "dataset", "label": "Data",
                                 "kind": "query", "required": True}],
                 validate_params=validate_data_chart, unique_key=True)


_register()
