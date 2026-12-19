"""Trust and remittance pages on the report registry.

* ``trust_v2``                — /reports/trust/
* ``remittance_v2``           — /reports/remittance/ (read-only; remitting
                                stays on the legacy page's form)
* ``conference_v2``           — /reports/conference/
* ``remittance_dashboard_v2`` — /reports/trust/remittance/

All four read ``trust_summary`` (or ``remittance_dashboard``, built on it)
through the shared ReportContext, the same service the legacy pages call. One
parameterised table, :func:`trust_table`, serves the first three with the
columns each page shows.
"""
from __future__ import annotations

import calendar
import datetime as dt

from core.reporting import Report, registry
from core.reporting.layout import LayoutMeta
from reports import registry_common as rc
from reports import report_actions as ra
from reports.registry_common import MetricTable

#: (row key, column label) — every trust column a page may show
TRUST_COLUMNS = {
    "collected": "Collected",
    "remitted": "Remitted",
    "to_remit": "Outstanding to remit (receipted)",
    "unreceipted": "Unreceipted (pending)",
    "total_liability": "Total trust liability",
}


def trust_table(key, title, keys, note="", order=20):
    """Per trust fund, the chosen ``trust_summary`` columns plus their total."""
    from reports.services.balances import sum_columns

    def rows(data, f):
        for r in data:
            cells = {"fund": r["department"].name}
            cells.update({k: r[k] for k in keys})
            yield cells

    def total(data, f):
        return {"fund": "TOTAL", **sum_columns(data, *keys)}

    return MetricTable(
        key, title, "trust_summary",
        columns=[rc.text("fund", "Trust fund")]
        + [rc.money(k, TRUST_COLUMNS[k]) for k in keys],
        rows=rows, total=total, note=note,
        layout=LayoutMeta(order=order, priority=100))


TRUST_NOTE = ("Only receipted trust money is a firm amount to remit; money not "
              "yet receipted is shown on its own line until it is.")

registry.register(Report(
    key="trust_v2",
    actions_template="reports/actions/trust.html",
    title="Trust funds",
    description="Trust collected, remitted and still to remit per fund, with "
                "the recent remittance batches — the Trust Funds page on the "
                "report registry.",
    category="Trust",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[
        trust_table("trust_funds", "Trust funds", list(TRUST_COLUMNS),
                    note=TRUST_NOTE),
        MetricTable(
            "remittance_batches", "Recent remittance batches",
            "remittance_batches_recent", args=lambda ctx, f: {"limit": 25},
            columns=[rc.text("ref", "Batch"), rc.date("date", "Date"),
                     rc.text("status", "Status"),
                     rc.text("period", "Period"),
                     rc.money("amount", "Amount")],
            rows=lambda data, f: [{
                "ref": str(b), "date": b.date,
                "status": b.get_status_display(),
                "period": (f"{b.period_start:%d %b %Y} – {b.period_end:%d %b %Y}"
                           if b.period_start and b.period_end else ""),
                "amount": b.total_amount,
                "_url": rc.url("remittance_batch_detail", _args=[b.pk])}
                for b in data],
            layout=LayoutMeta(order=30, priority=60)),
    ],
))

registry.register(Report(
    key="remittance_v2",
    actions_template="reports/actions/remit.html",
    actions=ra.remit,
    title="Remittance due",
    description="What each trust fund still owes the field for the period — "
                "the Remittance page on the report registry. Recording the "
                "remittance itself stays on the Remittance page.",
    category="Trust",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[trust_table("remittance_due", "To remit",
                          ["to_remit", "unreceipted"], note=TRUST_NOTE)],
))

registry.register(Report(
    key="conference_v2",
    title="Conference submission",
    description="Trust collected, remitted and outstanding per fund for the "
                "conference — the Conference Submission on the report "
                "registry.",
    category="Trust",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[trust_table("conference_trust", "Trust funds",
                          list(TRUST_COLUMNS))],
))


# ---- Remittance dashboard ---------------------------------------------------

def _dashboard_period(request):
    """?month=YYYY-MM (the legacy dashboard's picker) → that month."""
    raw = request.GET.get("month") or ""
    if "-" not in raw:
        return None
    try:
        y, m = (int(x) for x in raw.split("-"))
        return dt.date(y, m, 1), dt.date(y, m, calendar.monthrange(y, m)[1])
    except (TypeError, ValueError):
        return None


def _dashboard_total(data, f):
    from reports.services.balances import sum_columns
    t = sum_columns(data, "collected", "remitted", "outstanding", "unreceipted")
    return {"fund": "TOTAL", **t,
            "days": max([r["days"] for r in data], default=0)}


registry.register(Report(
    key="remittance_dashboard_v2",
    title="Remittance dashboard",
    description="Collected, remitted and outstanding per trust fund with how "
                "long the oldest unremitted money has waited — the "
                "Remittance Dashboard on the report registry. With no dates "
                "it covers the whole history, as the dashboard does.",
    category="Trust",
    permission=rc.can_view_reports,
    default_period=rc.all_time,
    resolve_period=_dashboard_period,
    sections=[MetricTable(
        "remittance_position", "Remittance position", "remittance_dashboard",
        columns=[rc.text("fund", "Trust fund"), rc.money("collected", "Collected"),
                 rc.money("remitted", "Remitted"),
                 rc.money("outstanding", "Outstanding"),
                 rc.money("unreceipted", "Unreceipted"),
                 rc.count("days", "Days outstanding")],
        rows=lambda data, f: [{
            "fund": r["department"].name, "collected": r["collected"],
            "remitted": r["remitted"], "outstanding": r["outstanding"],
            "unreceipted": r["unreceipted"], "days": r["days"]} for r in data],
        total=_dashboard_total,
        note="Days outstanding: how long the oldest receipted, unremitted "
             "trust money in each fund has waited.")],
))
