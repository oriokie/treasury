"""Budget pages on the report registry.

* ``budget_board_v2``     — /reports/budget-board/      (``board_budget``)
* ``budget_document_v2``  — /reports/budget-document/   (``budget_document``)
* ``budget_review_v2``    — /reports/budget-review/     (``budget_review``)
* ``budget_estimates_v2`` — /reports/budget-estimates/  (``budget_estimates``)

Budgets are read by year: pick a year (or any period; the year of its start
date is used). The budget document, review and estimates already have their
own multi-sheet workbooks; the registry versions serve exactly those, from
``reports.services.budget_documents`` (shared with the legacy pages), as was
done for the signed envelope summary. The board budget uses the shared Excel
builder.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from core.reporting import Report, SectionData, registry
from core.reporting.layout import LayoutMeta
from reports import registry_common as rc
from reports import report_actions as ra
from reports.registry_common import MetricTable


def _year(ctx):
    return (ctx.start or dt.date.today()).year


def _order(n, priority=100):
    return LayoutMeta(order=n, priority=priority)


def _pct(v):
    return round(float(v), 1) if v is not None else ""


# ---- Board budget summary ---------------------------------------------------

registry.register(Report(
    key="budget_board_v2",
    title="Board budget summary",
    description="Each department's budget by source of funds with the prior "
                "year beside it — the Board Budget Summary on the report "
                "registry.",
    category="Budget",
    permission=rc.can_view_reports,
    default_period=rc.whole_year,
    filters=[rc.year_filter()],
    sections=[MetricTable(
        "board_budget", lambda d, f: "Budget by source of funds",
        "board_budget", args=lambda ctx, f: {"year": _year(ctx)},
        columns=lambda d, f: [
            rc.text("dept", "Department"), rc.text("trust", "Trust?"),
            rc.money("own", "Own funds"), rc.money("lcb", "Local Church Budget"),
            rc.money("other", "Other funds"), rc.money("total", "Total budget"),
            rc.money("prior", "Prior year total")],
        rows=lambda d, f: [{"dept": r["dept"].name,
                            "trust": "Yes" if r["is_trust"] else "No",
                            "own": r["own"], "lcb": r["lcb"],
                            "other": r["other"], "total": r["total"],
                            "prior": r["prior"]} for r in d["rows"]],
        total=lambda d, f: {"dept": "TOTAL", "own": d["totals"]["own"],
                            "lcb": d["totals"]["lcb"],
                            "other": d["totals"]["other"],
                            "total": d["totals"]["budget"],
                            "prior": d["totals"]["prior"]})],
))


# ---- Budget document --------------------------------------------------------

def _doc_args(ctx, f):
    return {"year": _year(ctx)}


def _plan_summary_rows(d, f):
    for r in d["rows"]:
        yield {"fund": r["dept"].name, "bf": r["bf"],
               "income": r["income_total"], "expense": r["expense_total"],
               "support": r["net_support"], "balance": r["balance"]}


def _quarter_table(key, title, kind, order):
    return MetricTable(
        key, title, "budget_document", args=_doc_args,
        columns=[rc.text("fund", "Fund")]
        + [rc.money(f"q{i}", f"Q{i}") for i in range(1, 5)]
        + [rc.money("total", "Total")],
        rows=lambda d, f: [{"fund": r["dept"].name,
                            **{f"q{i}": v for i, v in enumerate(r[f"{kind}_q"], 1)},
                            "total": r[f"{kind}_total"]} for r in d["rows"]],
        total=lambda d, f: {"fund": "TOTAL",
                            **{f"q{i}": v for i, v in
                               enumerate(d["totals"][f"{kind}_q"], 1)},
                            "total": d["totals"][f"{kind}_total"]},
        layout=_order(order, 80))


def _budget_document_xlsx(rendered, request):
    """The budget workbook — the legacy page's download, from the shared
    service."""
    from reports.services.budget_documents import budget_document_xlsx
    return budget_document_xlsx(rendered.context.metric(
        "budget_document", year=_year(rendered.context)))


registry.register(Report(
    key="budget_document_v2",
    title="Budget document",
    description="The year's budget by fund, quarter and month, the month-end "
                "cash position and last year's actuals beside the plan — the "
                "Budget Document on the report registry, with its workbook.",
    category="Budget",
    permission=rc.can_view_reports,
    default_period=rc.whole_year,
    filters=[rc.year_filter()],
    exporters={"xlsx": _budget_document_xlsx},
    sections=[
        MetricTable("budget_summary", "Summary by fund", "budget_document",
                    args=_doc_args,
                    columns=[rc.text("fund", "Fund"), rc.money("bf", "B/F"),
                             rc.money("income", "Projected income"),
                             rc.money("expense", "Projected expenses"),
                             rc.money("support", "Support (net)"),
                             rc.money("balance", "Projected balance")],
                    rows=_plan_summary_rows,
                    total=lambda d, f: {
                        "fund": "TOTAL", "bf": d["totals"]["bf"],
                        "income": d["totals"]["income_total"],
                        "expense": d["totals"]["expense_total"],
                        "support": sum((r["net_support"] for r in d["rows"]),
                                       Decimal(0)),
                        "balance": d["totals"]["balance"]},
                    layout=_order(10)),
        _quarter_table("budget_income_q", "Projected income by quarter",
                       "income", 20),
        _quarter_table("budget_expense_q", "Projected expenses by quarter",
                       "expense", 30),
        MetricTable("budget_cash", "Month-end cash position", "budget_document",
                    args=_doc_args,
                    columns=[rc.text("month", "Month"),
                             rc.money("income", "Income"),
                             rc.money("expense", "Expenses"),
                             rc.money("net", "Net"),
                             rc.money("closing", "Month-end position")],
                    rows=lambda d, f: [{k: c[k] for k in
                                        ("month", "income", "expense", "net",
                                         "closing")}
                                       for c in d["plan"]["cash"]],
                    layout=_order(40, 70)),
        MetricTable("budget_compare", "Last year's actuals beside this year's plan",
                    "budget_document", args=_doc_args,
                    columns=[rc.text("fund", "Fund"),
                             rc.money("prev_income", "Last year income"),
                             rc.money("income", "Planned income"),
                             rc.money("prev_expense", "Last year expenses"),
                             rc.money("expense", "Planned expenses")],
                    rows=lambda d, f: [] if not d["has_prev"] else [
                        {"fund": c["dept"].name,
                         "prev_income": c["prev_income"], "income": c["income"],
                         "prev_expense": c["prev_expense"],
                         "expense": c["expense"]} for c in d["compare"]],
                    layout=_order(50, 60)),
    ],
))


# ---- Budget review ---------------------------------------------------------

def _review_args(ctx, f):
    year = _year(ctx)
    as_at = f.get("as_of") or min(dt.date.today(), dt.date(year, 12, 31))
    return {"year": year, "as_at": as_at, "fund_id": f.get("fund") or None}


class _Takeaways(MetricTable):
    def render(self, ctx, filters):
        d = ctx.metric(self.metric, **self._args(ctx, filters))
        text = "\n\n".join(d["takeaways"])
        if not text:
            return None
        return SectionData(key=self.key, title=self.title, columns=[], rows=[],
                           kind="commentary", extra={"text": text})


def _budget_review_xlsx(rendered, request):
    from core.models import SiteConfig
    from reports.services.budget_documents import budget_review_xlsx
    d = rendered.context.metric("budget_review",
                                **_review_args(rendered.context,
                                               rendered.filters))
    return budget_review_xlsx({"d": d, "t": d["totals"],
                               "church": SiteConfig.get().church_name})


def _review_columns(d, f):
    m = d["month_label"]
    return [rc.text("fund", "Fund"),
            rc.money("proj_income", "Projected income"),
            rc.money("ytd_income", f"Planned {m}"),
            rc.money("income", "Actual income"),
            rc.percent("pct_income", "% of year"),
            rc.money("proj_expense", "Projected expenses"),
            rc.money("ytd_expense", f"Planned {m}"),
            rc.money("expense", "Actual expenses"),
            rc.percent("pct_expense", "% of year")]


_REVIEW_KEYS = ("proj_income", "ytd_income", "income", "proj_expense",
                "ytd_expense", "expense")

registry.register(Report(
    key="budget_review_v2",
    title="Budget review",
    description="Projected against actual income and expenses per fund as at "
                "any date, with balances against the budgeted closing and the "
                "key takeaways — the Budget Review on the report registry, "
                "with its workbook.",
    category="Budget",
    permission=rc.can_view_reports,
    default_period=rc.whole_year,
    filters=[rc.year_filter(), rc.as_of_filter("As at"), rc.fund_filter()],
    exporters={"xlsx": _budget_review_xlsx},
    sections=[
        MetricTable("review_projected_actual", "Projected vs actual",
                    "budget_review", args=_review_args,
                    columns=_review_columns,
                    rows=lambda d, f: [{
                        "fund": r["dept"].name,
                        **{k: r[k] for k in _REVIEW_KEYS},
                        "pct_income": _pct(r["pct_income"]),
                        "pct_expense": _pct(r["pct_expense"])} for r in d["rows"]],
                    total=lambda d, f: {
                        "fund": "TOTAL", **{k: d["totals"][k] for k in _REVIEW_KEYS},
                        "pct_income": _pct(d["totals"]["pct_income"]),
                        "pct_expense": _pct(d["totals"]["pct_expense"])},
                    layout=_order(10)),
        MetricTable("review_balances", "Balances", "budget_review",
                    args=_review_args,
                    columns=[rc.text("fund", "Fund"), rc.money("opening", "B/F"),
                             rc.money("income", "Actual income"),
                             rc.money("expense", "Actual expenses"),
                             rc.money("transfers", "Transfers (net)"),
                             rc.money("closing", "Closing"),
                             rc.money("budgeted_closing", "Budgeted closing")],
                    rows=lambda d, f: [{"fund": r["dept"].name,
                                        **{k: r[k] for k in
                                           ("opening", "income", "expense",
                                            "transfers", "closing",
                                            "budgeted_closing")}}
                                       for r in d["rows"]],
                    total=lambda d, f: {"fund": "TOTAL",
                                        **{k: d["totals"][k] for k in
                                           ("opening", "income", "expense",
                                            "transfers", "closing",
                                            "budgeted_closing")}},
                    layout=_order(20, 80)),
        _Takeaways("review_takeaways", "Key takeaways", "budget_review",
                   args=_review_args, layout=_order(30, 60)),
    ],
))


# ---- Budget estimates -------------------------------------------------------

def _estimate_args(ctx, f):
    return {"year": _year(ctx), "as_at": f.get("as_of") or None}


def _budget_estimates_xlsx(rendered, request):
    from core.models import SiteConfig
    from reports.services.budget_documents import budget_estimates_xlsx
    d = rendered.context.metric("budget_estimates",
                                **_estimate_args(rendered.context,
                                                 rendered.filters))
    return budget_estimates_xlsx({"d": d, "t": d["totals"],
                                  "church": SiteConfig.get().church_name})


_ESTIMATE_KEYS = ("prev_income", "budget_income", "outturn_income",
                  "suggest_income", "prev_expense", "budget_expense",
                  "outturn_expense", "suggest_expense", "bf_next",
                  "suggest_balance")


def _estimate_columns(d, f):
    y, ny = d["year"], d["next_year"]
    return [rc.text("fund", "Fund"),
            rc.money("prev_income", f"{y - 1} actual income"),
            rc.money("budget_income", f"{y} budget income"),
            rc.money("outturn_income", f"{y} expected income"),
            rc.money("suggest_income", f"{ny} suggested income"),
            rc.money("prev_expense", f"{y - 1} actual expenses"),
            rc.money("budget_expense", f"{y} budget expenses"),
            rc.money("outturn_expense", f"{y} expected expenses"),
            rc.money("suggest_expense", f"{ny} suggested expenses"),
            rc.money("bf_next", f"B/F 1 Jan {ny}"),
            rc.money("suggest_balance", f"{ny} balance at suggestions")]


registry.register(Report(
    key="budget_estimates_v2",
    actions_template="reports/actions/budget_estimates.html",
    actions=ra.budget_estimates,
    title="Budget estimates",
    description="This year's budget, actuals and expected outturn per fund "
                "beside last year, with a suggested estimate for next year — "
                "the Budget Estimates on the report registry, with its "
                "workbook.",
    category="Budget",
    permission=rc.can_view_reports,
    default_period=rc.whole_year,
    filters=[rc.year_filter(), rc.as_of_filter("As at")],
    exporters={"xlsx": _budget_estimates_xlsx},
    sections=[MetricTable(
        "budget_estimates", lambda d, f: f"Estimates for {d['next_year']}",
        "budget_estimates", args=_estimate_args, columns=_estimate_columns,
        rows=lambda d, f: [{"fund": r["dept"].name,
                            **{k: r[k] for k in _ESTIMATE_KEYS}}
                           for r in d["rows"]],
        total=lambda d, f: {"fund": "TOTAL",
                            **{k: d["totals"][k] for k in _ESTIMATE_KEYS}})],
))
