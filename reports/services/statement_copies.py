"""Dated copies for the standard financial statements.

Only the simple, reviewed statement types below can be replayed from rows.
Do not run the current report or follow a live link when opening a copy.
"""
import datetime as dt
import json

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder

from core import roles
from core.models import SiteConfig
from core.modules import report_allowed
from core.reporting import Column, Row, SectionData
from core.reporting.renderers import filter_labels
from core.rights import has_right
from reports.models import compute_checksum
from reports.services.snapshots import _serialise_sections

STATEMENTS = frozenset({
    "financial_statements_pack", "income_statement_v2", "financial_position_v2",
    "cash_flow_v2", "fund_balances_v2", "trial_balance_v2", "changes_net_assets_v2",
    "reconciliation_v2", "bank_position_v2", "cash_book_v2",
    "income_expenditure_cash_v2",
})


def permitted(user, report):
    # Full copies can outlive role assignments. Check current access on every
    # read and write, even for the original author.
    return (report is not None and report.key in STATEMENTS
            and roles.is_treasurer(user) and has_right(user, "export_reports")
            and report_allowed(report) and report.allows(user)
            and all(s.visible_to(user) for s in report.sections))


def visible_snapshots(user):
    """Keep history, report choices and comparison on the same access rules."""
    from django.db.models import Q

    from core.reporting import registry
    from reports.models import ReportSnapshot

    all_copies = ReportSnapshot.objects.all()
    keys = all_copies.filter(schema_version=2).order_by().values_list(
        "report_key", flat=True).distinct()
    allowed = [key for key in keys if permitted(user, registry.get(key))]
    return all_copies.filter(~Q(schema_version=2) | Q(finalised=True, report_key__in=allowed))


def fixed_query(request, rendered):
    """Resolve relative dates exactly once for links on an open statement."""
    params = request.GET.copy()
    for name in ("export", "deps", "print"):
        params.pop(name, None)
    if rendered.report.key in STATEMENTS and rendered.context.end:
        for name in ("period", "year", "month"):
            params.pop(name, None)
        if rendered.context.start:
            params["start"] = rendered.context.start.isoformat()
        params["end"] = rendered.context.end.isoformat()
    return params.urlencode()


def capture(rendered):
    """Snapshot the display metadata alongside the canonical decimal strings.

    Save data only. HTML, drill-down URLs, operational controls and live
    components must never be replayed from storage.
    """
    cfg = SiteConfig.get()
    report, ctx = rendered.report, rendered.context
    data = {
        "statement": {
            "key": report.key, "title": report.title, "category": report.category,
            "start": ctx.start, "end": ctx.end, "accounting": report.accounting,
            "filters": filter_labels(rendered), "parameters": rendered.filters,
            "church": cfg.church_name or settings.CHURCH_NAME,
            "field": cfg.field_name, "currency": cfg.currency_symbol or "KSh",
        },
        "sections": _serialise_sections(rendered),
    }
    for item, section in zip(data["sections"], rendered.sections):
        item["text"] = section.extra.get("text", "")
        item["styles"] = [
            {"emphasis": row.emphasis, "level": row.meta.get("level", ""),
             "fmt": row.meta.get("fmt", "")} for row in section.rows]
        for col, original in zip(item["columns"], section.columns):
            col.update(fmt=original.fmt, places=original.places)
        if section.total:
            item["total_level"] = section.total.meta.get("level", "")
    return json.loads(json.dumps(data, cls=DjangoJSONEncoder))


def fingerprint(payload):
    return compute_checksum(json.dumps(payload, sort_keys=True, default=str))


def replay(item):
    columns = [Column(**c) for c in item["columns"]]

    def row(cells, style):
        cells = dict(cells)
        for c in columns:
            if c.fmt == "date" and cells.get(c.key):
                try:
                    cells[c.key] = dt.date.fromisoformat(cells[c.key])
                except ValueError:
                    pass  # a text label in a date column, e.g. a total
        return Row(cells, emphasis=style.get("emphasis", False), meta=style)

    return SectionData(
        key=item["key"], kind=item["kind"], title=item["title"], note=item["note"],
        columns=columns, extra={"text": item["text"]},
        rows=[row(cells, style) for cells, style in zip(item["rows"], item["styles"])],
        total=row(item["total"], {"level": item.get("total_level", "")})
        if item["total"] is not None else None,
    )
