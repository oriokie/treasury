"""Registry versions of the Collections Summary and the Envelope Offering
Summary.

Both are composed on the Generic Report Engine and read every figure through
the shared ``ReportContext`` from a registered metric:

* ``collections_summary_v2`` — ``collections_summary_monthly``
* ``envelope_summary_v2``    — ``envelope_offering_summary``

Each metric's authoritative implementation is the service the legacy page
already uses (``reports.services.monthly`` / ``reports.services.envelope_reports``),
so the figures are the legacy pages' figures for the same dates. The legacy
pages (``/reports/collections-summary/``, ``/reports/envelopes/summary/``) stay
in place alongside these until the church signs off on the new presentation
(docs/REPORT_MIGRATION_STATUS.md §3).
"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal

from core import roles
from core.reporting import Column, Filter, Report, Row, SectionData, registry
from core.reporting.components import ComponentSection
from core.reporting.layout import LayoutMeta


def _can_view_reports(user):
    """Same gate as ReportAccessMixin on the legacy pages."""
    from core.rights import has_right
    return roles.is_staff_role(user) or has_right(user, "view_reports")


def _n(v):
    return v if v is not None else Decimal(0)


def _year_to_date(today):
    return dt.date(today.year, 1, 1), today


def _this_month(today):
    last = calendar.monthrange(today.year, today.month)[1]
    return today.replace(day=1), today.replace(day=last)


def _url(name, **query):
    from urllib.parse import urlencode
    from django.urls import reverse
    try:
        base = reverse(name, args=query.pop("_args", None) or [])
    except Exception:  # noqa: BLE001 — drill-down is best-effort
        return None
    return f"{base}?{urlencode(query)}" if query else base


# ===========================================================================
# Collections summary
# ===========================================================================

class CollectionsByMonthSection(ComponentSection):
    """Collections, the trust / local split, expenditure and net per calendar
    month of the period. Each month drills down to Collections detail for that
    month."""
    key = "collections_by_month"
    title = "Collections by month"
    declared_metrics = ("collections_summary_monthly",)

    def render(self, ctx, filters):
        data = ctx.metric("collections_summary_monthly")
        cols = [Column("month", "Month", drilldown=True),
                Column("collections", "Collections", numeric=True, places=0),
                Column("trust", "Trust funds", numeric=True, places=0),
                Column("local", "Local funds", numeric=True, places=0),
                Column("expenditure", "Expenditure", numeric=True, places=0),
                Column("net", "Net", numeric=True, places=0)]
        rows = []
        for r in data.get("rows", []):
            rows.append(Row(
                cells={"month": r["label"],
                       "collections": _n(r["collections"]),
                       "trust": _n(r["trust"]), "local": _n(r["local"]),
                       "expenditure": _n(r["expenditure"]),
                       "net": _n(r["net"])},
                url=_url("report_collections_detail",
                         start=r["start"].isoformat(), end=r["end"].isoformat())))
        t = data.get("totals") or {}
        total = None
        if rows:
            total = Row(cells={"month": "TOTAL",
                               "collections": _n(t.get("collections")),
                               "trust": _n(t.get("trust")),
                               "local": _n(t.get("local")),
                               "expenditure": _n(t.get("expenditure")),
                               "net": _n(t.get("net"))}, emphasis=True)
        return SectionData(
            key=self.key, title=self.title, columns=cols, rows=rows,
            total=total, kind="table",
            note="Collections are confirmed credits that count as income "
                 "(lines also receipted as envelopes are counted once). Trust "
                 "funds are collections on trust funds; local is the rest. "
                 "Expenditure is approved or paid spending, excluding "
                 "liability settlements such as remittances. Net = "
                 "collections − expenditure.")


registry.register(Report(
    key="collections_summary_v2",
    title="Collections summary",
    description="Collections, trust and local funds, expenditure and net for "
                "each month of the period — the Collections Summary on the "
                "report registry.",
    category="Collections",
    permission=_can_view_reports,
    default_period=_year_to_date,
    sections=[CollectionsByMonthSection(layout=LayoutMeta(order=10, priority=100))],
))


# ===========================================================================
# Envelope offering summary
# ===========================================================================

class _EnvelopeFundsSection(ComponentSection):
    """One half of the offering summary grid: funds (rows) × Sabbaths
    (columns) + total. ``trust`` picks the trust or the local half."""
    declared_metrics = ("envelope_offering_summary",)
    trust = True

    def render(self, ctx, filters):
        data = ctx.metric("envelope_offering_summary")
        saturdays = data["saturdays"]
        side = "trust" if self.trust else "local"
        cols = [Column("fund", "Fund", drilldown=True)]
        cols += [Column(f"s{i}", f"{s:%d %b}", numeric=True, places=0)
                 for i, s in enumerate(saturdays)]
        cols.append(Column("total", "Total", numeric=True, places=0))
        # the giving the columns cover: the week up to the first Sabbath
        # through the last one, so a fund's ledger opens on the same entries
        window = {}
        if saturdays:
            window = {"start": (saturdays[0] - dt.timedelta(days=6)).isoformat(),
                      "end": saturdays[-1].isoformat()}
        rows = []
        for r in data[f"{side}_rows"]:
            cells = {"fund": r["fund"].name, "total": _n(r["total"])}
            cells.update({f"s{i}": _n(v) for i, v in enumerate(r["cols"])})
            rows.append(Row(cells=cells,
                            url=_url("report_fund", _args=[r["fund"].id], **window),
                            meta={"is_trust": self.trust}))
        total = None
        if rows:
            tcells = {"fund": f"TOTAL {side.upper()} FUNDS",
                      "total": _n(data[f"{side}_total"])}
            tcells.update({f"s{i}": _n(v)
                           for i, v in enumerate(data[f"{side}_col_totals"])})
            total = Row(cells=tcells, emphasis=True)
        return SectionData(key=self.key, title=self.title, columns=cols,
                           rows=rows, total=total, kind="table")


class EnvelopeTrustFundsSection(_EnvelopeFundsSection):
    key = "envelope_trust_funds"
    title = "Trust funds"
    trust = True


class EnvelopeLocalFundsSection(_EnvelopeFundsSection):
    key = "envelope_local_funds"
    title = "Local funds"
    trust = False


class EnvelopeTotalsSection(ComponentSection):
    """Trust, local and grand totals for the period."""
    key = "envelope_totals"
    title = "Envelope totals"
    declared_metrics = ("envelope_offering_summary",)

    def render(self, ctx, filters):
        data = ctx.metric("envelope_offering_summary")
        trust, local = _n(data["trust_total"]), _n(data["local_total"])
        sd = self.keyvalue(self.key, self.title, [
            ("Trust funds", trust),
            ("Local funds", local),
            ("Total envelope giving", trust + local, "grand"),
        ], note="Envelope lines from cash and bank envelopes. Giving from "
                "Sunday to Friday counts under the coming Sabbath, and "
                "numbered sub-accounts are shown under their parent fund. "
                "Pick a whole calendar month for that month's Sabbaths, or "
                "any range (such as a remittance period) for every Sabbath "
                "its weeks touch.")
        for c in sd.columns:
            if c.numeric:
                c.places = 0
        return sd


# ---- pending remittance picker + signed Excel (shared with the legacy page) --

def _pending_choices():
    """Remittance periods not yet remitted, as the legacy page lists them."""
    from cashbook.models import RemittanceDeadline
    out = []
    for p in (RemittanceDeadline.objects.filter(remitted=False)
              .order_by("year", "period_month", "deadline")[:24]):
        text = p.get_period_display()
        if p.deadline:
            text += f" (due {p.deadline:%d %b %Y})"
        out.append((str(p.id), text))
    return out


def _envelope_period(request):
    """The legacy page's own rules (reports.services.envelope_summary):
    ?start&end first, then ?pending (that period's month), then ?year&month.
    With none of them, fall through to this report's default period."""
    if not any(request.GET.get(k) for k in
               ("start", "end", "pending", "year", "month")):
        return None
    from reports.services.envelope_summary import summary_period
    p = summary_period(request)
    return p["start"], p["end"]


def _envelope_label(rendered, request):
    """The period as the legacy workbook names it: the pending period's own
    label, a month name for a whole calendar month, otherwise the dates."""
    from reports.services.envelope_summary import summary_period
    s, e = rendered.context.start, rendered.context.end
    p = summary_period(request)
    if p["mode"] == "month" and p["start"] == s and p["end"] == e:
        return p["label"]
    if (s.day == 1 and s.year == e.year and s.month == e.month
            and e.day == calendar.monthrange(e.year, e.month)[1]):
        return s.strftime("%B %Y")
    return f"{s:%d %b %Y} – {e:%d %b %Y}"


def _envelope_signed_xlsx(rendered, request):
    """The signed offering-summary workbook: church and field heading, trust
    then local funds with totals, and the Head Treasurer / Pastor / First
    Church Elder signing block from Settings — the legacy page's download."""
    from reports.services.envelope_summary import signed_offering_summary_xlsx
    data = rendered.context.metric("envelope_offering_summary")
    return signed_offering_summary_xlsx(data, _envelope_label(rendered, request))


registry.register(Report(
    key="envelope_summary_v2",
    title="Envelope offering summary",
    description="Envelope giving per fund across the Sabbaths of the period, "
                "trust funds then local funds — the Envelope Offering Summary "
                "on the report registry.",
    category="Collections",
    permission=_can_view_reports,
    default_period=_this_month,
    resolve_period=_envelope_period,
    filters=[Filter("pending", "Pending remittance", kind="choice",
                    choices=_pending_choices, sets_period=True)],
    exporters={"xlsx": _envelope_signed_xlsx},
    sections=[
        EnvelopeTrustFundsSection(layout=LayoutMeta(order=10, priority=100)),
        EnvelopeLocalFundsSection(layout=LayoutMeta(order=20, priority=100)),
        EnvelopeTotalsSection(layout=LayoutMeta(order=30, priority=90)),
    ],
))
