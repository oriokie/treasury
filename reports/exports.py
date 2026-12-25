"""CSV and Excel downloads, shared by every report.

All Excel output is written by one builder (:func:`build_workbook`). The
legacy pages reach it through :func:`xlsx_response` (one table, signature
unchanged); registry reports reach it through
``core.reporting.renderers.XlsxRenderer``, which turns a rendered report's
sections into :class:`XlTable` blocks. Either way the workbook gets the same
treatment, with no per-report code:

* church name, report title, period and filters at the top;
* each table with a styled title (registry reports) and its own header row;
* money as real numbers formatted ``#,##0.00`` with negatives in brackets,
  dates as real Excel dates;
* bold subtotal and total rows;
* column widths sized to the content, frozen header row;
* print setup: A4, fit to one page wide, landscape when the table is wide,
  the header row repeated on every page, page numbers in the footer;
* a sheet per table when a report has several large tables.
"""
import csv
import datetime as _dt
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal

from django.http import HttpResponse

XLSX_CONTENT_TYPE = ("application/vnd.openxmlformats-officedocument."
                     "spreadsheetml.sheet")


def _csv_literal(value):
    """Keep untrusted text from being interpreted as a spreadsheet formula.

    CSV has no cell type. Prefix formula-like *strings* with an apostrophe,
    including prefixes hidden behind whitespace, but retain real numeric
    amounts (in particular negative Decimal debits/credits) as numbers.
    The csv writer separately takes care of delimiters and quotes.
    """
    if value is None or isinstance(value, (int, float, Decimal)):
        return value
    text = str(value)
    if (text.lstrip(" ").startswith(("\t", "\r", "\n")) or
            text.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))):
        return "'" + text
    return text


def csv_response(filename, header, rows):
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(resp)
    writer.writerow(_csv_literal(v) for v in header)
    for r in rows:
        writer.writerow(_csv_literal(v) for v in r)
    return resp


# ===========================================================================
# Workbook model
# ===========================================================================

#: number formats. Negatives in brackets, as accounts are read.
MONEY_FMT = "#,##0.00;(#,##0.00);-"
WHOLE_FMT = "#,##0;(#,##0);-"
COUNT_FMT = "#,##0"
PLAIN_INT_FMT = "0"
PERCENT_FMT = "0.0"
DATE_FMT = "dd mmm yyyy"
DATETIME_FMT = "dd mmm yyyy hh:mm"

GREEN = "1F5F4F"
TINT = "E8F0EC"
HEADING_TINT = "F4F1EA"
HIGHLIGHT = "F2E6D0"          # light brass, for flagged rows

#: row styles a table row may carry
HEADING, SUBTOTAL, TOTAL = "heading", "subtotal", "total"


@dataclass
class XlColumn:
    label: str
    #: text | money | whole | count | id | percent | date | auto
    kind: str = "auto"


@dataclass
class XlTable:
    """One table of a workbook: an optional title, its columns, its rows and a
    style per row ('' / heading / subtotal / total)."""
    title: str
    columns: list                      # list[XlColumn]
    rows: list                         # list[list]
    styles: list = field(default_factory=list)
    note: str = ""
    highlight: list = field(default_factory=list)   # list[bool]
    #: per-cell format overrides: {(row index, column index): kind}
    cell_kinds: dict = field(default_factory=dict)

    def style_of(self, i):
        return self.styles[i] if i < len(self.styles) else ""


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID_HEADER = re.compile(r"^(id|year|no\.?|number|#|ref|receipt|record id)$", re.I)


def _is_number(v):
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)


def excel_value(v, kind="auto"):
    """A cell value Excel understands: Decimal kept numeric, ISO date strings
    and dates as real dates, aware datetimes made local and naive."""
    if isinstance(v, _dt.datetime):
        if v.tzinfo is not None:
            from django.utils import timezone
            v = timezone.localtime(v).replace(tzinfo=None)
        return v
    if isinstance(v, str) and kind not in ("text", "id") and _ISO_DATE.match(v):
        try:
            return _dt.date.fromisoformat(v)
        except ValueError:
            return v
    if isinstance(v, Decimal):
        return v if v.is_finite() else str(v)
    return v


def infer_kind(label, values):
    """The format of a column from its header and values, for callers that
    pass bare rows (the legacy pages)."""
    seen = [v for v in values if v not in (None, "")]
    if not seen:
        return "text"
    if all(isinstance(v, (_dt.date, _dt.datetime)) for v in seen):
        return "date"
    if not all(_is_number(v) for v in seen):
        return "text"
    text = str(label or "")
    if "%" in text:
        return "percent"
    if all(isinstance(v, int) for v in seen):
        return "id" if _ID_HEADER.match(text.strip()) else "count"
    return "money"


def infer_style(row):
    """Subtotal / total / heading for a bare legacy row, read from its label."""
    texts = [str(v).strip() for v in row if isinstance(v, str) and str(v).strip()]
    filled = [v for v in row if v not in (None, "")]
    if not texts:
        return ""
    label = texts[0].lower()
    if len(filled) == 1 and texts[0].startswith("—"):
        return HEADING
    if "subtotal" in label or "sub-total" in label:
        return SUBTOTAL
    if label.startswith(("total", "grand total")):
        return TOTAL
    if label in ("opening balance", "closing balance"):
        return SUBTOTAL
    return ""


def _number_format(kind, value):
    if isinstance(value, _dt.datetime):
        return DATETIME_FMT
    if isinstance(value, _dt.date):
        return DATE_FMT
    if not _is_number(value):
        return None
    return {"money": MONEY_FMT, "whole": WHOLE_FMT, "count": COUNT_FMT,
            "id": PLAIN_INT_FMT, "percent": PERCENT_FMT}.get(
        kind, MONEY_FMT if not isinstance(value, int) else COUNT_FMT)


def _display_len(value, fmt):
    if value is None:
        return 0
    if isinstance(value, _dt.datetime):
        return 17
    if isinstance(value, _dt.date):
        return 11
    if _is_number(value):
        places = 2 if fmt in (MONEY_FMT, None) else 0
        try:
            return len(f"{abs(value):,.{places}f}") + 2
        except (TypeError, ValueError):
            return len(str(value))
    return max((len(line) for line in str(value).splitlines()), default=0)


def _safe_sheet_title(text, taken):
    base = "".join(c if c not in ":\\/?*[]" else "-" for c in (text or "Report"))
    base = base.strip("'") or "Report"
    title = base[:31]
    n = 2
    while title.lower() in taken:
        suffix = f" ({n})"
        title = base[:31 - len(suffix)] + suffix
        n += 1
    taken.add(title.lower())
    return title


# ===========================================================================
# Writer
# ===========================================================================

def _literal_cell(ws, row, column, value):
    """Write report text as text, even if openpyxl recognizes a formula/error.

    The exported figures are computed by Treasury; report data is never an
    instruction for Excel to execute. Preserve the exact displayed string.
    """
    cell = ws.cell(row, column, value=value)
    if isinstance(value, str):
        cell.data_type = "s"
    return cell


def literalize_report_workbook(wb):
    """Protect the bespoke report workbooks written with Worksheet.append.

    These workbooks, like the shared builder, contain precomputed figures and
    no intentional formulas. Convert auto-detected formulas/errors to plain
    strings before writing; leave numeric values and presentation intact.
    """
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type in ("f", "e"):
                    cell.data_type = "s"


def _write_heading(ws, church, title, period, filters):
    from openpyxl.styles import Font
    r = 1
    if church:
        _literal_cell(ws, r, 1, church).font = Font(bold=True, size=14)
        r += 1
    if title:
        _literal_cell(ws, r, 1, title).font = Font(bold=True, size=12,
                                                 color=GREEN)
        r += 1
    if period:
        _literal_cell(ws, r, 1, period).font = Font(italic=True)
        r += 1
    for label, value in filters or ():
        _literal_cell(ws, r, 1, f"{label}: {value}").font = \
            Font(italic=True, color="555555")
        r += 1
    if r > 1:
        r += 1                                  # one blank line
    return r


def _write_table(ws, table, r, widths, show_title=True):
    """Write one table from row ``r``; return (next_row, header_row)."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    thin = Side(style="thin", color="8A9A93")
    double = Side(style="double", color="1F2A26")
    head_fill = PatternFill("solid", fgColor=GREEN)
    if show_title and table.title:
        cell = _literal_cell(ws, r, 1, table.title)
        cell.font = Font(bold=True, size=11, color=GREEN)
        for c in range(1, max(len(table.columns), 1) + 1):
            ws.cell(row=r, column=c).border = Border(bottom=Side(style="medium",
                                                                  color=GREEN))
        r += 1
    header_row = r
    kinds = []
    for c, col in enumerate(table.columns, start=1):
        kind = col.kind
        if kind == "auto":
            kind = infer_kind(col.label, [row[c - 1] for row in table.rows
                                          if c - 1 < len(row)])
        # the first column is the row label; numbers there are identifiers
        if c == 1 and kind in ("money", "count", "whole"):
            kind = "id" if kind == "count" else kind
        kinds.append(kind)
        cell = _literal_cell(ws, r, c, col.label)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center",
                                   wrap_text=True)
        widths[c] = max(widths.get(c, 0), min(len(str(col.label or "")) + 2, 40))
    for i, row in enumerate(table.rows):
        r += 1
        style = table.style_of(i)
        flagged = bool(table.highlight and i < len(table.highlight)
                       and table.highlight[i])
        for c, raw in enumerate(row, start=1):
            declared_kind = table.cell_kinds.get(
                (i, c - 1), table.columns[c - 1].kind if c - 1 < len(table.columns)
                else "auto")
            v = excel_value(raw, kind=declared_kind)
            cell = _literal_cell(ws, r, c, v)
            kind = table.cell_kinds.get(
                (i, c - 1), kinds[c - 1] if c - 1 < len(kinds) else "auto")
            fmt = _number_format(kind, v)
            if fmt:
                cell.number_format = fmt
                if _is_number(v) or isinstance(v, _dt.date):
                    cell.alignment = Alignment(horizontal="right")
            if style in (SUBTOTAL, TOTAL, HEADING):
                cell.font = Font(bold=True, italic=(style == HEADING))
            if style == SUBTOTAL:
                cell.border = Border(top=thin)
            elif style == TOTAL:
                cell.border = Border(top=thin, bottom=double)
                cell.fill = PatternFill("solid", fgColor=TINT)
            elif style == HEADING:
                cell.fill = PatternFill("solid", fgColor=HEADING_TINT)
            if flagged:
                cell.fill = PatternFill("solid", fgColor=HIGHLIGHT)
            widths[c] = max(widths.get(c, 0), min(_display_len(v, fmt), 60))
        if style in (TOTAL, HEADING):         # style the whole width
            for c in range(len(row) + 1, len(table.columns) + 1):
                cell = ws.cell(row=r, column=c)
                cell.font = Font(bold=True, italic=(style == HEADING))
                if style == TOTAL:
                    cell.border = Border(top=thin, bottom=double)
                    cell.fill = PatternFill("solid", fgColor=TINT)
                else:
                    cell.fill = PatternFill("solid", fgColor=HEADING_TINT)
    if table.note:
        r += 1
        _literal_cell(ws, r, 1, table.note).font = Font(
            italic=True, size=9, color="555555")
    return r + 1, header_row


def _finish_sheet(ws, widths, freeze_row, repeat_rows, ncols):
    from openpyxl.utils import get_column_letter
    total_width = 0
    for c in range(1, max(ncols, 1) + 1):
        w = max(8, min(widths.get(c, 10) + 1, 62))
        ws.column_dimensions[get_column_letter(c)].width = w
        total_width += w
    if freeze_row:
        ws.freeze_panes = ws.cell(row=freeze_row, column=1)
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = ("landscape" if ncols > 6 or total_width > 95
                                 else "portrait")
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_options.horizontalCentered = True
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = ws.page_margins.bottom = 0.6
    if repeat_rows:
        ws.print_title_rows = f"{repeat_rows[0]}:{repeat_rows[1]}"
    ws.oddFooter.center.text = "Page &P of &N"
    ws.oddFooter.center.size = 8


#: split into a sheet per table when a report has several tables and any of
#: them is long, or the stack as a whole would be
SPLIT_TABLE_ROWS = 30
SPLIT_TOTAL_ROWS = 80


def _should_split(tables, mode):
    if mode == "per_section":
        return len(tables) > 1
    if mode == "single" or len(tables) < 2:
        return False
    big = [t for t in tables if len(t.rows) > SPLIT_TABLE_ROWS]
    return len(big) >= 1 and (len(big) >= 2 or
                              sum(len(t.rows) for t in tables) > SPLIT_TOTAL_ROWS
                              or len(tables) >= 3)


def build_workbook(tables, *, church=None, title=None, period="", filters=(),
                   sheet_mode="auto", sheet_title=None, table_titles=True):
    """Write ``tables`` (a list of :class:`XlTable`) into a styled workbook.

    ``sheet_mode``: ``auto`` (a sheet per table when there are several large
    tables), ``single`` (stack every table on one sheet) or ``per_section``.
    Every sheet carries the church / title / period / filter heading."""
    import openpyxl
    wb = openpyxl.Workbook()
    taken = set()
    split = _should_split(tables, sheet_mode)
    groups = [[t] for t in tables] if split else [tables]
    for gi, group in enumerate(groups):
        ws = wb.active if gi == 0 else wb.create_sheet()
        if split:
            name = group[0].title or f"Table {gi + 1}"
        else:
            name = sheet_title or title or "Report"
        ws.title = _safe_sheet_title(name, taken)
        r = _write_heading(ws, church, title, period, filters)
        block_end = r - 1
        widths, ncols = {}, 0
        header_rows = []
        if not group:
            from openpyxl.styles import Font
            ws.cell(row=r, column=1, value="Nothing to report for this period."
                    ).font = Font(italic=True)
        for t in group:
            r, header_row = _write_table(ws, t, r, widths,
                                         show_title=table_titles)
            header_rows.append(header_row)
            ncols = max(ncols, len(t.columns),
                        max((len(x) for x in t.rows), default=0))
        if len(header_rows) == 1:
            freeze, repeat = header_rows[0] + 1, (header_rows[0], header_rows[0])
        elif header_rows:
            # several tables share the sheet: keep the report heading in view
            freeze = block_end + 1 if block_end > 0 else None
            repeat = (1, block_end) if block_end > 0 else None
        else:
            freeze, repeat = None, None
        _finish_sheet(ws, widths, freeze, repeat, ncols)
    return wb


def workbook_response(wb, filename):
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type=XLSX_CONTENT_TYPE)
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


def xlsx_response(filename, header, rows, title=None, church=None,
                  row_highlight=None, period="", filters=()):
    """A styled one-table .xlsx (the legacy pages' download).

    Column formats are read from the values (money, counts, dates) and
    subtotal / total rows from their labels, so every existing caller gets
    the shared formatting without change.

    `row_highlight`, if given, is a list of booleans the same length as `rows`;
    a True row gets a light brass fill — generic enough for any export that
    wants to flag rows (e.g. pending receipt's repeated-name warning), so a
    highlight need never be built twice."""
    rows = [list(r) for r in rows]
    table = XlTable(title="", columns=[XlColumn(str(h) if h is not None else "")
                                       for h in header],
                    rows=rows, styles=[infer_style(r) for r in rows],
                    highlight=list(row_highlight or []))
    wb = build_workbook([table], church=church, title=title, period=period,
                        filters=filters, sheet_mode="single",
                        table_titles=False)
    return workbook_response(wb, filename)
