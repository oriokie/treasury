"""Expense, cash and bank pages on the report registry.

=========================  ===========================  =======================
Registry key               Legacy page                  Metric
=========================  ===========================  =======================
expenses_v2                /reports/expenses/           expense_analysis
income_expenditure_cash_v2 /reports/income-expenditure/ cash_income_expenditure
cash_book_v2               /reports/cashbook/           cash_book
daily_v2 / weekly_v2       /reports/daily/, /weekly/    income_expense_by_fund
cash_flow_monthly_v2       /reports/cash-flow/          cash_flow_by_month
reconciliation_v2          /reports/reconciliation/     bank_reconciliation_summary
bank_position_v2           /reports/bank-position/      bank_position_report
annual_v2                  /reports/annual/             annual_income_expenditure
forecast_v2                /reports/forecast/           cash_forecast
=========================  ===========================  =======================

Each metric is the service the legacy view now calls (the views' inline
calculations moved into ``reports.services.cash_reports`` once).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from core.reporting import Report, registry
from core.reporting.component_library import ChartComponent
from core.reporting.layout import LayoutMeta
from reports import registry_common as rc
from reports import report_actions as ra
from reports.registry_common import MetricTable


def _sum(items, key):
    return sum(((x[key] if isinstance(x, dict) else getattr(x, key)) or Decimal(0)
                for x in items), Decimal(0))


def _order(n, priority=100):
    return LayoutMeta(order=n, priority=priority)


# ---- Expenses ----------------------------------------------------------------

registry.register(Report(
    key="expenses_v2",
    title="Expenses",
    description="Approved and paid spending by fund (against its budget), by "
                "category and by claimant, with the claims still outstanding "
                "— the Expenses report on the report registry.",
    category="Expenses",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[
        MetricTable("expenses_by_fund", "Spending by fund", "expense_analysis",
                    columns=[rc.text("name", "Fund"), rc.money("total", "Spent"),
                             rc.money("budget", "Budget for the year")],
                    rows=lambda d, f: [{"name": r["name"], "total": r["total"],
                                        "budget": r["budget"] if r["budget"]
                                        is not None else ""}
                                       for r in d["by_dept"]],
                    total=lambda d, f: {"name": "TOTAL",
                                        "total": _sum(d["by_dept"], "total")},
                    note="Sub-account spending is counted under its parent "
                         "fund. Liability settlements are excluded.",
                    layout=_order(10)),
        MetricTable("expenses_by_category", "Spending by category",
                    "expense_analysis",
                    columns=[rc.text("category", "Category"),
                             rc.money("total", "Spent")],
                    rows=lambda d, f: [{"category": d["cat_labels"].get(
                        r["category"], r["category"]), "total": r["total"]}
                        for r in d["by_category"]],
                    total=lambda d, f: {"category": "TOTAL",
                                        "total": _sum(d["by_category"], "total")},
                    layout=_order(20, 90)),
        MetricTable("expenses_by_claimant", "Spending by claimant",
                    "expense_analysis",
                    columns=[rc.text("claimant", "Claimant"),
                             rc.money("total", "Spent")],
                    rows=lambda d, f: [{"claimant": r["claimant"],
                                        "total": r["total"]}
                                       for r in d["by_claimant"]],
                    total=lambda d, f: {"claimant": "TOTAL",
                                        "total": _sum(d["by_claimant"], "total")},
                    layout=_order(30, 80)),
        MetricTable("expenses_outstanding", "Claims outstanding",
                    "expense_analysis",
                    columns=[rc.date("date", "Date"), rc.text("fund", "Fund"),
                             rc.text("desc", "Description"),
                             rc.text("status", "Status"),
                             rc.money("amount", "Amount")],
                    rows=lambda d, f: [{
                        "date": x.date, "fund": x.department.name if x.department
                        else "", "desc": x.description,
                        "status": ("Unpaid at period end" if x.status == "PAID"
                                   else x.get_status_display()), "amount": x.amount,
                        "_url": rc.url("expense_detail", _args=[x.pk])}
                        for x in d["outstanding"]],
                    total=lambda d, f: {"date": "", "fund": "TOTAL",
                                        "amount": _sum(d["outstanding"], "amount")},
                    note="Claims dated through the period end and still unpaid "
                         "then, including earlier claims paid later.",
                    layout=_order(40, 70)),
    ],
))


# ---- Income & expenditure (cash) ---------------------------------------------

def _ie_statement(d, f):
    pairs = [("Income (local funds)", d["income"]),
             ("Less: expenditure", d["expense"]),
             ("Gain / (loss) on asset disposals", d["disposal_gain_loss"]),
             ("Surplus / (deficit)", d["net"], "grand")]
    if d["has_noncash"]:
        pairs += [("Non-cash items", None, "heading"),
                  ("Donated assets", d["donated_assets"]),
                  ("Depreciation", d["depreciation_charge"]),
                  ("Surplus after non-cash items", d["net_after_noncash"],
                   "grand")]
    pairs += [("Memorandum", None, "heading"),
              ("Trust funds collected (not income)", d["trust_collected"]),
              ("Capital purchases (not expenditure)", d["capital"]),
              ("Remittances to the field", d["remittances"])]
    return pairs


_IE_DRILLS = {"Income (local funds)": "ie_income",
              "Less: expenditure": "ie_expense",
              "Trust funds collected (not income)": "ie_trust",
              "Capital purchases (not expenditure)": "ie_capital",
              "Remittances to the field": "ie_remittances"}


def _ie_links(ctx, filters):
    """Each cash I&E line opens the drilldown of the entries that make it."""
    q = rc.period_query(ctx)
    return {label: rc.url("report_drill", _args=[key], **q)
            for label, key in _IE_DRILLS.items()}


class _DonatedAssets(MetricTable):
    """Assets donated in kind — only when there are any."""

    def render(self, ctx, filters):
        sd = super().render(ctx, filters)
        return sd if sd.rows else None


registry.register(Report(
    key="income_expenditure_cash_v2",
    accounting=True,
    title="Income & expenditure (cash)",
    description="Local income against expenditure for the period on a cash "
                "basis, with non-cash items and the trust, capital and "
                "remittance memoranda — the Income & Expenditure page on the "
                "report registry.",
    category="Statements",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[
        MetricTable("ie_cash_statement", "Income & expenditure",
                    "cash_income_expenditure", kind="keyvalue",
                    rows=_ie_statement, links=_ie_links,
                    note="Trust money is collected for the field and is a "
                         "liability, not income; capital purchases are assets. "
                         "Both are shown as memoranda.", layout=_order(10)),
        _DonatedAssets("ie_donated_assets", "Donated assets",
                       "cash_income_expenditure",
                       columns=[rc.date("date", "Date"),
                                rc.text("asset", "Asset"),
                                rc.text("donor", "Donor"),
                                rc.text("fund", "Fund"),
                                rc.money("amount", "Value")],
                       rows=lambda d, f: [{
                           "date": a["date"] if isinstance(a, dict) else a.date,
                           "asset": _attr(a, "asset", "name"),
                           "donor": _attr(a, "donor_name"),
                           "fund": _attr(a, "fund", "name"),
                           "amount": _attr(a, "amount")}
                           for a in d["donated_assets_detail"]],
                       total=lambda d, f: {"asset": "TOTAL",
                                           "amount": d["donated_assets"]},
                       layout=_order(20, 60)),
    ],
))


def _attr(obj, *path):
    for p in path:
        if obj is None:
            return ""
        obj = obj.get(p) if isinstance(obj, dict) else getattr(obj, p, None)
    return "" if obj is None else obj


# ---- Cash book -------------------------------------------------------------

registry.register(Report(
    key="cash_book_v2",
    title="Cash book",
    description="Follow receipts and payments from the opening balance "
                "to the closing balance for the selected period.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[MetricTable(
        "cash_book_entries", "Cash book", "cash_book",
        columns=[rc.date("date", "Date"), rc.text("desc", "Description"),
                 rc.money("credit", "Receipts"), rc.money("debit", "Payments"),
                 rc.money("balance", "Balance")],
        rows=lambda d, f: [{"date": x["date"], "desc": x["desc"],
                            "credit": x["credit"] or "",
                            "debit": x["debit"] or "",
                            "balance": x["balance"]} for x in d["entries"]],
        total=lambda d, f: {"desc": "Closing balance",
                            "credit": _sum(d["entries"], "credit"),
                            "debit": _sum(d["entries"], "debit"),
                            "balance": d["closing"]},
        note="The previous closing balance carries forward automatically. "
             "Receipts exclude bank lines already counted on an envelope. "
             "Payments include approved and paid expenses.")],
))


# ---- Daily and weekly summaries ---------------------------------------------

def income_expense_sections():
    """Income by fund, expenses by fund and the totals — shared by the daily
    and weekly summaries."""
    def fund_table(key, title, side):
        return MetricTable(
            key, title, "income_expense_by_fund",
            columns=[rc.text("fund", "Fund"), rc.money("amount", "Amount")],
            rows=lambda d, f: [{"fund": r["department__name"] or "—",
                                "amount": r["t"]} for r in d[side]],
            total=lambda d, f: {"fund": "TOTAL",
                                "amount": d["total_" + side]},
            layout=_order(20 if side == "income" else 30, 90))
    return [
        MetricTable("income_expense_totals", "Summary", "income_expense_by_fund",
                    kind="keyvalue",
                    rows=lambda d, f: [("Income", d["total_income"]),
                                       ("Expenses", d["total_expense"]),
                                       ("Net", d["net"], "grand")],
                    note="Income includes active confirmed and unconfirmed receipts. "
                         "It excludes reversals, bank memos, deposits of counted cash "
                         "and refunds already deducted from approved or paid expenses.",
                    layout=_order(10)),
        fund_table("income_by_fund", "Income by fund", "income"),
        fund_table("expense_by_fund", "Expenses by fund", "expense"),
    ]


def _today(today):
    return today, today


def _this_week(today):
    from reports.services.cash_reports import sabbath_week
    return sabbath_week(today)


def _week_span(d):
    from reports.services.cash_reports import sabbath_week
    return sabbath_week(d)


registry.register(Report(
    key="daily_v2",
    title="Daily summary",
    description="Income and expenses by fund for one day — the Daily Summary "
                "on the report registry.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    default_period=_today,
    resolve_period=rc.date_filter_period("date"),
    filters=[rc.date_filter("date", "Day")],
    xlsx_sheets="single",
    sections=income_expense_sections(),
))

registry.register(Report(
    key="weekly_v2",
    title="Weekly summary",
    description="Income and expenses by fund for the Sunday-to-Sabbath week "
                "containing the chosen date — the Weekly Summary on the "
                "report registry.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    default_period=_this_week,
    resolve_period=rc.date_filter_period("date", _week_span),
    filters=[rc.date_filter("date", "Any day in the week")],
    xlsx_sheets="single",
    sections=income_expense_sections(),
))


# ---- Cash flow by month ------------------------------------------------------

registry.register(Report(
    key="cash_flow_monthly_v2",
    title="Cash flow by month",
    description="Income in, spending out, net and running total for each "
                "month of a year — the monthly Cash Flow page on the report "
                "registry.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    default_period=rc.whole_year,
    filters=[rc.year_filter()],
    sections=[MetricTable(
        "cash_flow_months", lambda d, f: "Cash flow by month",
        "cash_flow_by_month",
        args=lambda ctx, f: {"year": (ctx.start or dt.date.today()).year},
        columns=[rc.text("month", "Month"), rc.money("inflow", "Inflow"),
                 rc.money("outflow", "Outflow"), rc.money("net", "Net"),
                 rc.money("running", "Running total")],
        rows=lambda d, f: [{k: r[k] for k in
                            ("month", "inflow", "outflow", "net", "running")}
                           for r in d["rows"]],
        total=lambda d, f: {"month": "TOTAL", "inflow": d["tot_in"],
                            "outflow": d["tot_out"],
                            "net": d["tot_in"] - d["tot_out"]},
        note="Read by calendar year: the year of the period's start date.")],
))


# ---- Reconciliation ----------------------------------------------------------

def _recon_pairs(d, f):
    pairs = [("Bank credits in the period", d["ledger_credits"]),
             ("Bank debits in the period", d["ledger_debits"])]
    rec = d.get("rec")
    if rec:
        pairs += [(f"Latest reconciliation — {rec.statement_date:%d %b %Y}",
                   None, "heading"),
                  ("Balance per bank statement", rec.bank_balance),
                  ("Add: adjustments", d["rec_add_total"]),
                  ("Less: adjustments", d["rec_sub_total"]),
                  ("Computed book balance", d["rec_computed_book"], "subtotal")]
        if rec.book_balance is None:
            pairs.append(("Cash book balance not entered", None, "heading"))
        else:
            pairs += [("Balance per cash book", rec.book_balance),
                      ("Variance", d["rec_variance"], "grand")]
    else:
        pairs.append(("No reconciliation through this date", None, "heading"))
    return pairs


def _recon_items(d, f):
    for effect, key in (("Add", "rec_adds"), ("Less", "rec_subs")):
        for i in d.get(key) or []:
            yield {"effect": effect, "desc": i.description, "amount": i.amount}


registry.register(Report(
    key="reconciliation_v2",
    title="Bank reconciliation",
    description="Compare bank activity and items in review with the latest "
                "reconciliation dated on or before the period end.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    default_period=rc.month_to_date,
    resolve_period=rc.date_filter_period("as_of", rc.year_to_date),
    sections=[
        MetricTable("reconciliation_summary", "Reconciliation",
                    "bank_reconciliation_summary", kind="keyvalue",
                    rows=_recon_pairs, layout=_order(10)),
        MetricTable("reconciliation_items", "Reconciling items",
                    "bank_reconciliation_summary",
                    columns=[rc.text("effect", "Effect"),
                             rc.text("desc", "Description"),
                             rc.money("amount", "Amount")],
                    rows=_recon_items, layout=_order(20, 80)),
        MetricTable("reconciliation_review", "Bank lines in review",
                    "bank_reconciliation_summary",
                    columns=[rc.date("date", "Date"), rc.text("payer", "Payer"),
                             rc.text("ref", "Reference"),
                             rc.money("amount", "Amount")],
                    rows=lambda d, f: [{"date": t.date, "payer": t.payer_name,
                                        "ref": t.reference, "amount": t.amount}
                                       for t in d["unreconciled"]],
                    total=lambda d, f: {"payer": "TOTAL",
                                        "amount": _sum(d["unreconciled"],
                                                       "amount")},
                    layout=_order(30, 70)),
    ],
))


# ---- Bank position -----------------------------------------------------------

def _bank_pairs(d, f):
    pairs = [("Opening bank balance", d["opening"]),
             ("Add: bank receipts", d["bank_credits"]),
             ("Less: bank payments / debits", d["bank_debits"]),
             ("Less: bank-paid expenses (not on a debit row)",
              d["bank_expenses"]),
             ("System bank balance", d["system_balance"], "subtotal")]
    # the bank's own figure, named by where it came from: the live feed and
    # the imported register are both the bank's word, so say which
    source = {"live": "Bank balance from the live feed",
              "register": "Bank balance per the register"}.get(
        d.get("balance_source"), "Bank statement closing balance")
    pairs.append((source, d["statement_balance"]))
    cleared = d.get("cleared_balance")
    if cleared is not None and cleared != d["statement_balance"]:
        pairs.append(("Of which cleared and available", cleared))
    pairs.append(("Difference", d["difference"], "grand"))
    if d.get("live_balance"):
        pairs += [("Live cleared balance (bank feed)", d["live_balance"]["balance"]),
                  ("Difference from live balance", d["live_difference"])]
    return pairs


registry.register(Report(
    key="bank_position_v2",
    actions_template="reports/actions/bank_position.html",
    actions=ra.bank_position,
    title="Bank position",
    description="Compare the bank balance in Treasury with the latest bank "
                "figure on or before the period end and review any difference.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    default_period=_today,
    resolve_period=rc.date_filter_period("as_of"),
    sections=[
        MetricTable("bank_position_summary", "Bank position",
                    "bank_position_report", kind="keyvalue", rows=_bank_pairs,
                    note=lambda d, f: d.get("balance_note") or "",
                    layout=_order(10)),
        MetricTable("bank_position_suspects", "Lines that may explain a gap",
                    "bank_position_report",
                    columns=[rc.date("date", "Date"), rc.text("payer", "Payer"),
                             rc.text("ref", "Reference"), rc.text("why", "Why"),
                             rc.money("amount", "Amount")],
                    rows=lambda d, f: [{k: s[k] for k in
                                        ("date", "payer", "ref", "why", "amount")}
                                       for s in d["suspects"]],
                    layout=_order(20, 70)),
    ],
))


# ---- Annual summary ----------------------------------------------------------

registry.register(Report(
    key="annual_v2",
    actions_template="reports/actions/annual.html",
    title="Annual summary",
    description="Income and expenditure for every year on record, the "
                "historical reference years and monthly seasonality — the "
                "Annual Summary on the report registry.",
    category="Statements",
    permission=rc.can_view_reports,
    period_from_request=False,
    sections=[
        MetricTable("annual_years", "Income and expenditure by year",
                    "annual_income_expenditure",
                    columns=[rc.Column("year", "Year", fmt="id"),
                             rc.money("income", "Income"),
                             rc.money("expense", "Expenditure"),
                             rc.money("net", "Net")],
                    rows=lambda d, f: [dict(r) for r in d["rows"]],
                    layout=_order(10)),
        MetricTable("annual_historical", "Historical years",
                    "annual_income_expenditure",
                    columns=[rc.Column("year", "Year", fmt="id"),
                             rc.money("collection", "Collection"),
                             rc.money("trust", "Trust fund"),
                             rc.money("expenditure", "Expenditure")],
                    rows=lambda d, f: [{"year": h.year,
                                        "collection": h.collection,
                                        "trust": h.trust_fund,
                                        "expenditure": h.expenditure}
                                       for h in d["historical"]],
                    layout=_order(20, 70)),
        MetricTable("annual_seasonality", "Average by month (historical)",
                    "annual_income_expenditure",
                    columns=[rc.text("month", "Month"),
                             rc.money("collection", "Collection"),
                             rc.money("trust", "Trust fund"),
                             rc.money("expenditure", "Expenditure")],
                    rows=lambda d, f: [] if not d["has_season"] else [
                        {"month": m, "collection": c, "trust": t,
                         "expenditure": x} for m, c, t, x in zip(
                            d["season"]["labels"], d["season"]["collection"],
                            d["season"]["trust"], d["season"]["expenditure"])],
                    layout=_order(30, 60)),
    ],
))


# ---- Forecast ---------------------------------------------------------------

_FORECAST_LINES = (("opening", "Cash now"), ("proj_giving", "Expected giving"),
                   ("pledge_in", "Pledges due"),
                   ("recurring", "Recurring spending"),
                   ("discretionary", "Other spending (run-rate)"),
                   ("proj_spend", "Total spending"),
                   ("projected", "Projected position"),
                   ("net", "Change"))


def _forecast_columns(d, f):
    return [rc.text("line", "")] + [rc.money(f"h{i}", label)
                                    for i, label in enumerate(d)]


def _forecast_rows(d, f):
    for key, label in _FORECAST_LINES:
        cells = {"line": label}
        cells.update({f"h{i}": h[key] for i, h in enumerate(d.values())})
        if key in ("proj_spend", "projected"):
            cells["_level"] = "subtotal" if key == "proj_spend" else "grand"
        yield cells


def _forecast_chart(ctx):
    """The projected position now and at each horizon — the old page's chart.
    Each point is the horizon's own figure; nothing is recomputed here."""
    from core.reporting.charts import ChartSpec
    h = ctx.metric("cash_forecast")
    if not h:
        return None
    first = next(iter(h.values()))
    labels = ["Now"] + list(h)
    values = [float(first["opening"])] + [float(x["projected"]) for x in h.values()]
    return ChartSpec(key="forecast_chart", chart_type="line", labels=labels,
                     datasets=[{"label": "Projected cash", "data": values,
                                "fill": True}],
                     title="Projected position", metrics_used=["cash_forecast"])


registry.register(Report(
    key="forecast_v2",
    title="Cash forecast",
    description="Projected cash position in 30 days, a quarter and a year "
                "from the giving run-rate, pledges due and expected spending "
                "— the Cash Forecast on the report registry.",
    category="Cash & bank",
    permission=rc.can_view_reports,
    period_from_request=False,
    sections=[ChartComponent(_forecast_chart, key="forecastChart",
                             title="Projected position", layout=_order(5, 80)),
              MetricTable("forecast_horizons", "Forecast", "cash_forecast",
                          columns=_forecast_columns, rows=_forecast_rows,
                          note="Giving and other spending are projected from "
                               "the last six months; recurring expenses and "
                               "pledges from their schedules.",
                          layout=_order(10))],
))
