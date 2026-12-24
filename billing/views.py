"""A church's side of billing, on Plan and billing: its invoices, credit
notes and receipts as PDFs, and Pay now (an M-Pesa prompt to a phone).
Treasurers only, and only for the church being served."""
from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views import View

from core.permissions import TreasurerRequiredMixin


def church_invoices(church):
    from billing.models import Invoice
    return (Invoice.objects.using("control").filter(church=church)
            .exclude(status=Invoice.DRAFT).prefetch_related("credit_notes", "payments"))


def _current_church():
    from tenants import context
    church = context.current()
    if church is None:
        raise Http404
    if church.is_training and church.parent_id:
        # a training copy shows its parent's invoices, never its own
        raise Http404
    return church


def _invoice(pk):
    from billing.models import Invoice
    church = _current_church()
    inv = Invoice.objects.using("control").filter(pk=pk, church=church).exclude(
        status=Invoice.DRAFT).first()
    if inv is None:
        raise Http404
    return inv


def _pdf(content, name):
    resp = HttpResponse(content, content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{name}.pdf"'
    return resp


class InvoicePdfView(TreasurerRequiredMixin, View):
    def get(self, request, pk):
        from billing.services import pdf
        inv = _invoice(pk)
        return _pdf(pdf.invoice_pdf(inv), inv.number)


class CreditNotePdfView(TreasurerRequiredMixin, View):
    def get(self, request, pk):
        from billing.models import CreditNote
        from billing.services import pdf
        church = _current_church()
        note = CreditNote.objects.using("control").select_related("invoice").filter(
            pk=pk, invoice__church=church).first()
        if note is None:
            raise Http404
        return _pdf(pdf.credit_note_pdf(note), note.number)


class ReceiptPdfView(TreasurerRequiredMixin, View):
    def get(self, request, pk):
        from billing.models import Payment
        from billing.services import pdf
        church = _current_church()
        pay = Payment.objects.using("control").select_related("invoice").filter(
            pk=pk, church=church, receipt_number__isnull=False).first()
        if pay is None:
            raise Http404
        return _pdf(pdf.receipt_pdf(pay), pay.receipt_number)


class PayNowView(TreasurerRequiredMixin, View):
    """Send an M-Pesa payment prompt for an invoice to a phone."""

    def post(self, request, pk):
        from billing.services import mpesa
        inv = _invoice(pk)
        phone = request.POST.get("phone", "")
        try:
            mpesa.prompt(inv, phone, by=request.user.get_username())
        except mpesa.MpesaError as exc:
            messages.error(request, str(exc))
        except Exception:  # noqa: BLE001 - the network or Safaricom
            import logging
            logging.getLogger(__name__).exception("Payment prompt failed for %s", inv)
            messages.error(request, "M-Pesa could not be reached. Try again in a "
                                    "minute, or pay by Pay Bill as the invoice says.")
        else:
            messages.success(request, f"A payment prompt for {inv.currency} "
                                      f"{inv.balance:,.2f} was sent to {phone}. Enter your "
                                      f"M-Pesa PIN on the phone; the licence renews as "
                                      f"soon as the payment arrives.")
        return redirect("licence_billing")
