"""The PDF export of an engine report, laid out like a printed statement.

What a reader gets:
  * a letterhead on the first page (church, conference, report title, the
    period and every filter set) and a running head on the rest;
  * tables that fit the page: columns sized to their content, long text
    wrapped, figures right-aligned in each column's own format (money,
    whole numbers, counts, percentages), negatives in brackets on an
    accounting report, subtotals and totals ruled and bold, the header row
    repeated on every page, and landscape pages when a table is wide;
  * KPI figures as boxes, signature blocks with lines, charts as images,
    commentary and notes as text;
  * a footer on every page: when it was printed and by whom, the church,
    and "Page X of Y".

Only presentation lives here. Every figure is the section data the engine
built: nothing is recalculated.
"""
import datetime as _dt
import io
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape as _xml_escape

from django.utils import timezone

# ---------------------------------------------------------------- fonts ---

_FONTS = ("Helvetica", "Helvetica-Bold", "Helvetica-Oblique", False)


def fonts():
    """(regular, bold, italic, unicode_ok). The built-in Helvetica family, so
    every server produces the same document with nothing to install; text is
    narrowed to what it can draw (see clean())."""
    return _FONTS


_ASCII_FALLBACK = {"✓": "Yes", "✔": "Yes", "✗": "No", "✘": "No", "→": "->",
                   "←": "<-", "↑": "^", "↓": "v", "≥": ">=", "≤": "<=",
                   "≈": "~", "₳": "", "★": "*", "◎": "", "⚠": "!"}


def clean(text):
    """Text safe for the font in use (and for ReportLab's mini-markup)."""
    s = "" if text is None else str(text)
    if not fonts()[3]:
        s = "".join(_ASCII_FALLBACK.get(ch, ch) for ch in s)
        s = s.encode("cp1252", "replace").decode("cp1252")
    return _xml_escape(s)


# ---------------------------------------------------------- formatting ---

def _number(v):
    if isinstance(v, bool) or v is None or v == "":
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    try:
        return Decimal(str(v).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def fmt_value(v, col=None, accounting=False, row_fmt=""):
    """A cell as the reader should see it: the column's own format, and
    negatives in brackets on an accounting report."""
    if v is None or v == "":
        return ""
    kind = row_fmt or (getattr(col, "fmt", "") if col is not None else "")
    numeric = col is None or getattr(col, "numeric", False) or bool(row_fmt)
    if kind in ("text", "date", "id") or not numeric:
        if isinstance(v, (_dt.date, _dt.datetime)):
            return f"{v:%d %b %Y}"
        if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) \
                and kind != "id" and not numeric:
            return f"{v:,.2f}" if isinstance(v, (float, Decimal)) else f"{v:,}"
        return str(v)
    n = _number(v)
    if n is None:
        return str(v)
    if kind == "count":
        text = f"{abs(n):,.0f}"
    elif kind == "percent":
        text = f"{abs(n):,.1f}%"
    else:
        places = getattr(col, "places", 2) if col is not None else 2
        text = f"{abs(n):,.{places}f}"
    if n < 0:
        return f"({text})" if accounting else f"-{text}"
    return text


class _Whole:
    """A stand-in money column read to the shilling (KPI figures)."""
    numeric, places, fmt = True, 0, ""


_WHOLE = _Whole()


# ------------------------------------------------------------- canvas ---

def _numbered_canvas(draw_page):
    """A canvas that knows the page count, so each footer can say
    "Page X of Y"."""
    from reportlab.pdfgen import canvas as _canvas

    class NumberedCanvas(_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved = []

        def showPage(self):
            self._saved.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved)
            for state in self._saved:
                self.__dict__.update(state)
                draw_page(self, total)
                super().showPage()
            super().save()

    return NumberedCanvas


# ------------------------------------------------------------- render ---

def _visible_sections(rendered, visible_in):
    return [s for s in rendered.sections if visible_in(s, "pdf")]


def _widest(sections):
    return max((len(s.columns) for s in sections
                if s.kind not in ("chart", "commentary", "info", "heading",
                                  "keyvalue", "kpi", "signature")
                and s.columns), default=0)


def render_pdf(rendered, *, church=None, request=None, branding=None,
               visible_in=None, group_of=None, breaks_before=None,
               health_line="", period="", filters=()):
    """Bytes of the PDF for a RenderedReport."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT, TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (CondPageBreak, HRFlowable, KeepTogether,
                                    PageBreak,
                                    Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    regular, bold, italic, _uni = fonts()
    brand = branding or {}
    primary = colors.HexColor(brand.get("primary_colour") or "#1f5f4f")
    brass = colors.HexColor("#b07d2c")
    ink = colors.HexColor("#1b2420")
    muted = colors.HexColor("#5f6b66")
    rule = colors.HexColor("#d9d2bf")
    zebra = colors.HexColor("#f7f4ec")
    tint = colors.HexColor("#eef4f1")
    neg_ink = colors.HexColor("#9b1c1c")
    accounting = bool(getattr(rendered.report, "accounting", False))

    sections = _visible_sections(rendered, visible_in)
    # the report's own paper orientation when it sets one (the same rule as
    # the printed page), otherwise landscape only when a table is wide
    orientation = getattr(rendered.report, "print_orientation", "") or ""
    if orientation in ("landscape", "portrait"):
        wide = orientation == "landscape"
    else:
        wide = _widest(sections) > 7
    page = landscape(A4) if wide else A4
    margin_x, margin_top, margin_bottom = 16 * mm, 20 * mm, 18 * mm
    frame_w = page[0] - 2 * margin_x

    # ---- styles
    base = getSampleStyleSheet()
    st = {
        "body": ParagraphStyle("TrBody", parent=base["Normal"], fontName=regular,
                               fontSize=9, leading=12, textColor=ink),
        "small": ParagraphStyle("TrSmall", parent=base["Normal"], fontName=regular,
                                fontSize=7.5, leading=9.5, textColor=muted),
        "note": ParagraphStyle("TrNote", parent=base["Normal"], fontName=italic,
                               fontSize=8, leading=10.5, textColor=muted,
                               spaceBefore=3),
        "church": ParagraphStyle("TrChurch", parent=base["Title"], fontName=bold,
                                 fontSize=17, leading=21, textColor=primary,
                                 alignment=TA_CENTER, spaceAfter=1),
        "sub": ParagraphStyle("TrSub", parent=base["Normal"], fontName=regular,
                              fontSize=8.5, leading=11, textColor=muted,
                              alignment=TA_CENTER),
        "title": ParagraphStyle("TrTitle", parent=base["Heading1"], fontName=bold,
                                fontSize=14, leading=18, textColor=ink,
                                alignment=TA_CENTER, spaceBefore=6, spaceAfter=1),
        "period": ParagraphStyle("TrPeriod", parent=base["Normal"], fontName=regular,
                                 fontSize=9.5, leading=12, textColor=ink,
                                 alignment=TA_CENTER),
        "group": ParagraphStyle("TrGroup", parent=base["Heading1"], fontName=bold,
                                fontSize=13, leading=16, textColor=primary,
                                spaceBefore=6, spaceAfter=2, keepWithNext=1),
        "h2": ParagraphStyle("TrH2", parent=base["Heading2"], fontName=bold,
                             fontSize=10.5, leading=13, textColor=primary,
                             spaceBefore=4, spaceAfter=4),
        "cell": ParagraphStyle("TrCell", parent=base["Normal"], fontName=regular,
                               fontSize=8, leading=9.8, textColor=ink),
        "cell_b": ParagraphStyle("TrCellB", parent=base["Normal"], fontName=bold,
                                 fontSize=8, leading=9.8, textColor=ink),
        "head": ParagraphStyle("TrHead", parent=base["Normal"], fontName=bold,
                               fontSize=7.8, leading=9.5, textColor=colors.white),
        "head_r": ParagraphStyle("TrHeadR", parent=base["Normal"], fontName=bold,
                                 fontSize=7.8, leading=9.5, textColor=colors.white,
                                 alignment=TA_RIGHT),
        "kpi_l": ParagraphStyle("TrKpiL", parent=base["Normal"], fontName=regular,
                                fontSize=7.5, leading=9.5, textColor=muted),
        "kpi_v": ParagraphStyle("TrKpiV", parent=base["Normal"], fontName=bold,
                                fontSize=12.5, leading=15, textColor=ink),
    }

    currency = ""
    try:
        from core.models import SiteConfig
        currency = SiteConfig.get().currency_symbol or ""
    except Exception:  # noqa: BLE001
        pass

    printed_by = ""
    if request is not None and getattr(request, "user", None) is not None \
            and request.user.is_authenticated:
        printed_by = request.user.get_full_name() or request.user.get_username()
    printed_at = timezone.localtime() if timezone.is_aware(timezone.now()) \
        else _dt.datetime.now()
    church_name = brand.get("church_name") or church or ""
    title = rendered.report.title

    # ---- page furniture
    def draw_page(canvas, total):
        canvas.saveState()
        w, h = page
        n = canvas.getPageNumber()
        if n > 1:
            canvas.setFont(bold, 8)
            canvas.setFillColor(primary)
            canvas.drawString(margin_x, h - 12 * mm, clean_plain(church_name))
            canvas.setFont(regular, 8)
            canvas.setFillColor(muted)
            canvas.drawRightString(w - margin_x, h - 12 * mm,
                                   clean_plain(f"{title} · {period}" if period else title))
            canvas.setStrokeColor(rule)
            canvas.setLineWidth(0.6)
            canvas.line(margin_x, h - 13.8 * mm, w - margin_x, h - 13.8 * mm)
        canvas.setStrokeColor(brass)
        canvas.setLineWidth(0.8)
        canvas.line(margin_x, 13.5 * mm, w - margin_x, 13.5 * mm)
        canvas.setFont(regular, 7.5)
        canvas.setFillColor(muted)
        stamp = f"Printed {printed_at:%d %b %Y %H:%M}"
        if printed_by:
            stamp += f" by {printed_by}"
        canvas.drawString(margin_x, 9 * mm, clean_plain(stamp))
        if brand.get("footer_text"):
            canvas.drawCentredString(w / 2, 9 * mm, clean_plain(brand["footer_text"])[:110])
        elif church_name:
            canvas.drawCentredString(w / 2, 9 * mm, clean_plain(church_name))
        if brand.get("show_page_numbers", True):
            canvas.drawRightString(w - margin_x, 9 * mm, f"Page {n} of {total}")
        if brand.get("watermark_text"):
            canvas.setFont(bold, 54)
            canvas.setFillColor(colors.Color(0.5, 0.5, 0.5, alpha=0.08))
            canvas.translate(w / 2, h / 2)
            canvas.rotate(35)
            canvas.drawCentredString(0, 0, clean_plain(brand["watermark_text"]))
        canvas.restoreState()

    # ---- the story
    story = []
    if brand.get("header_text"):
        story.append(Paragraph(clean(brand["header_text"]), st["sub"]))
    if church_name:
        story.append(Paragraph(clean(church_name), st["church"]))
    org = " · ".join(x for x in (brand.get("conference"), brand.get("region")) if x)
    if org:
        story.append(Paragraph(clean(org), st["sub"]))
    story.append(Paragraph(clean(title), st["title"]))
    if period:
        story.append(Paragraph(clean(period), st["period"]))
    if filters:
        story.append(Paragraph(clean(" · ".join(f"{k}: {v}" for k, v in filters)),
                               st["sub"]))
    if health_line:
        story.append(Spacer(1, 1 * mm))
        story.append(Paragraph(f"<b>{clean(health_line)}</b>", st["period"]))
    story.append(Spacer(1, 2.5 * mm))
    story.append(HRFlowable(width="100%", thickness=1.4, color=primary,
                            spaceAfter=1))
    story.append(HRFlowable(width="100%", thickness=0.5, color=brass,
                            spaceAfter=7))

    def table_for(section):
        cols = section.columns
        n = len(cols)
        small = n > 9
        cell = ParagraphStyle("c", parent=st["cell"], fontSize=7.2 if small else 8,
                              leading=8.8 if small else 9.8)
        cell_b = ParagraphStyle("cb", parent=cell, fontName=bold)
        head = ParagraphStyle("h", parent=st["head"], fontSize=7 if small else 7.8)
        head_r = ParagraphStyle("hr", parent=st["head_r"], fontSize=7 if small else 7.8)
        body_rows, levels = [], []
        for r in section.rows:
            level = (r.meta or {}).get("level") or ("subtotal" if r.emphasis else "")
            row_fmt = (r.meta or {}).get("fmt", "")
            body_rows.append([("" if level == "heading" and c.numeric else
                               fmt_value(r.cells.get(c.key), c, accounting,
                                         row_fmt if c.numeric else ""))
                              for c in cols])
            levels.append(level)
        if section.total is not None:
            body_rows.append([fmt_value(section.total.cells.get(c.key), c, accounting)
                              for c in cols])
            levels.append("total")

        # widths: figures sized to fit, text shares the rest by its length
        char = (cell.fontSize * 0.55)
        desired = []
        for i, c in enumerate(cols):
            longest = max([len(c.label or "")] + [len(row[i]) for row in body_rows[:400]] or [4])
            if c.numeric:
                desired.append(min(max(longest * char + 10, 16 * mm), 34 * mm))
            else:
                desired.append(min(max(min(longest, 70) * char + 10, 18 * mm), 95 * mm))
        total_w = sum(desired)
        text_idx = [i for i, c in enumerate(cols) if not c.numeric]
        if total_w < frame_w and text_idx:
            extra = frame_w - total_w
            text_total = sum(desired[i] for i in text_idx)
            for i in text_idx:
                desired[i] += extra * desired[i] / text_total
        elif total_w > frame_w:
            fixed = sum(d for i, d in enumerate(desired) if i not in text_idx)
            room = frame_w - fixed
            text_total = sum(desired[i] for i in text_idx)
            if text_idx and room > 14 * mm * len(text_idx):
                for i in text_idx:
                    desired[i] = room * desired[i] / text_total
            else:
                scale = frame_w / total_w
                desired = [d * scale for d in desired]

        def head_cell(c, i):
            label = c.label or ("Item" if i == 0 else "Amount" if c.numeric else "")
            return Paragraph(clean(label), head_r if c.numeric else head)

        data = [[head_cell(c, i) for i, c in enumerate(cols)]]
        for row, level in zip(body_rows, levels):
            strong = level in ("subtotal", "grand", "total", "heading")
            out = []
            for c, text in zip(cols, row):
                if c.numeric:
                    out.append(text)
                else:
                    out.append(Paragraph(clean(text) or "&nbsp;", cell_b if strong else cell))
            data.append(out)

        style = [
            ("BACKGROUND", (0, 0), (-1, 0), primary),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("FONTNAME", (0, 1), (-1, -1), regular),
            ("FONTSIZE", (0, 1), (-1, -1), cell.fontSize),
            ("TEXTCOLOR", (0, 1), (-1, -1), ink),
            ("TOPPADDING", (0, 0), (-1, -1), 2.6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.6),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("LINEBELOW", (0, 1), (-1, -1), 0.25, rule),
        ]
        for i, c in enumerate(cols):
            if c.numeric:
                style.append(("ALIGN", (i, 1), (i, -1), "RIGHT"))
        for ri, (row, level) in enumerate(zip(body_rows, levels), start=1):
            if ri % 2 == 0 and not level:
                style.append(("BACKGROUND", (0, ri), (-1, ri), zebra))
            if level in ("subtotal", "grand", "total", "heading"):
                style.append(("FONTNAME", (0, ri), (-1, ri), bold))
            if level == "heading":
                style.append(("LINEBELOW", (0, ri), (-1, ri), 0.6, muted))
            elif level == "subtotal":
                style.append(("LINEABOVE", (0, ri), (-1, ri), 0.6, ink))
            elif level in ("grand", "total"):
                style.append(("BACKGROUND", (0, ri), (-1, ri), tint))
                style.append(("LINEABOVE", (0, ri), (-1, ri), 1, ink))
                style.append(("LINEBELOW", (0, ri), (-1, ri), 1.4, ink))
            for ci, (c, text) in enumerate(zip(cols, row)):
                if c.numeric and (text.startswith("-") or text.startswith("(")):
                    style.append(("TEXTCOLOR", (ci, ri), (ci, ri), neg_ink))
        t = Table(data, colWidths=desired, repeatRows=1, hAlign="LEFT")
        t.setStyle(TableStyle(style))
        return t

    def keyvalue_for(section):
        value_w = min(48 * mm, frame_w * 0.32)
        label_w = min(frame_w - value_w, 130 * mm)
        data, style = [], [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("FONTNAME", (0, 0), (-1, -1), regular),
            ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("TOPPADDING", (0, 0), (-1, -1), 2.4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.4),
            ("LINEBELOW", (0, 0), (-1, -1), 0.25, rule),
        ]
        val_col = section.columns[1] if len(section.columns or []) > 1 else None
        for ri, r in enumerate(section.rows):
            level = (r.meta or {}).get("level") or ("subtotal" if r.emphasis else "")
            row_fmt = (r.meta or {}).get("fmt", "")
            value = "" if level == "heading" else fmt_value(
                r.cells.get("value"), val_col, accounting, row_fmt or (
                    "" if val_col is not None else ""))
            strong = level in ("subtotal", "grand", "total", "heading")
            data.append([Paragraph(clean(r.cells.get("label", "")),
                                   st["cell_b"] if strong else st["cell"]), value])
            if strong:
                style.append(("FONTNAME", (0, ri), (-1, ri), bold))
            if level == "subtotal":
                style.append(("LINEABOVE", (0, ri), (-1, ri), 0.6, ink))
            elif level in ("grand", "total"):
                style.append(("BACKGROUND", (0, ri), (-1, ri), tint))
                style.append(("LINEABOVE", (0, ri), (-1, ri), 1, ink))
                style.append(("LINEBELOW", (0, ri), (-1, ri), 1.4, ink))
            if value.startswith("-") or value.startswith("("):
                style.append(("TEXTCOLOR", (1, ri), (1, ri), neg_ink))
        if not data:
            return None
        t = Table(data, colWidths=[label_w, value_w], hAlign="LEFT")
        t.setStyle(TableStyle(style))
        return t

    def kpi_for(section):
        per_row = 4 if not wide else 5
        boxes = []
        for r in section.rows:
            disp = r.cells.get("display")
            value = disp if disp not in (None, "") else (
                (f"{currency} " if currency else "") +
                fmt_value(r.cells.get("value"), _WHOLE, accounting))
            parts = [Paragraph(clean(r.cells.get("label", "")), st["kpi_l"]),
                     Paragraph(clean(value), st["kpi_v"])]
            if r.cells.get("sub"):
                parts.append(Paragraph(clean(r.cells.get("sub")), st["kpi_l"]))
            boxes.append(parts)
        if not boxes:
            return None
        rows = [boxes[i:i + per_row] for i in range(0, len(boxes), per_row)]
        for row in rows:
            row.extend([""] * (per_row - len(row)))
        gap = 3 * mm
        t = Table(rows, colWidths=[(frame_w - gap * (per_row - 1)) / per_row] * per_row,
                  hAlign="LEFT")
        style = [("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("TOPPADDING", (0, 0), (-1, -1), 5),
                 ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                 ("LEFTPADDING", (0, 0), (-1, -1), 6)]
        for ri, row in enumerate(rows):
            for ci, cell in enumerate(row):
                if cell:
                    style += [("BOX", (ci, ri), (ci, ri), 0.6, rule),
                              ("LINEABOVE", (ci, ri), (ci, ri), 2,
                               primary if ci % 2 == 0 else brass),
                              ("BACKGROUND", (ci, ri), (ci, ri), colors.white)]
        t.setStyle(TableStyle(style))
        return t

    def signature_row_for(section):
        """Signatories side by side, as on the signed Excel workbooks: a line
        to sign on, the role in bold beneath it, then the name from
        Settings."""
        n = len(section.rows)
        if not n:
            return None
        slot = frame_w / n
        line = "_" * 28
        data = [[Paragraph(line, st["cell"]) for _ in section.rows],
                [Paragraph(clean(r.cells.get("role", "")), st["cell_b"])
                 for r in section.rows],
                [Paragraph(clean(r.cells.get("name", "")), st["cell"])
                 for r in section.rows]]
        t = Table(data, colWidths=[slot] * n, hAlign="LEFT")
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                               ("TOPPADDING", (0, 0), (-1, 0), 9 * mm),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
        return t

    def signature_for(section):
        if section.extra.get("signature_style") == "row":
            return signature_row_for(section)
        data = [[Paragraph(clean(c.label), st["small"]) for c in section.columns]]
        for r in section.rows:
            data.append([Paragraph(clean(r.cells.get("role", "")), st["cell"]), "", ""][
                :len(section.columns)])
        widths = [frame_w * 0.34, frame_w * 0.42, frame_w * 0.24][:len(section.columns)]
        t = Table(data, colWidths=widths, hAlign="LEFT", rowHeights=[None] + [11 * mm] * len(section.rows))
        style = [("VALIGN", (0, 1), (-1, -1), "BOTTOM"),
                 ("LINEBELOW", (1, 1), (-1, -1), 0.6, ink)]
        t.setStyle(TableStyle(style))
        return t

    current_group = None
    for s in sections:
        grp = group_of(s) if group_of else ""
        if grp and grp != current_group:
            if current_group is not None and breaks_before and breaks_before(s):
                story.append(PageBreak())
            current_group = grp
            story.append(Paragraph(clean(grp), st["group"]))
            story.append(HRFlowable(width="100%", thickness=0.6, color=brass,
                                    spaceAfter=5))
        if s.kind == "heading":
            story.append(Paragraph(clean(s.extra.get("text", "")), st["group"]))
            continue
        block = []
        if s.title:
            block.append(Paragraph(clean(s.title), st["h2"]))
        if s.kind in ("commentary", "info"):
            for para in (s.extra.get("text", "") or "").split("\n\n"):
                if para.strip():
                    block.append(Paragraph(clean(para.strip()).replace("\n", "<br/>"),
                                           st["body"]))
        elif s.kind == "chart":
            from reports.services.chart_image import render_chart_config
            _, png = render_chart_config(s.extra.get("chart"), s.title)
            if png:
                from reportlab.platypus import Image as RLImage
                from PIL import Image as PILImage
                w_px, h_px = PILImage.open(io.BytesIO(png)).size
                disp_w = min(170 * mm, frame_w)
                block.append(RLImage(io.BytesIO(png), width=disp_w,
                                     height=disp_w * h_px / w_px))
            else:
                block.append(Paragraph("<i>Chart shown on screen.</i>", st["note"]))
        elif s.kind == "kpi":
            t = kpi_for(s)
            if t is not None:
                block.append(t)
        elif s.kind == "signature":
            t = signature_for(s)
            if t is not None:
                block.append(t)
        elif s.kind == "keyvalue" or not s.columns:
            t = keyvalue_for(s)
            block.append(t if t is not None else
                         Paragraph("Nothing to report for this period.", st["note"]))
        elif s.is_empty():
            block.append(Paragraph("Nothing to report for this period.", st["note"]))
        else:
            block.append(table_for(s))
        if s.note:
            block.append(Paragraph(clean(s.note), st["note"]))
        explanation = (s.extra.get("explanation") or "").strip()
        if explanation and explanation != s.note and s.kind not in ("commentary", "info"):
            for para in explanation.split("\n\n"):
                if para.strip():
                    block.append(Paragraph(clean(para.strip()).replace("\n", "<br/>"),
                                           st["body"]))
        # a short section stays on one page with its heading; a long table
        # starts where it is when its heading and a few rows fit, and flows
        # on (its header row repeats on every page)
        rows = len(getattr(s, "rows", []) or [])
        if rows <= 25:
            story.append(KeepTogether(block))
        else:
            story.append(CondPageBreak(45 * mm))
            story.extend(block)
        story.append(Spacer(1, 5 * mm))

    if brand.get("certification_statement"):
        story.append(Spacer(1, 4 * mm))
        story.append(Paragraph(f"<i>{clean(brand['certification_statement'])}</i>",
                               st["body"]))

    # the gap after the last section has nothing to separate, and when the
    # page is full it would start a blank page of its own
    while story and isinstance(story[-1], Spacer):
        story.pop()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=page, leftMargin=margin_x, rightMargin=margin_x,
        topMargin=margin_top, bottomMargin=margin_bottom,
        title=title, author=church_name or "Treasury",
        subject=period or title, creator="Treasury")
    doc.build(story, canvasmaker=_numbered_canvas(draw_page))
    return buf.getvalue()


def clean_plain(text):
    """Like clean() but for canvas strings, which take no markup."""
    s = "" if text is None else str(text)
    if not fonts()[3]:
        s = "".join(_ASCII_FALLBACK.get(ch, ch) for ch in s)
        s = s.encode("cp1252", "replace").decode("cp1252")
    return s
