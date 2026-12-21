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

from core.reporting import Column, Filter, Report, Row, SectionData, registry
from core.reporting.components import ComponentSection
from core.reporting.layout import LayoutMeta


from reports.registry_common import (can_view_reports as _can_view_reports,
                                     n as _n, this_month as _this_month,
                                     url as _url,
                                     year_to_date as _year_to_date)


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
        from reports.services.envelope_summary import by_amount
        rows = []
        for r in by_amount(data[f"{side}_rows"]):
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


class EnvelopeSignaturesSection(ComponentSection):
    """The signing block the signed Excel ends with — Head Treasurer, Pastor
    and First Church Elder, names from Settings — side by side under the
    figures on the printed page, the PDF and the Word file."""
    key = "envelope_signatures"
    title = ""

    def render(self, ctx, filters):
        from reports.services.envelope_summary import (configured_signatures,
                                                       signing_roles)
        rows = [Row(cells={"role": role, "name": name, "date": ""})
                for role, name in signing_roles(configured_signatures())]
        return SectionData(key=self.key, title=self.title,
                           columns=[Column("role", "Role"), Column("name", "Name"),
                                    Column("date", "Date")],
                           rows=rows, kind="signature",
                           extra={"signature_style": "row"})


# ---- pending remittance picker + signed Excel (shared with the legacy page) --

def _pending_choices():
    """Remittance periods not yet remitted: not ticked as remitted on the
    remittance calendar, and not covered by a remittance batch already sent
    (the calendar only ticks those when someone opens it)."""
    from cashbook.models import RemittanceBatch, RemittanceDeadline
    sent = list(RemittanceBatch.objects.filter(
        status=RemittanceBatch.Status.REMITTED))
    out = []
    for p in (RemittanceDeadline.objects.filter(remitted=False)
              .order_by("year", "period_month", "deadline")):
        if p.covered_by(sent):
            continue
        if len(out) >= 24:
            break
        start, end = p.window()
        text = (f"{p.label or p.get_period_display()} · "
                f"{start:%d %b} – {end:%d %b %Y}")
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
    if p["mode"] in ("month", "pending") and p["start"] == s and p["end"] == e:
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
    # the signed sheet is a wide grid of Sabbaths: landscape like the Excel
    print_orientation="landscape",
    sections=[
        EnvelopeTrustFundsSection(layout=LayoutMeta(order=10, priority=100)),
        EnvelopeLocalFundsSection(layout=LayoutMeta(order=20, priority=100)),
        EnvelopeTotalsSection(layout=LayoutMeta(order=30, priority=90)),
        EnvelopeSignaturesSection(layout=LayoutMeta(
            order=40, priority=80, export_formats=("pdf", "docx"))),
    ],
))


# ===========================================================================
# Registry versions of the remaining collections pages
# ===========================================================================
# Each section is a parameterised MetricTable: the metric supplies the
# figures (the same service the legacy page calls); the report only says
# which figure goes in which column.

from reports import registry_common as rc  # noqa: E402
from reports.registry_common import MetricTable  # noqa: E402


def _fund_link(dept, ctx):
    return rc.url("report_fund", _args=[dept.id], **rc.period_query(ctx))


# ---- Monthly fund summary (/reports/monthly/) ------------------------------

def fund_summary_table(key="fund_summary_table", title="Funds"):
    """Opening, receipts, expenses and closing per top-level fund, from
    ``fund_summary`` — shared by every report that lists the funds."""
    from reports.services.balances import totals as _totals

    def rows(data, f):
        return [{"fund": r["department"].name,
                 "type": "Trust" if r["is_trust"] else "Local",
                 "opening": r["opening"], "receipts": r["receipts"],
                 "expenses": r["expenses"], "closing": r["closing"]}
                for r in data]

    def total(data, f):
        t = _totals(data)
        return {"fund": "TOTAL", "type": "", "opening": t["opening"],
                "receipts": t["receipts"], "expenses": t["expenses"],
                "closing": t["closing"]}

    return _FundSummaryTable(
        key, title, "fund_summary",
        columns=[rc.text("fund", "Fund", drilldown=True), rc.text("type", "Type"),
                 rc.money("opening", "Opening"), rc.money("receipts", "Receipts"),
                 rc.money("expenses", "Expenses"), rc.money("closing", "Closing")],
        rows=rows, total=total, layout=LayoutMeta(order=20, priority=100))


class _FundSummaryTable(MetricTable):
    """MetricTable whose rows drill down to each fund's ledger for the same
    period (the link needs the context, which row mappers don't see)."""

    def render(self, ctx, filters):
        sd = super().render(ctx, filters)
        for row, r in zip(sd.rows, ctx.metric(self.metric)):
            row.url = _fund_link(r["department"], ctx)
        return sd


def _monthly_headline(data, f):
    from reports.services.balances import receipts_by_type, totals as _totals
    t = _totals(data)
    trust, local = receipts_by_type(data)
    return [("Receipts", t["receipts"]), ("Local funds", local),
            ("Trust funds", trust), ("Expenses", t["expenses"]),
            ("Closing balance", t["closing"], "grand")]


def _monthly_links(ctx, f):
    """Receipts and expenses open the entries behind them (the drilldown)."""
    q = rc.period_query(ctx)
    return {"Receipts": rc.url("report_drill", _args=["receipts"], **q),
            "Expenses": rc.url("report_drill", _args=["expenses"], **q)}


registry.register(Report(
    key="monthly_v2",
    title="Monthly fund summary",
    description="Opening balance, receipts, expenses and closing balance per "
                "fund for the period, with the trust / local split — the "
                "Monthly report on the report registry.",
    category="Collections",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[
        MetricTable("monthly_headline", "Summary", "fund_summary",
                    kind="keyvalue", rows=_monthly_headline,
                    links=_monthly_links,
                    layout=LayoutMeta(order=10, priority=90)),
        fund_summary_table(),
    ],
))


# ---- Offering summary by Sabbath (/reports/offering-summary/) --------------

def _offering_columns(data, f):
    return ([rc.text("fund", "Fund")]
            + [rc.money(f"s{i}", f"{s:%d %b}") for i, s in enumerate(data["sabbaths"])]
            + [rc.money("total", "Total")])


def _offering_rows(data, f):
    for name, row in data["rows"].items():
        cells = {"fund": name, "total": row["total"]}
        cells.update({f"s{i}": row["cells"].get(s) or Decimal(0)
                      for i, s in enumerate(data["sabbaths"])})
        yield cells


def _offering_total(data, f):
    cells = {"fund": "TOTAL",
             "total": sum((r["total"] for r in data["rows"].values()), Decimal(0))}
    for i, s in enumerate(data["sabbaths"]):
        cells[f"s{i}"] = sum((r["cells"].get(s) or Decimal(0)
                              for r in data["rows"].values()), Decimal(0))
    return cells


registry.register(Report(
    key="offering_summary_v2",
    title="Offering summary by Sabbath",
    description="Income receipts per fund for every Sabbath in the period — "
                "the Offering Summary on the report registry.",
    category="Collections",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[MetricTable("offering_by_sabbath", "Receipts by Sabbath",
                          "offering_summary", columns=_offering_columns,
                          rows=_offering_rows, total=_offering_total,
                          note="Each receipt counts under its service Sabbath "
                               "(or the Sabbath of its week).")],
))


# ---- Giving by member group (/reports/by-group/) --------------------------

def giving_by_group_table(key="giving_by_group", title="Giving by member group"):
    from reports.services.balances import group_giving_rows
    return MetricTable(
        key, title, "giving_by_group",
        columns=[rc.text("group", "Group"), rc.money("total", "Total given")],
        rows=lambda data, f: group_giving_rows(data)[0],
        total=lambda data, f: {"group": "TOTAL",
                               "total": group_giving_rows(data)[1]},
        note="Income credits from members, by the member's group.")


registry.register(Report(
    key="giving_by_group_v2",
    title="Giving by member group",
    description="Member giving per member group for the period — the "
                "By-group report on the report registry.",
    category="Collections",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[giving_by_group_table()],
))


# ---- Trust funds by month (/reports/trust-monthly/) -----------------------

def _trust_month_columns(data, f):
    return ([rc.text("fund", "Trust account")]
            + [rc.money(f"m{i}", b["label"]) for i, b in enumerate(data["months"])]
            + [rc.money("total", "Total")])


def _trust_month_rows(data, f):
    for r in data["rows"]:
        cells = {"fund": str(r["dept"]), "total": r["total"]}
        cells.update({f"m{i}": v for i, v in enumerate(r["cells"])})
        yield cells


def _trust_month_total(data, f):
    cells = {"fund": "TOTAL TRUST FUNDS", "total": data["grand"]}
    cells.update({f"m{i}": v for i, v in enumerate(data["col_totals"])})
    return cells


registry.register(Report(
    key="trust_monthly_v2",
    title="Trust funds by month",
    description="Collections per trust account per month — the Trust Monthly "
                "report on the report registry. Pick a year or any period.",
    category="Trust",
    permission=rc.can_view_reports,
    default_period=rc.whole_year,
    filters=[rc.year_filter()],
    sections=[MetricTable("trust_by_month", "Trust collections by month",
                          "trust_collections_monthly",
                          columns=_trust_month_columns, rows=_trust_month_rows,
                          total=_trust_month_total,
                          note="Trust accounts with no collections in the "
                               "period are left out.")],
))


# ---- Collections detail (/reports/collections-detail/) --------------------

def _detail_rows(data, f):
    for r in data["rows"]:
        yield {"fund": r["fund"], "type": r["type"], "n": r["n"],
               "amount": r["amount"]}
    yield {"fund": "Trust funds — subtotal", "type": "", "n": "",
           "amount": data["tot_trust"], "_level": "subtotal"}
    yield {"fund": "Local funds — subtotal", "type": "", "n": "",
           "amount": data["tot_local"], "_level": "subtotal"}


registry.register(Report(
    key="collections_detail_v2",
    title="Collections detail",
    description="Collections per fund for any period with receipt counts and "
                "trust / local subtotals; reconciles to the Collections "
                "Summary — the Collections Detail report on the registry.",
    category="Collections",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[
        MetricTable("collections_headline", "Summary", "collections_detail",
                    kind="keyvalue",
                    rows=lambda d, f: [("Collections", d["tot_collections"]),
                                       ("Trust funds", d["tot_trust"]),
                                       ("Local funds", d["tot_local"]),
                                       ("Expenditure", d["tot_expenditure"]),
                                       ("Net", d["tot_net"], "grand")],
                    layout=LayoutMeta(order=10, priority=90)),
        MetricTable("collections_by_fund", "Collections by fund",
                    "collections_detail",
                    columns=[rc.text("fund", "Fund"), rc.text("type", "Type"),
                             rc.count("n", "Receipts"),
                             rc.money("amount", "Collected")],
                    rows=_detail_rows,
                    total=lambda d, f: {"fund": "TOTAL COLLECTIONS", "type": "",
                                        "n": d["n_receipts"],
                                        "amount": d["tot_collections"]},
                    layout=LayoutMeta(order=20, priority=100)),
    ],
))


# ---- Envelope statement for one Sabbath (/reports/envelopes/sabbath/) -----

def _last_sabbath(today):
    from core.utils import last_saturday
    d = last_saturday()
    return d, d


def _sabbath_columns(data, f):
    return ([rc.text("receipt", "Receipt"), rc.text("contributor", "Contributor")]
            + [rc.money(f"f{fund.id}", fund.name) for fund in data["funds"]]
            + [rc.money("total", "Total")])


def _sabbath_rows(data, f):
    for r in data["rows"]:
        cells = {"receipt": r["envelope"].receipt_no,
                 "contributor": r["envelope"].contributor_name,
                 "total": r["total"]}
        cells.update({f"f{fund.id}": r["cells"].get(fund.id, "")
                      for fund in data["funds"]})
        yield cells


def _sabbath_total(data, f):
    cells = {"receipt": "", "contributor": "TOTAL", "total": data["grand_total"]}
    cells.update({f"f{fund.id}": data["fund_totals"][fund.id]
                  for fund in data["funds"]})
    return cells


registry.register(Report(
    key="envelope_sabbath_v2",
    title="Envelope statement for a Sabbath",
    description="Every envelope receipted for one Sabbath, with its lines per "
                "fund and the fund totals — the Envelope Sabbath statement on "
                "the report registry.",
    category="Collections",
    permission=rc.can_view_reports,
    default_period=_last_sabbath,
    resolve_period=rc.date_filter_period("date"),
    filters=[rc.date_filter("date", "Sabbath")],
    xlsx_sheets="single",
    sections=[
        MetricTable("sabbath_envelopes", "Envelopes", "envelope_sabbath_statement",
                    args=lambda ctx, f: {"date": ctx.end},
                    columns=_sabbath_columns, rows=_sabbath_rows,
                    total=_sabbath_total, layout=LayoutMeta(order=10, priority=100)),
        MetricTable("sabbath_totals", "Totals", "envelope_sabbath_statement",
                    args=lambda ctx, f: {"date": ctx.end}, kind="keyvalue",
                    rows=lambda d, f: [("Trust funds", d["trust_total"]),
                                       ("Local funds", d["local_total"]),
                                       ("Total", d["grand_total"], "grand")],
                    layout=LayoutMeta(order=20, priority=90)),
    ],
))


# ---- Pastor's report (/reports/pastor/) -----------------------------------

class _PastorHeadline(ComponentSection):
    """Total giving, tithe, active members and distinct givers."""
    key = "pastor_headline"
    title = "At a glance"
    declared_metrics = ("fund_summary", "tithe", "active_member_count",
                        "giver_count")

    def render(self, ctx, filters):
        from reports.services.balances import totals as _totals
        sd = self.keyvalue(self.key, self.title, [
            ("Total giving", _totals(ctx.fund_summary())["receipts"]),
            ("Tithe", ctx.metric("tithe")),
            ("Active members", ctx.metric("active_member_count")),
            ("Distinct givers", ctx.metric("giver_count")),
        ])
        sd.rows[2].meta["fmt"] = sd.rows[3].meta["fmt"] = "count"
        return sd


def income_by_channel_table(key="income_by_channel", title="Giving by channel"):
    return MetricTable(
        key, title, "income_by_channel",
        columns=[rc.text("channel", "Channel"), rc.count("n", "Gifts"),
                 rc.money("total", "Total")],
        rows=lambda d, f: [{"channel": r["channel"] or "—", "n": r["count"],
                            "total": r["total"]} for r in d],
        total=lambda d, f: {"channel": "TOTAL",
                            "n": sum(r["count"] for r in d),
                            "total": sum((r["total"] or Decimal(0) for r in d),
                                         Decimal(0))})


registry.register(Report(
    key="pastor_v2",
    title="Pastor's report",
    description="Total giving, tithe, member participation, giving by group "
                "and by channel — the Pastor's report on the report registry.",
    category="Collections",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    sections=[
        _PastorHeadline(layout=LayoutMeta(order=10, priority=100)),
        giving_by_group_table(),
        income_by_channel_table(),
    ],
))
