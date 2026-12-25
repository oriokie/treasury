"""The Envelope Offering Summary's period window and its signed Excel
workbook, shared by the legacy page (reports/views/envelopes.py) and the
registry report (reports/collection_reports.py) so both read the same
period and download the same layout."""
import calendar
import datetime as dt


def summary_period(request):
    """Resolve the offering-summary window from the request.

    Precedence:
      1. ``?pending=<RemittanceDeadline id>`` when the reader has just picked
         it: the form sends the period it showed as ``?pending_was=``, and a
         pending value that differs from it is a new pick, which wins over
         the From/To dates the form still carries from the last period.
      2. ``?start=&end=`` — arbitrary inclusive range (spillover periods such as
         12 Nov – 12 Dec), so a pending-period pick can still be refined by
         hand afterwards.
      3. ``?pending=<RemittanceDeadline id>`` — the remittance window of a
         period not yet remitted: the day after the previous remittance's
         reporting Sabbath through this one's (``RemittanceDeadline.window``),
         which need not be a calendar month (e.g. 15 Nov – 12 Dec).
      4. ``?year=&month=`` — calendar month (legacy default).
    """
    today = dt.date.today()
    pending_id = request.GET.get("pending")
    pending = None
    if pending_id and pending_id.isdigit():   # a mangled id is ignored, not a 500
        from cashbook.models import RemittanceDeadline
        try:
            pending = (RemittanceDeadline.objects
                       .filter(pk=int(pending_id), remitted=False).first())
        except (ValueError, OverflowError):
            pass

    def _d(raw):
        try:
            return dt.date.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    start = _d(request.GET.get("start"))
    end = _d(request.GET.get("end"))

    was = request.GET.get("pending_was")
    newly_picked = pending is not None and was is not None and was != pending_id
    if start and end and not newly_picked:
        if start > end:
            start, end = end, start
        return {
            "mode": "range", "start": start, "end": end,
            "year": start.year, "month": start.month,
            "pending": pending,
            "label": f"{start:%d %b %Y} – {end:%d %b %Y}",
        }

    if pending:
        w_start, w_end = pending.window()
        return {
            "mode": "pending", "start": w_start, "end": w_end,
            "year": pending.year, "month": pending.period_month,
            "pending": pending,
            "label": pending.label or pending.get_period_display(),
        }
    try:
        year = int(request.GET.get("year", today.year))
        month = int(request.GET.get("month", today.month))
        if not dt.MINYEAR <= year <= dt.MAXYEAR:
            raise ValueError("Year outside the date range")
    except ValueError:
        year, month = today.year, today.month
    month = min(max(month, 1), 12)
    last = calendar.monthrange(year, month)[1]
    label = dt.date(year, month, 1).strftime("%B %Y")
    return {
        "mode": "month", "start": dt.date(year, month, 1),
        "end": dt.date(year, month, last),
        "year": year, "month": month, "pending": pending,
        "label": label,
    }


def signing_roles(signatures):
    """[(role, name)] of the summary's signing block, in signing order."""
    return [
        ("Head Treasurer", signatures.get("treasurer") or ""),
        ("Pastor", signatures.get("pastor") or ""),
        ("First Church Elder", signatures.get("elder") or ""),
    ]


def configured_signatures():
    """The signatories' names from Settings."""
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    return {
        "treasurer": getattr(cfg, "sig_treasurer", "") or "",
        "pastor": getattr(cfg, "sig_pastor", "") or "",
        "elder": getattr(cfg, "sig_elder", "") or "",
    }


def by_amount(rows):
    """A section's fund rows, largest total first (ties by fund name), the
    order the summary lists them in on screen and in every download."""
    return sorted(rows, key=lambda r: (-(r["total"] or 0), r["fund"].name.lower()))


def offering_summary_xlsx(data, label, church, field_name, signatures):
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
        for row in by_amount(rows):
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
    roles = signing_roles(signatures)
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
    from reports.exports import literalize_report_workbook
    literalize_report_workbook(wb)
    wb.save(buf)
    safe_label = label.replace(" ", "_").replace("–", "-").replace("/", "-")
    fname = f"offering_summary_{safe_label}.xlsx"
    resp = HttpResponse(
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{fname}"'
    return resp


def signed_offering_summary_xlsx(data, label):
    """``offering_summary_xlsx`` with the church, field and signatories from
    Settings — the download both versions of the report offer."""
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    return offering_summary_xlsx(
        data, label,
        church=getattr(cfg, "church_name", "") or "",
        field_name=getattr(cfg, "field_name", "") or "Field",
        signatures=configured_signatures())
