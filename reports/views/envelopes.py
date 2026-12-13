"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from django.views.generic import TemplateView
from core.permissions import (ReportAccessMixin, TreasurerRequiredMixin,
                              RightRequiredMixin, ReportAccessMixin)
from ..exports import csv_response
import calendar
import datetime as dt
from ..services import envelope_reports
from core.utils import last_saturday as _last_saturday


class EnvelopeSabbathView(ReportAccessMixin, TemplateView):
    template_name = "reports/envelope_sabbath.html"

    def _date(self, request):
        raw = request.GET.get("date")
        try:
            return dt.date.fromisoformat(raw) if raw else _last_saturday()
        except ValueError:
            return _last_saturday()

    def get(self, request, *args, **kwargs):
        date = self._date(request)
        data = envelope_reports.sabbath_statement(date)
        if request.GET.get("export") == "csv":
            header = ["Receipt", "Contributor"] + [f.name for f in data["funds"]] + ["Total"]
            rows = []
            for r in data["rows"]:
                rows.append([r["envelope"].receipt_no, r["envelope"].contributor_name]
                            + [r["cells"].get(f.id, "") for f in data["funds"]]
                            + [r["total"]])
            rows.append(["", "TOTAL"] + [data["fund_totals"][f.id] for f in data["funds"]]
                        + [data["grand_total"]])
            return csv_response(f"envelopes_{date}.csv", header, rows)
        ctx = self.get_context_data(**kwargs)
        ctx["d"] = data
        ctx["date"] = date
        return self.render_to_response(ctx)


def _parse_summary_period(request):
    """Resolve the offering-summary window from the request.

    Precedence:
      1. ``?start=&end=`` — arbitrary inclusive range (spillover periods such as
         12 Nov – 12 Dec). Takes priority so a pending-period pick can still be
         refined by hand.
      2. ``?pending=<RemittanceDeadline id>`` — calendar month of a period not
         yet remitted.
      3. ``?year=&month=`` — calendar month (legacy default).
    """
    today = dt.date.today()
    pending_id = request.GET.get("pending")
    pending = None
    if pending_id:
        from cashbook.models import RemittanceDeadline
        pending = (RemittanceDeadline.objects
                   .filter(pk=pending_id, remitted=False).first())

    def _d(raw):
        try:
            return dt.date.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    start = _d(request.GET.get("start"))
    end = _d(request.GET.get("end"))

    if start and end:
        if start > end:
            start, end = end, start
        return {
            "mode": "range", "start": start, "end": end,
            "year": start.year, "month": start.month,
            "pending": pending,
            "label": f"{start:%d %b %Y} – {end:%d %b %Y}",
        }

    if pending:
        year, month = pending.year, pending.period_month
    else:
        try:
            year = int(request.GET.get("year", today.year))
            month = int(request.GET.get("month", today.month))
        except ValueError:
            year, month = today.year, today.month
    month = min(max(month, 1), 12)
    last = calendar.monthrange(year, month)[1]
    label = dt.date(year, month, 1).strftime("%B %Y")
    if pending and pending.label:
        label = pending.label
    return {
        "mode": "month", "start": dt.date(year, month, 1),
        "end": dt.date(year, month, last),
        "year": year, "month": month, "pending": pending,
        "label": label,
    }


def _envelope_summary_xlsx(data, label, church, field_name, signatures):
    """Professionally formatted offering-summary workbook with a signing block."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from django.http import HttpResponse

    wb = Workbook()
    ws = wb.active
    ws.title = "Offering summary"

    bold = Font(bold=True)
    white = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F5F4F")
    section_fill = PatternFill("solid", fgColor="E8E2D4")
    total_fill = PatternFill("solid", fgColor="D9E8E2")
    grand_fill = PatternFill("solid", fgColor="C5D9D1")
    thin = Side(style="thin", color="999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    money_fmt = '#,##0.00'

    ncols = 2 + len(data["saturdays"])  # Fund + Sabbaths + Total
    ws.append([church])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(ncols, 1))
    ws.cell(1, 1).font = Font(bold=True, size=15, color="1F5F4F")
    ws.cell(1, 1).alignment = Alignment(horizontal="center")
    ws.append(["Collection / Offering Summary"])
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=max(ncols, 1))
    ws.cell(2, 1).font = Font(bold=True, size=12)
    ws.cell(2, 1).alignment = Alignment(horizontal="center")
    ws.append([f"{field_name} · {label}"])
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=max(ncols, 1))
    ws.cell(3, 1).alignment = Alignment(horizontal="center")
    ws.append([])

    header = (["Fund"]
              + [s.strftime("%d %b") for s in data["saturdays"]]
              + ["Total"])
    ws.append(header)
    hr = ws.max_row
    for c in range(1, len(header) + 1):
        cell = ws.cell(hr, c)
        cell.font = white
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
        cell.border = border

    def _write_section(title, rows, col_totals, section_total):
        ws.append([title] + [""] * (len(header) - 1))
        r = ws.max_row
        for c in range(1, len(header) + 1):
            ws.cell(r, c).fill = section_fill
            ws.cell(r, c).font = bold
            ws.cell(r, c).border = border
        for row in rows:
            vals = [row["fund"].name] + [float(v) if v else None for v in row["cols"]] + [
                float(row["total"])]
            ws.append(vals)
            rr = ws.max_row
            for c in range(1, len(header) + 1):
                cell = ws.cell(rr, c)
                cell.border = border
                if c > 1 and isinstance(cell.value, (int, float)):
                    cell.number_format = money_fmt
                    cell.alignment = Alignment(horizontal="right")
        tot = ["TOTAL — " + title] + [float(v) for v in col_totals] + [float(section_total)]
        ws.append(tot)
        rr = ws.max_row
        for c in range(1, len(header) + 1):
            cell = ws.cell(rr, c)
            cell.font = bold
            cell.fill = total_fill
            cell.border = border
            if c > 1 and isinstance(cell.value, (int, float)):
                cell.number_format = money_fmt

    _write_section(
        f"Trust funds (remitted to {field_name})",
        data["trust_rows"], data["trust_col_totals"], data["trust_total"])
    _write_section(
        "Local funds (retained)",
        data["local_rows"], data["local_col_totals"], data["local_total"])

    grand = data["trust_total"] + data["local_total"]
    ws.append(["GRAND TOTAL"] + [""] * len(data["saturdays"]) + [float(grand)])
    rr = ws.max_row
    for c in range(1, len(header) + 1):
        cell = ws.cell(rr, c)
        cell.font = Font(bold=True, size=12)
        cell.fill = grand_fill
        cell.border = border
        if c > 1 and isinstance(cell.value, (int, float)):
            cell.number_format = money_fmt

    # Signing block — mirrors the print layout on the HTML report.
    ws.append([])
    ws.append([])
    sign_row = ws.max_row + 1
    roles = [
        ("Head Treasurer", signatures.get("treasurer") or ""),
        ("Pastor", signatures.get("pastor") or ""),
        ("First Church Elder", signatures.get("elder") or ""),
    ]
    # Spread signature columns across the sheet width.
    slots = [1]
    if ncols >= 4:
        slots.append(max(2, ncols // 2))
    if ncols >= 6:
        slots.append(ncols - 1)
    else:
        while len(slots) < 3:
            slots.append(slots[-1] + 1)
    for i, (role, name) in enumerate(roles):
        col = slots[i] if i < len(slots) else i + 1
        ws.cell(sign_row, col, value="________________________")
        ws.cell(sign_row + 1, col, value=role).font = bold
        ws.cell(sign_row + 2, col, value=name)

    ws.column_dimensions["A"].width = 28
    for i in range(2, len(header) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 12
    ws.freeze_panes = "B6"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    buf = io.BytesIO()
    wb.save(buf)
    safe_label = label.replace(" ", "_").replace("–", "-").replace("/", "-")
    fname = f"offering_summary_{safe_label}.xlsx"
    resp = HttpResponse(
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{fname}"'
    return resp


class EnvelopeSummaryView(ReportAccessMixin, TemplateView):
    template_name = "reports/envelope_summary.html"

    def get(self, request, *args, **kwargs):
        from cashbook.models import RemittanceDeadline
        from core.models import SiteConfig

        period = _parse_summary_period(request)
        if period["mode"] == "range":
            data = envelope_reports.period_summary(period["start"], period["end"])
        else:
            data = envelope_reports.monthly_summary(period["year"], period["month"])

        export = request.GET.get("export")
        if export == "csv":
            header = (["Fund"]
                      + [s.strftime("%d %b") for s in data["saturdays"]]
                      + ["Total"])
            rows = [["— TRUST FUNDS —"]]
            for r in data["trust_rows"]:
                rows.append([r["fund"].name] + r["cols"] + [r["total"]])
            rows.append(["TOTAL TRUST FUNDS"] + data["trust_col_totals"]
                        + [data["trust_total"]])
            rows.append(["— LOCAL FUNDS —"])
            for r in data["local_rows"]:
                rows.append([r["fund"].name] + r["cols"] + [r["total"]])
            rows.append(["TOTAL LOCAL FUNDS"] + data["local_col_totals"]
                        + [data["local_total"]])
            stamp = (f"{period['start']:%Y%m%d}_{period['end']:%Y%m%d}"
                     if period["mode"] == "range"
                     else f"{period['year']}_{period['month']:02d}")
            return csv_response(f"offering_summary_{stamp}.csv", header, rows)

        if export == "xlsx":
            cfg = SiteConfig.get()
            return _envelope_summary_xlsx(
                data, period["label"],
                church=getattr(cfg, "church_name", "") or "",
                field_name=getattr(cfg, "field_name", "") or "Field",
                signatures={
                    "treasurer": getattr(cfg, "sig_treasurer", "") or "",
                    "pastor": getattr(cfg, "sig_pastor", "") or "",
                    "elder": getattr(cfg, "sig_elder", "") or "",
                })

        pending_periods = list(
            RemittanceDeadline.objects.filter(remitted=False)
            .order_by("year", "period_month", "deadline")[:24])

        ctx = self.get_context_data(**kwargs)
        ctx["d"] = data
        ctx["month_label"] = period["label"]
        ctx["year"], ctx["month"] = period["year"], period["month"]
        ctx["start"], ctx["end"] = period["start"], period["end"]
        ctx["period_mode"] = period["mode"]
        ctx["pending"] = period["pending"]
        ctx["pending_periods"] = pending_periods
        return self.render_to_response(ctx)
