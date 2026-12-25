"""Raising, issuing, crediting and voiding invoices.

An invoice is a draft until it is issued; issuing gives it the next number
(INV-2027-0042, never reused) and its payment reference, and sends it. After
that it is never edited or deleted: a mistake is put right with a credit note.
"""
import datetime as dt
import logging
import re
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from billing.models import (BillingSettings, ChurchBilling, CreditNote, Invoice,
                            InvoiceLine, NumberSequence)
from billing.services import pricing
from tenants import licensing

logger = logging.getLogger(__name__)
ZERO = Decimal("0.00")


def normalise_reference(text):
    """What a payer typed as the account number, compared without spaces,
    dashes or case."""
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _bill_to(invoice, church):
    billing = ChurchBilling.for_church(church)
    invoice.bill_to_name = billing.contact_name or church.name
    if billing.contact_name and billing.contact_name != church.name:
        invoice.bill_to_name = f"{church.name} (attn. {billing.contact_name})"
    invoice.bill_to_address = billing.address
    invoice.bill_to_email = billing.email
    invoice.bill_to_phone = billing.phone
    invoice.bill_to_pin = billing.kra_pin


def _snapshot_tax(invoice, settings):
    invoice.vat_enabled = settings.vat_enabled
    invoice.vat_rate = settings.vat_rate if settings.vat_enabled else ZERO
    invoice.vat_label = settings.vat_label or "VAT"
    invoice.prices_include_vat = settings.prices_include_vat


def recalculate(invoice):
    amounts = [line.amount for line in invoice.lines.all()]
    invoice.subtotal, invoice.vat_amount, invoice.total = pricing.totals(amounts, invoice)


def create(church, lines, *, kind=Invoice.MANUAL, licence=None, term="", due_date=None,
           period=(None, None), by="", notes="", settings=None):
    """A draft invoice with these lines (pricing.Line)."""
    settings = settings or BillingSettings.get()
    with transaction.atomic(using="control"):
        inv = Invoice(church=church, licence=licence, kind=kind, term=term,
                      due_date=due_date, period_start=period[0], period_end=period[1],
                      plan_code=(licence.plan.code if licence and licence.plan_id else ""),
                      currency=(licence.currency if licence else None) or settings_currency(),
                      created_by=by, notes=notes)
        _bill_to(inv, church)
        _snapshot_tax(inv, settings)
        inv.save(using="control")
        for i, line in enumerate(lines):
            InvoiceLine.objects.using("control").create(
                invoice=inv, position=i, kind=line.kind, module_key=line.module_key,
                description=line.description[:300], period_start=line.period_start,
                period_end=line.period_end, quantity=line.quantity,
                unit_price=line.unit_price, amount=line.amount)
        recalculate(inv)
        inv.save(using="control")
    return inv


def settings_currency():
    from tenants.models import LicenceSettings
    try:
        return LicenceSettings.get().currency
    except Exception:  # noqa: BLE001
        return "KES"


def issue(invoice, by="", send=True, today=None):
    """Number a draft, date it and send it. Returns the invoice."""
    today = today or timezone.localdate()
    with transaction.atomic(using="control"):
        inv = Invoice.objects.using("control").select_for_update().get(pk=invoice.pk)
        # Check the locked row, not the caller's possibly stale draft. A
        # second issue request must never replace an issued invoice's number
        # or the payment reference already sent to the church.
        if inv.status != Invoice.DRAFT:
            raise ValueError(f"{inv} has already been issued.")
        if inv.total <= 0:
            raise ValueError("An invoice for nothing is not issued.")
        settings = BillingSettings.get()
        inv.number = NumberSequence.next("invoice", settings.invoice_prefix, today.year)
        inv.payment_reference = normalise_reference(inv.number)
        inv.issue_date = today
        inv.due_date = inv.due_date or today + dt.timedelta(days=14)
        inv.status = Invoice.SENT
        inv.save(using="control")
    invoice.refresh_from_db(using="control")
    if send:
        email_issued(invoice)
    logger.info("Issued %s to %s for %s %s", invoice.number, invoice.church.code,
                invoice.currency, invoice.total)
    return invoice


def open_renewal(lic):
    """The renewal invoice already raised for the licence's next term."""
    if lic.ends_on is None:
        return None
    start = lic.ends_on + dt.timedelta(days=1)
    return (Invoice.objects.using("control")
            .filter(licence=lic, kind=Invoice.RENEWAL, period_start=start)
            .exclude(status=Invoice.VOID).first())


def renewal_lines(lic, today=None, settings=None):
    """(term, start, end, lines) of the renewal invoice for the licence's
    next term, without saving anything."""
    settings = settings or BillingSettings.get()
    term = pricing.renewal_term(lic, settings)
    start, end = pricing.renewal_period(lic, term, today)
    return term, start, end, pricing.term_lines(lic, term, start, end, settings)


def raise_renewal(lic, by="billing", today=None, send=True):
    """Raise and send the renewal invoice for a licence's next term, once.
    Nothing is raised for a licence with no end date, or while its prices
    are not set (a total of nothing).

    The check and the creation happen under a lock on the licence row, and
    the invoice's ``renewal_key`` is unique, so the daily run and staff
    raising one at the same moment still make only one."""
    from tenants.models import Licence
    if lic.ends_on is None or lic.term == "open":
        return None
    existing = open_renewal(lic)
    if existing is not None:
        return existing
    settings = BillingSettings.get()
    try:
        with transaction.atomic(using="control"):
            Licence.objects.using("control").select_for_update().filter(pk=lic.pk).first()
            existing = open_renewal(lic)
            if existing is not None:
                return existing
            term, start, end, lines = renewal_lines(lic, today, settings)
            if sum((line.amount for line in lines), ZERO) <= 0:
                logger.info("No renewal invoice for %s: its prices are not set",
                            lic.church.code)
                return None
            info = licensing.info_from_licence(lic)
            inv = create(lic.church, lines, kind=Invoice.RENEWAL, licence=lic, term=term,
                         due_date=info.end, period=(start, end), by=by, settings=settings)
            inv.renewal_key = renewal_key(lic, start)
            inv.save(using="control", update_fields=["renewal_key"])
            inv = issue(inv, by=by, send=False, today=today)
    except IntegrityError:
        # raised at the same moment elsewhere: that one stands
        existing = open_renewal(lic)
        if existing is None:
            raise
        return existing
    if send:
        send_issued(inv)
    return inv


def renewal_key(lic, start):
    return f"{lic.pk}:{start.isoformat()}"


def email_issued(invoice):
    """Keep the last successful handoff, including after a failed retry."""
    from billing.services import notify
    if not notify.send_invoice(invoice):
        return False
    Invoice.objects.using("control").filter(pk=invoice.pk).update(sent_at=timezone.now())
    invoice.refresh_from_db(using="control")
    return True


def send_issued(invoice):
    email_issued(invoice)
    return invoice


def raise_change(lic, *, modules=(), staff=0, training=False, by="", reason="",
                 today=None, send=True):
    """A separate invoice for what was added mid-term, for the days left in
    the current term, worked out to the day."""
    today = today or timezone.localdate()
    if lic.ends_on is None or lic.starts_on is None or today > lic.ends_on:
        return None
    settings = BillingSettings.get()
    term = lic.term if lic.term in ("monthly", "annual") else settings.default_term
    factor, left, days = pricing.proration(lic.starts_on, lic.ends_on, today)
    start = max(today, lic.starts_on)
    only = {"modules": list(modules), "staff": staff, "training": training}
    lines = pricing.term_lines(lic, term, start, lic.ends_on, settings,
                               factor=factor, only=only)
    for line in lines:
        line.description += f" ({left} of {days} days)"
    if sum((line.amount for line in lines), ZERO) <= 0:
        return None
    inv = create(lic.church, lines, kind=Invoice.CHANGE, licence=lic, term=term,
                 due_date=today + dt.timedelta(days=14), period=(start, lic.ends_on),
                 by=by, notes=reason, settings=settings)
    return issue(inv, by=by, send=send, today=today)


def credit(invoice, amount, reason, by="", today=None):
    """A credit note against an issued invoice."""
    amount = pricing.money(amount)
    if amount <= 0:
        raise ValueError("A credit note needs an amount.")
    if not (reason or "").strip():
        raise ValueError("Give a reason for the credit note.")
    today = today or timezone.localdate()
    with transaction.atomic(using="control"):
        inv = Invoice.objects.using("control").select_for_update().get(pk=invoice.pk)
        if inv.status == Invoice.DRAFT:
            raise ValueError("A draft is changed, not credited.")
        if inv.status == Invoice.VOID:
            raise ValueError(f"{inv} is void.")
        if amount > inv.total - inv.amount_credited:
            raise ValueError("A credit note cannot be more than the invoice.")
        settings = BillingSettings.get()
        vat = ZERO
        if inv.vat_enabled and inv.vat_rate:
            rate = Decimal(inv.vat_rate)
            vat = pricing.money(amount * rate / (Decimal("100") + rate))
        note = CreditNote.objects.using("control").create(
            number=NumberSequence.next("credit", settings.credit_note_prefix, today.year),
            invoice=inv, issue_date=today, amount=amount, vat_amount=vat,
            reason=reason.strip(), created_by=by)
        inv.amount_credited += amount
        _settle_status(inv)
        inv.save(using="control")
    invoice.refresh_from_db(using="control")
    from billing.services import payments
    payments.apply_if_paid(invoice)
    return note


def void(invoice, reason, by=""):
    """Cancel an invoice nobody has paid. A draft is simply marked void; an
    issued one gets a credit note for its full amount, so the books show why."""
    if not (reason or "").strip():
        raise ValueError("Give a reason for voiding the invoice.")
    with transaction.atomic(using="control"):
        # Serialise with payment allocation and crediting. A payment that
        # arrives during a void cannot be lost to a stale invoice.save().
        inv = Invoice.objects.using("control").select_for_update().get(pk=invoice.pk)
        if inv.status != Invoice.VOID:
            if inv.amount_paid > 0:
                raise ValueError(f"{inv} has payments: credit what is wrong instead.")
            if inv.status != Invoice.DRAFT and inv.total - inv.amount_credited > 0:
                credit(inv, inv.total - inv.amount_credited, f"Void: {reason}", by=by)
                inv.refresh_from_db(using="control")
            inv.status = Invoice.VOID       # clears renewal_key (Invoice.save)
            inv.voided_at = timezone.now()
            inv.void_reason = reason.strip()[:200]
            inv.save(using="control", update_fields=["status", "voided_at", "void_reason"])
    invoice.refresh_from_db(using="control")
    return invoice


def _settle_status(inv):
    """Draft and void stay; otherwise the status follows the money."""
    if inv.status in (Invoice.DRAFT, Invoice.VOID):
        return
    if inv.balance <= 0:
        if inv.amount_paid > 0:
            inv.status = Invoice.PAID
            inv.paid_at = inv.paid_at or timezone.now()
        else:
            inv.status = Invoice.VOID          # credited in full, nothing paid
            inv.voided_at = inv.voided_at or timezone.now()
    elif inv.amount_paid > 0:
        inv.status = Invoice.PART_PAID
    else:
        inv.status = Invoice.SENT
