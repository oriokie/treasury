"""Invoice, credit note and receipt PDFs (reportlab)."""
import io
from decimal import Decimal

from billing.models import BillingSettings


def _fmt_money(currency, value):
    return f"{currency} {Decimal(value):,.2f}"


def _fmt_date(day):
    return day.strftime("%-d %b %Y") if day else ""


def _doc(build):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=16 * mm, bottomMargin=16 * mm)
    doc.build(build())
    return buf.getvalue()


def _styles():
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    ss = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("t", parent=ss["Title"], alignment=0, fontSize=18,
                                spaceAfter=4),
        "h": ParagraphStyle("h", parent=ss["Heading4"], spaceBefore=8, spaceAfter=2),
        "p": ParagraphStyle("p", parent=ss["BodyText"], fontSize=9, leading=12),
        "small": ParagraphStyle("s", parent=ss["BodyText"], fontSize=8, leading=10,
                                textColor="#555555"),
    }


def _esc(text):
    from xml.sax.saxutils import escape
    return escape(text or "").replace("\n", "<br/>")


def _header(settings, st, title, number_rows):
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Table, TableStyle
    business = "<b>" + _esc(settings.business_name or "Treasury") + "</b>"
    for extra in (settings.business_address, settings.business_email,
                  settings.business_phone,
                  f"KRA PIN {settings.business_pin}" if settings.business_pin else ""):
        if extra:
            business += "<br/>" + _esc(extra)
    right = "<br/>".join(f"<b>{_esc(k)}</b> {_esc(v)}" for k, v in number_rows if v)
    t = Table([[Paragraph(business, st["p"]),
                [Paragraph(title, st["title"]), Paragraph(right, st["p"])]]],
              colWidths=["55%", "45%"])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.grey),
                           ("BOTTOMPADDING", (0, 0), (-1, 0), 8)]))
    return t


def _bill_to(invoice, st):
    from reportlab.platypus import Paragraph
    lines = [f"<b>{_esc(invoice.bill_to_name or invoice.church.name)}</b>"]
    for extra in (invoice.bill_to_address, invoice.bill_to_email, invoice.bill_to_phone,
                  f"KRA PIN {invoice.bill_to_pin}" if invoice.bill_to_pin else ""):
        if extra:
            lines.append(_esc(extra))
    return [Paragraph("Bill to", st["h"]), Paragraph("<br/>".join(lines), st["p"])]


def _how_to_pay(invoice, settings, st):
    from reportlab.platypus import Paragraph
    out = [Paragraph("How to pay", st["h"])]
    ref = invoice.payment_reference or ""
    if settings.mpesa_shortcode:
        out.append(Paragraph(
            f"<b>M-Pesa:</b> Lipa na M-Pesa, Pay Bill. Business number "
            f"<b>{_esc(settings.mpesa_shortcode)}</b>, account number <b>{_esc(ref)}</b>."
            + (" The payment is matched to this invoice at once." if settings.mpesa_enabled
               else ""), st["p"]))
    if settings.bank_account_number:
        bank = ", ".join(x for x in (settings.bank_name, settings.bank_branch) if x)
        out.append(Paragraph(
            f"<b>Bank:</b> {_esc(bank)}. Account name {_esc(settings.bank_account_name)}, "
            f"account number <b>{_esc(settings.bank_account_number)}</b>"
            + (f", SWIFT {_esc(settings.bank_swift)}" if settings.bank_swift else "")
            + f". Use <b>{_esc(ref)}</b> as the payment reference.", st["p"]))
    if settings.cash_enabled:
        where = (settings.cash_instructions or "").strip()
        out.append(Paragraph(
            "<b>Cash:</b> " + (_esc(where).replace("\n", "<br/>") + " " if where else "")
            + f"Quote <b>{_esc(ref)}</b> and keep the receipt you are given.", st["p"]))
    if len(out) == 1:
        out.append(Paragraph(f"Quote <b>{_esc(ref)}</b> with your payment.", st["p"]))
    return out


def invoice_pdf(invoice):
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
    settings = BillingSettings.get()
    st = _styles()
    cur = invoice.currency

    def build():
        title = "Tax invoice" if invoice.vat_enabled else "Invoice"
        if invoice.status == invoice.DRAFT:
            title = "Draft invoice"
        flow = [_header(settings, st, title, [
            ("Invoice", invoice.number or "(draft)"),
            ("Date", _fmt_date(invoice.issue_date)),
            ("Due", _fmt_date(invoice.due_date)),
            ("Status", invoice.status_label)])]
        flow += _bill_to(invoice, st)
        flow.append(Spacer(1, 8))
        rows = [["Description", "Qty", "Unit price", "Amount"]]
        for line in invoice.lines.all():
            qty = f"{line.quantity:g}" if line.quantity != 1 else "1"
            rows.append([Paragraph(_esc(line.description), st["p"]), qty,
                         f"{line.unit_price:,.2f}", f"{line.amount:,.2f}"])
        if invoice.vat_enabled:
            label = f"{invoice.vat_label} {invoice.vat_rate:g}%"
            if invoice.prices_include_vat:
                rows.append(["", "", "Total (incl. VAT)", _fmt_money(cur, invoice.total)])
                rows.append(["", "", f"Of which {label}", f"{invoice.vat_amount:,.2f}"])
                rows.append(["", "", "Before VAT", f"{invoice.subtotal:,.2f}"])
            else:
                rows.append(["", "", "Before VAT", f"{invoice.subtotal:,.2f}"])
                rows.append(["", "", label, f"{invoice.vat_amount:,.2f}"])
                rows.append(["", "", "Total", _fmt_money(cur, invoice.total)])
        else:
            rows.append(["", "", "Total", _fmt_money(cur, invoice.total)])
        if invoice.amount_credited:
            rows.append(["", "", "Credited", f"-{invoice.amount_credited:,.2f}"])
        if invoice.amount_paid:
            rows.append(["", "", "Paid", f"-{invoice.amount_paid:,.2f}"])
        rows.append(["", "", "Balance due", _fmt_money(cur, max(invoice.balance, 0))])
        t = Table(rows, colWidths=["58%", "8%", "16%", "18%"], repeatRows=1)
        n_lines = invoice.lines.count()
        t.setStyle(TableStyle([
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, n_lines), (-1, n_lines), 0.5, colors.grey),
            ("FONTNAME", (2, -1), (-1, -1), "Helvetica-Bold")]))
        flow.append(t)
        if invoice.status not in (invoice.PAID, invoice.VOID):
            flow += _how_to_pay(invoice, settings, st)
        if invoice.notes:
            flow += [Paragraph("Notes", st["h"]), Paragraph(_esc(invoice.notes), st["p"])]
        if settings.invoice_footer:
            flow += [Spacer(1, 10), Paragraph(_esc(settings.invoice_footer), st["small"])]
        return flow
    return _doc(build)


def credit_note_pdf(note):
    from reportlab.platypus import Paragraph, Spacer
    settings = BillingSettings.get()
    st = _styles()
    inv = note.invoice

    def build():
        flow = [_header(settings, st, "Credit note", [
            ("Credit note", note.number), ("Date", _fmt_date(note.issue_date)),
            ("Against invoice", inv.number)])]
        flow += _bill_to(inv, st)
        flow += [Spacer(1, 8),
                 Paragraph(f"<b>Amount credited:</b> {_fmt_money(inv.currency, note.amount)}"
                           + (f" (of which {inv.vat_label} {note.vat_amount:,.2f})"
                              if note.vat_amount else ""), st["p"]),
                 Paragraph(f"<b>Reason:</b> {_esc(note.reason)}", st["p"])]
        return flow
    return _doc(build)


def receipt_pdf(payment):
    from reportlab.platypus import Paragraph, Spacer
    settings = BillingSettings.get()
    st = _styles()
    inv = payment.invoice

    def build():
        flow = [_header(settings, st, "Receipt", [
            ("Receipt", payment.receipt_number),
            ("Date", _fmt_date(payment.received_at.date())),
            ("Invoice", inv.number if inv else "")])]
        if inv:
            flow += _bill_to(inv, st)
        flow += [Spacer(1, 8),
                 Paragraph(f"<b>Received:</b> {_fmt_money(payment.currency, payment.amount)} "
                           f"by {_esc(payment.get_method_display())}"
                           + (f", reference {_esc(payment.reference)}" if payment.reference
                              else "")
                           + (f", received by {_esc(payment.received_by)}"
                              if payment.received_by else ""), st["p"])]
        if inv:
            flow.append(Paragraph(
                f"<b>Balance on {inv.number}:</b> "
                f"{_fmt_money(inv.currency, max(inv.balance, 0))}", st["p"]))
        flow.append(Paragraph("Thank you.", st["p"]))
        return flow
    return _doc(build)
