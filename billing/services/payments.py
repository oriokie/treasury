"""Recording payments, matching them to invoices and extending the licence
once an invoice is paid in full."""
import logging
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from billing.models import BillingSettings, Invoice, NumberSequence, Payment
from billing.services import invoices as inv_service
from billing.services import pricing
from tenants import licensing

logger = logging.getLogger(__name__)


def find_invoice(account_text):
    """The invoice a payer meant by what they typed as the account number.
    A payment prompt can carry only 12 characters, so a longer reference is
    sent as its last 12 (see mpesa.account_reference); that matches when it
    names exactly one invoice."""
    ref = inv_service.normalise_reference(account_text)
    if not ref:
        return None
    live = (Invoice.objects.using("control").select_related("church", "licence")
            .exclude(status=Invoice.VOID))
    found = live.filter(payment_reference=ref).first()
    if found is None and len(ref) == PROMPT_REFERENCE_LENGTH:
        tails = list(live.filter(payment_reference__endswith=ref)[:2])
        if len(tails) == 1:
            found = tails[0]
    return found


#: the longest account reference Safaricom accepts on a payment prompt
PROMPT_REFERENCE_LENGTH = 12


def record(*, method, amount, reference="", account_text="", invoice=None, church=None,
           payer_name="", payer_phone="", received_at=None, raw=None, by="", note="",
           received_by="", banked_on=None, by_hand=False):
    """Record one payment and allocate it. A payment whose reference was seen
    before (Safaricom retries a callback) is not recorded again, but whatever
    its first arrival left unfinished (the licence renewal, the receipt) is
    finished now. A payment that matches no invoice is kept, unmatched, for
    platform staff.

    ``by_hand``: staff are recording money they took (cash) or saw arrive
    (bank). It is refused for an invoice with nothing left to pay, so the same
    money can't be recorded twice, and cash above the balance is refused."""
    amount = pricing.money(amount)
    if amount <= 0:
        raise ValueError("A payment needs an amount.")
    # a paybill payment made from a prompt is confirmed twice, once by each
    # callback, under the same M-Pesa code: the database keeps it once
    key = Payment.key_for(method, reference)
    if key:
        seen = Payment.objects.using("control").filter(dedupe_key=key).first()
        if seen is not None:
            return _seen_again(seen, invoice, account_text, by_hand=by_hand)
    if invoice is None and account_text:
        invoice = find_invoice(account_text)
    if invoice is not None and invoice.status in (Invoice.DRAFT, Invoice.VOID):
        if by_hand:
            raise ValueError("This invoice cannot take a payment. Check its current status.")
        # money for an invoice that cannot take it is kept for staff to sort out
        note = (note + f" For {invoice}, which is {invoice.get_status_display().lower()}.").strip()
        church = church or invoice.church
        invoice = None
    if invoice is not None and church is None:
        church = invoice.church
    pay = Payment(method=method, amount=amount, reference=reference or "",
                  account_text=(account_text or "")[:60], invoice=invoice, church=church,
                  payer_name=payer_name[:200], payer_phone=payer_phone[:30],
                  received_at=received_at or timezone.now(), raw=raw or {},
                  recorded_by=by, note=note[:300], received_by=(received_by or "")[:150],
                  banked_on=banked_on,
                  currency=invoice.currency if invoice else "KES")
    try:
        with transaction.atomic(using="control"):
            pay.save(using="control")
            if invoice is not None:
                _allocate(pay, invoice, by_hand=by_hand)
    except IntegrityError:
        # the same transaction arrived twice at once: keep the first
        seen = Payment.objects.using("control").filter(dedupe_key=key).first() if key else None
        if seen is None:
            raise
        return _seen_again(seen, invoice, account_text, by_hand=by_hand)
    if invoice is None:
        logger.warning("Unmatched %s payment %s of %s (account '%s')",
                       method, reference, amount, account_text)
    else:
        invoice.refresh_from_db(using="control")      # the caller sees what was paid
    return finish(pay)


def _seen_again(seen, invoice, account_text, *, by_hand=False):
    """A payment arriving a second time (the other M-Pesa callback, or a
    retry). If the first arrival could not be matched but this one names
    the invoice (a prompt result after the paybill confirmation), it is
    matched now. A staff entry is never a callback or a matching request."""
    if by_hand:
        if seen.invoice_id is None:
            raise ValueError("That payment is already recorded. Match it from Payments.")
        raise ValueError("That payment is already recorded. Check its reference in Payments.")
    if seen.invoice_id is None:
        if invoice is None and account_text:
            invoice = find_invoice(account_text)
        if invoice is not None and invoice.status not in (Invoice.DRAFT, Invoice.VOID):
            try:
                return allocate(seen, invoice, by="callback")
            except ValueError:
                pass                     # matched meanwhile by someone else
    return finish(seen)


def finish(payment):
    """What follows a matched payment, each step done once however often this
    runs: the paid invoice's renewal, then the receipt. A step that failed
    (a database error mid-renewal) is picked up by the next callback retry or
    the daily billing run."""
    if payment.invoice_id is None:
        return payment
    invoice = Invoice.objects.using("control").select_related("church", "licence").get(
        pk=payment.invoice_id)
    apply_if_paid(invoice)
    _receipt(payment)
    return payment


def finish_unapplied():
    """Paid invoices whose renewal was never applied: apply them now. Run by
    the daily billing run."""
    done = 0
    for inv in (Invoice.objects.using("control").select_related("church", "licence")
                .filter(status=Invoice.PAID, applied_at__isnull=True)):
        try:
            if apply_if_paid(inv):
                done += 1
        except Exception:  # noqa: BLE001 - one invoice must not stop the rest
            logger.exception("Could not apply paid invoice %s", inv.number)
    for pay in Payment.objects.using("control").filter(invoice__isnull=False,
                                                       receipt_number__isnull=True):
        try:
            _receipt(pay)
        except Exception:  # noqa: BLE001
            logger.exception("Receipt for payment %s not made", pay.pk)
    return done


def allocate(payment, invoice, by=""):
    """Match an unmatched payment to an invoice (platform staff)."""
    with transaction.atomic(using="control"):
        # read again under a lock: two people matching the same payment at
        # once must not both count it
        pay = Payment.objects.using("control").select_for_update().get(pk=payment.pk)
        if pay.invoice_id:
            raise ValueError("This payment is already matched.")
        pay.invoice = invoice
        pay.church = invoice.church
        pay.currency = invoice.currency
        pay.note = (pay.note + f" Matched by {by}.").strip()[:300]
        pay.save(using="control")
        _allocate(pay, invoice)
    payment.refresh_from_db(using="control")
    return finish(payment)


def _allocate(payment, invoice, by_hand=False):
    inv = Invoice.objects.using("control").select_for_update().get(pk=invoice.pk)
    if inv.status in (Invoice.DRAFT, Invoice.VOID):
        raise ValueError(f"{inv} cannot take payments ({inv.get_status_display()}).")
    if by_hand:
        # checked under the invoice's lock, so two clicks can't both get in
        if inv.balance <= 0:
            raise ValueError(f"{inv} is already paid in full: nothing was recorded.")
        if payment.method == Payment.CASH and payment.amount > inv.balance:
            raise ValueError(f"That is more than the {inv.currency} {inv.balance} left on "
                             f"{inv}: record the balance and give the rest back.")
    inv.amount_paid += payment.amount
    inv_service._settle_status(inv)
    inv.save(using="control")


def apply_if_paid(invoice):
    """Once an invoice is fully paid, do what it was for, once: a renewal
    extends the licence by its term from the old end date."""
    if invoice.status != Invoice.PAID or invoice.applied_at is not None:
        return False
    with transaction.atomic(using="control"):
        inv = Invoice.objects.using("control").select_for_update().get(pk=invoice.pk)
        if inv.status != Invoice.PAID or inv.applied_at is not None:
            return False
        if inv.kind == Invoice.RENEWAL and inv.licence_id:
            lic = inv.licence
            licensing.renew(lic, by="billing", reason=f"Paid {inv.number}",
                            term=inv.term or None)
        inv.applied_at = timezone.now()
        inv.save(using="control", update_fields=["applied_at"])
    invoice.refresh_from_db(using="control")
    licensing.clear()
    logger.info("%s paid: licence of %s updated", invoice.number, invoice.church.code)
    return True


def _receipt(payment):
    """Number the payment's receipt and email it."""
    # A callback retry can have loaded the payment before the first
    # callback numbered its receipt. Check again while holding its row lock.
    with transaction.atomic(using="control"):
        pay = Payment.objects.using("control").select_for_update().get(pk=payment.pk)
        if pay.receipt_number:
            payment.refresh_from_db(using="control")
            return
        settings = BillingSettings.get()
        pay.receipt_number = NumberSequence.next(
            "receipt", settings.receipt_prefix, timezone.localdate().year)
        pay.save(using="control", update_fields=["receipt_number"])
    payment.refresh_from_db(using="control")
    try:
        from billing.services import notify
        notify.send_receipt(payment)
    except Exception:  # noqa: BLE001 - a receipt email must not undo a payment
        logger.exception("Receipt %s not sent", payment.receipt_number)


def unmatched():
    return Payment.objects.using("control").filter(invoice__isnull=True)


def outstanding_total(church):
    total = Decimal("0")
    for inv in Invoice.objects.using("control").filter(
            church=church, status__in=(Invoice.SENT, Invoice.PART_PAID)):
        total += inv.balance
    return total
