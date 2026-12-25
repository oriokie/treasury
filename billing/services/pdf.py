"""Invoice, credit note and receipt PDFs (reportlab): Treasury's colours, the
amount in large type at the top, and a box that says how to pay."""
import io
from decimal import Decimal

from django.utils import timezone

from billing.models import BillingSettings

GREEN, BRASS, INK, SOFT, MUTED = "#0b6b4f", "#c98f2f", "#0f1c18", "#3a4a44", "#5d6c66"
LINE, TINT, RED, RED_TINT = "#dfe6e2", "#eef6f2", "#a8332a", "#fbefed"
AMBER, AMBER_TINT, GREY_TINT = "#8a5a0b", "#fcf3e0", "#f3f5f4"


def _fmt_money(currency, value):
    return f"{currency} {Decimal(value):,.2f}"


def _plain(number):
    """16 for 16.00, 1.5 for 1.50."""
    return f"{Decimal(number).normalize():f}"


def _fmt_date(day):
    return day.strftime("%-d %b %Y") if day else ""


def _esc(text):
    from xml.sax.saxutils import escape
    return escape(str(text or "")).replace("\n", "<br/>")


def _doc(build, title, settings):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate
    business = settings.business_name or "Treasury"

    def page(canvas, doc):
        width, height = A4
        canvas.saveState()
        canvas.setFillColor(HexColor(GREEN))
        canvas.rect(0, height - 4 * mm, width, 4 * mm, stroke=0, fill=1)
        canvas.setFillColor(HexColor(BRASS))
        canvas.rect(0, height - 4 * mm, 34 * mm, 4 * mm, stroke=0, fill=1)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(HexColor(MUTED))
        canvas.drawString(18 * mm, 10 * mm, f"{business}  ·  {title}")
        canvas.drawRightString(width - 18 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, title=title, author=business)
    width, height = A4
    frame = Frame(18 * mm, 18 * mm, width - 36 * mm, height - 34 * mm, leftPadding=0,
                  rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates(PageTemplate(frames=[frame], onPage=page))
    doc.build(build(width - 36 * mm))
    return buf.getvalue()


def _styles():
    from reportlab.lib.styles import ParagraphStyle

    def style(name, size, leading, color=SOFT, bold=False, **kw):
        return ParagraphStyle(name, fontName="Helvetica-Bold" if bold else "Helvetica",
                              fontSize=size, leading=leading, textColor=color, **kw)
    return {
        "business": style("business", 13, 17, INK, True),
        "title": style("title", 20, 24, INK, True, alignment=2),
        "number": style("number", 10, 14, SOFT, alignment=2),
        "label": style("label", 8, 11, MUTED),
        "amount": style("amount", 22, 27, INK, True),
        "h": style("h", 10.5, 14, INK, True, spaceBefore=12, spaceAfter=5),
        "p": style("p", 9, 13),
        "strong": style("strong", 9, 13, INK, True),
        "right": style("right", 9, 13, alignment=2),
        "right-strong": style("right-strong", 9, 13, INK, True, alignment=2),
        "total": style("total", 11, 14, INK, True, alignment=2),
        "small": style("small", 8, 11, MUTED),
    }


def _header(settings, st, width, title, number):
    from reportlab.platypus import Paragraph, Table
    contact = [settings.business_address, settings.business_email, settings.business_phone,
               f"KRA PIN {settings.business_pin}" if settings.business_pin else ""]
    left = [Paragraph(_esc(settings.business_name or "Treasury"), st["business"]),
            Paragraph("<br/>".join(_esc(c) for c in contact if c), st["small"])]
    t = Table([[left, [Paragraph(_esc(title), st["title"]),
                       Paragraph(_esc(number), st["number"])]]],
              colWidths=[width * .56, width * .44])
    t.setStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (0, 0), 0),
                ("RIGHTPADDING", (-1, 0), (-1, 0), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 12)])
    return t


def _panel(st, width, label, amount, note, facts, tint, color):
    """The amount, large, with the dates beside it."""
    from reportlab.lib.colors import HexColor
    from reportlab.platypus import Paragraph, Table
    left = [Paragraph(_esc(label), st["label"]), Paragraph(_esc(amount), st["amount"])]
    if note:
        left.append(Paragraph(f'<font color="{color}"><b>{_esc(note)}</b></font>', st["p"]))
    rows = [[Paragraph(_esc(k), st["label"]), Paragraph(_esc(v), st["strong"])]
            for k, v in facts if v]
    right = Table(rows, colWidths=[width * .14, width * .28]) if rows else ""
    if rows:
        right.setStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)])
    t = Table([[left, right]], colWidths=[width * .56, width * .44])
    t.setStyle([("BACKGROUND", (0, 0), (-1, -1), HexColor(tint)),
                ("ROUNDEDCORNERS", [8, 8, 8, 8]), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (0, 0), 14), ("RIGHTPADDING", (-1, 0), (-1, 0), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 12), ("BOTTOMPADDING", (0, 0), (-1, -1), 13)])
    return t


def _bill_to(invoice, st, heading="Bill to"):
    from reportlab.platypus import Paragraph
    rest = [invoice.bill_to_address, invoice.bill_to_email, invoice.bill_to_phone,
            f"KRA PIN {invoice.bill_to_pin}" if invoice.bill_to_pin else ""]
    return [Paragraph(heading, st["h"]),
            Paragraph(_esc(invoice.bill_to_name or invoice.church.name), st["strong"]),
            Paragraph("<br/>".join(_esc(x) for x in rest if x), st["p"])]


def ways_to_pay(invoice, settings):
    """Each way to pay an invoice: (name, ((label, value), …), what to know).
    The invoice email says the same."""
    ref = invoice.payment_reference or ""
    out = []
    if settings.mpesa_shortcode:
        out.append(("M-Pesa Pay Bill",
                    (("Business number", settings.mpesa_shortcode), ("Account number", ref)),
                    "It is matched to this invoice at once." if settings.mpesa_enabled else ""))
    if settings.bank_account_number:
        out.append(("Bank transfer",
                    (("Bank", ", ".join(x for x in (settings.bank_name, settings.bank_branch)
                                        if x)),
                     ("Account name", settings.bank_account_name),
                     ("Account number", settings.bank_account_number),
                     ("SWIFT", settings.bank_swift), ("Reference", ref)), ""))
    if settings.cash_enabled:
        out.append(("Cash", (("Quote", ref),),
                    " ".join(x for x in ((settings.cash_instructions or "").strip(),
                                         "Keep the receipt you are given.") if x)))
    if not out:
        out.append(("Your payment", (("Quote", ref),), ""))
    return out


def _how_to_pay(invoice, settings, st, width):
    from reportlab.lib.colors import HexColor
    from reportlab.platypus import KeepTogether, Paragraph, Table
    ways = ways_to_pay(invoice, settings)
    cells = []
    for name, rows, note in ways:
        cell = [Paragraph(_esc(name), st["strong"])]
        cell += [Paragraph(f'<font color="{MUTED}">{_esc(k)}</font>  '
                           f'<font color="{INK}"><b>{_esc(v)}</b></font>', st["p"])
                 for k, v in rows if v]
        if note:
            cell.append(Paragraph(_esc(note), st["small"]))
        cells.append(cell)
    t = Table([cells], colWidths=[width / len(cells)] * len(cells))
    t.setStyle([("BOX", (0, 0), (-1, -1), 0.8, HexColor(LINE)),
                ("INNERGRID", (0, 0), (-1, -1), 0.8, HexColor(LINE)),
                ("ROUNDEDCORNERS", [8, 8, 8, 8]), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 12)])
    return [KeepTogether([Paragraph("How to pay", st["h"]), t])]


def _standing(invoice, today):
    """What the panel of an invoice says: (label, amount, note, tint, colour)."""
    left = max(invoice.balance, 0)
    if invoice.status == invoice.DRAFT:
        return "Total", invoice.total, "Draft, not sent yet", GREY_TINT, MUTED
    if invoice.status == invoice.VOID:
        return "Nothing to pay", 0, "This invoice is cancelled", GREY_TINT, MUTED
    if left == 0:
        when = f" on {_fmt_date(timezone.localdate(invoice.paid_at))}" if invoice.paid_at else ""
        return "Paid", invoice.amount_paid or invoice.total, f"Paid in full{when}", TINT, GREEN
    due = _fmt_date(invoice.due_date)
    label = "Left to pay" if invoice.amount_paid or invoice.amount_credited else "Amount due"
    if invoice.is_overdue(today):
        return label, left, f"Was due on {due}", RED_TINT, RED
    return label, left, f"Due on {due}" if due else "", TINT, GREEN


def _totals(invoice):
    """The rows under the lines: (label, value, strong?)."""
    cur = invoice.currency
    rows = []
    if invoice.vat_enabled:
        label = f"{invoice.vat_label} {_plain(invoice.vat_rate)}%"
        if invoice.prices_include_vat:
            rows += [("Total (incl. VAT)", _fmt_money(cur, invoice.total), True),
                     (f"Of which {label}", f"{invoice.vat_amount:,.2f}", False),
                     ("Before VAT", f"{invoice.subtotal:,.2f}", False)]
        else:
            rows += [("Before VAT", f"{invoice.subtotal:,.2f}", False),
                     (label, f"{invoice.vat_amount:,.2f}", False),
                     ("Total", _fmt_money(cur, invoice.total), True)]
    else:
        rows.append(("Total", _fmt_money(cur, invoice.total), True))
    if invoice.amount_credited:
        rows.append(("Credited", f"-{invoice.amount_credited:,.2f}", False))
    if invoice.amount_paid:
        rows.append(("Paid", f"-{invoice.amount_paid:,.2f}", False))
    if invoice.amount_credited or invoice.amount_paid:
        rows.append(("Balance due", _fmt_money(cur, max(invoice.balance, 0)), True))
    return rows


def _lines(invoice, st, width):
    from reportlab.lib.colors import HexColor
    from reportlab.platypus import Paragraph, Table
    head = [Paragraph("Description", st["label"])]
    right = st["label"].clone("label-right", alignment=2)
    head += [Paragraph(x, right) for x in ("Qty", "Unit price", "Amount")]
    rows = [head]
    for line in invoice.lines.all():
        rows.append([Paragraph(_esc(line.description), st["strong"]),
                     Paragraph(_plain(line.quantity), st["right"]),
                     Paragraph(f"{line.unit_price:,.2f}", st["right"]),
                     Paragraph(f"{line.amount:,.2f}", st["right-strong"])])
    t = Table(rows, colWidths=[width * .54, width * .1, width * .18, width * .18],
              repeatRows=1)
    t.setStyle([("LINEBELOW", (0, 0), (-1, 0), 1, HexColor(GREEN)),
                ("LINEBELOW", (0, 1), (-1, -1), 0.5, HexColor(LINE)),
                ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (0, -1), 0),
                ("RIGHTPADDING", (-1, 0), (-1, -1), 0), ("TOPPADDING", (0, 1), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 7)])
    return t


def _totals_table(invoice, st, width):
    from reportlab.lib.colors import HexColor
    from reportlab.platypus import Paragraph, Table
    rows = [["", Paragraph(_esc(k), st["right-strong" if strong else "right"]),
             Paragraph(_esc(v), st["total" if strong else "right"])]
            for k, v, strong in _totals(invoice)]
    t = Table(rows, colWidths=[width * .46, width * .28, width * .26])
    t.setStyle([("LINEABOVE", (1, i), (-1, i), 0.8, HexColor(LINE))
                for i, (_, _, strong) in enumerate(_totals(invoice)) if strong and i]
               + [("RIGHTPADDING", (-1, 0), (-1, -1), 0), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                  ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)])
    return t


def invoice_pdf(invoice):
    from reportlab.platypus import Paragraph, Spacer
    settings = BillingSettings.get()
    st = _styles()
    title = "Tax invoice" if invoice.vat_enabled else "Invoice"
    if invoice.status == invoice.DRAFT:
        title = "Draft invoice"
    number = invoice.number or "(no number yet)"

    def build(width):
        label, amount, note, tint, color = _standing(invoice, timezone.localdate())
        period = ""
        if invoice.period_start and invoice.period_end:
            period = f"{_fmt_date(invoice.period_start)} to {_fmt_date(invoice.period_end)}"
        flow = [_header(settings, st, width, title, number),
                _panel(st, width, label, _fmt_money(invoice.currency, amount), note, [
                    ("Invoice date", _fmt_date(invoice.issue_date)),
                    ("Due date", _fmt_date(invoice.due_date)), ("Covers", period)],
                    tint, color)]
        flow += _bill_to(invoice, st)
        flow += [Spacer(1, 12), _lines(invoice, st, width), Spacer(1, 4),
                 _totals_table(invoice, st, width)]
        if invoice.status not in (invoice.PAID, invoice.VOID):
            flow += _how_to_pay(invoice, settings, st, width)
        if invoice.notes:
            flow += [Paragraph("Notes", st["h"]), Paragraph(_esc(invoice.notes), st["p"])]
        if settings.invoice_footer:
            flow += [Spacer(1, 14), Paragraph(_esc(settings.invoice_footer), st["small"])]
        return flow
    return _doc(build, f"{title} {invoice.number or ''}".strip(), settings)


def credit_note_pdf(note):
    from reportlab.platypus import Paragraph
    settings = BillingSettings.get()
    st = _styles()
    inv = note.invoice

    def build(width):
        vat = (f"Of which {inv.vat_label} {note.vat_amount:,.2f}" if note.vat_amount else "")
        return [_header(settings, st, width, "Credit note", note.number),
                _panel(st, width, "Amount credited", _fmt_money(inv.currency, note.amount), vat,
                       [("Date", _fmt_date(note.issue_date)), ("Against invoice", inv.number)],
                       TINT, GREEN),
                *_bill_to(inv, st, "To"),
                Paragraph("Reason", st["h"]), Paragraph(_esc(note.reason), st["p"])]
    return _doc(build, f"Credit note {note.number}", settings)


def receipt_pdf(payment):
    from reportlab.platypus import Paragraph
    settings = BillingSettings.get()
    st = _styles()
    inv = payment.invoice

    def build(width):
        flow = [_header(settings, st, width, "Receipt", payment.receipt_number),
                _panel(st, width, "Received, with thanks",
                       _fmt_money(payment.currency, payment.amount), "",
                       [("Date", _fmt_date(timezone.localdate(payment.received_at))),
                        ("Paid by", payment.get_method_display()),
                        ("Reference", payment.reference),
                        ("Received by", payment.received_by)], TINT, GREEN)]
        if inv:
            left = max(inv.balance, 0)
            flow += _bill_to(inv, st, "Received from")
            flow += [Paragraph("For", st["h"]),
                     Paragraph(f"Invoice {_esc(inv.number)}, "
                               f"{_fmt_money(inv.currency, inv.total)}", st["strong"]),
                     Paragraph(f"{_fmt_money(inv.currency, left)} is still to pay on it."
                               if left else "It is paid in full.", st["p"])]
        return flow
    return _doc(build, f"Receipt {payment.receipt_number}", settings)
