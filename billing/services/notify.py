"""Sending invoices, receipts and reminders to a church: its billing contact
and every active treasurer, by email and (when switched on) SMS. Nothing ever
goes to a training copy."""
import logging

from django.conf import settings as dj_settings
from django.core.mail import EmailMessage

from billing.models import BillingSettings, ChurchBilling

logger = logging.getLogger(__name__)


def _split(text):
    return [p.strip() for p in (text or "").replace(";", ",").split(",") if p.strip()]


def recipients(church, office=False):
    """(emails, phones): the billing contact, then the church's treasurers, or
    every office user when ``office``. Read from the church's own database."""
    emails, phones = [], []
    billing = ChurchBilling.for_church(church)
    emails += _split(billing.email)
    phones += _split(billing.phone)
    try:
        from django.contrib.auth.models import User
        from core.roles import OFFICE_ROLES, TREASURER
        from tenants import context
        with context.use(church):
            roles = list(OFFICE_ROLES) if office else [TREASURER]
            users = list(User.objects.filter(is_active=True, groups__name__in=roles)
                         .distinct().select_related("profile"))
            for u in users:
                if u.email:
                    emails.append(u.email)
                phone = getattr(getattr(u, "profile", None), "phone", "")
                if phone:
                    phones.append(phone)
    except Exception:  # noqa: BLE001 - a church database that cannot be read
        logger.exception("Could not read the users of %s for billing", church.code)
    seen = set()
    emails = [e for e in emails if not (e.lower() in seen or seen.add(e.lower()))]
    seen = set()
    phones = [p for p in phones if not (p in seen or seen.add(p))]
    return emails, phones


def _from():
    s = BillingSettings.get()
    if s.business_email and s.business_name:
        return f"{s.business_name} <{dj_settings.DEFAULT_FROM_EMAIL}>"
    return dj_settings.DEFAULT_FROM_EMAIL


def _reply_to():
    s = BillingSettings.get()
    return [s.business_email] if s.business_email else None


def email(to, subject, body, attachments=()):
    if not to:
        return 0
    msg = EmailMessage(subject, body, _from(), to, reply_to=_reply_to())
    for name, content, mime in attachments:
        msg.attach(name, content, mime)
    return msg.send(fail_silently=False)


def sms(to, message):
    """One text through the platform's own SMS account. Returns the
    provider's reply; raises on failure."""
    s = BillingSettings.get()
    from members.models import normalize_phone
    phone = normalize_phone(to)
    if not (s.sms_api_key and s.sms_partner_id and s.sms_shortcode and phone):
        raise RuntimeError("The platform's SMS account is not set up.")
    from core.services.net import post_json
    status, body = post_json(s.sms_api_url.rstrip("/") + "/api/services/sendsms/",
                             {"apikey": s.sms_api_key, "partnerID": s.sms_partner_id,
                              "message": message, "shortcode": s.sms_shortcode,
                              "mobile": phone}, timeout=15)
    if status >= 400:
        raise RuntimeError(f"SMS refused ({status}): {body[:200]}")
    return body


def _is_training(church):
    return bool(church.is_training)


def send_invoice(invoice):
    church = invoice.church
    if _is_training(church):
        return 0
    from billing.services import pdf
    s = BillingSettings.get()
    emails, _ = recipients(church)
    body = (f"Dear {church.name},\n\n"
            f"Invoice {invoice.number} for {invoice.currency} {invoice.total:,.2f} is attached"
            + (f", for {invoice.period_start:%-d %b %Y} to {invoice.period_end:%-d %b %Y}"
               if invoice.period_start and invoice.period_end else "")
            + f". It is due on {invoice.due_date:%-d %b %Y}.\n\n")
    if s.mpesa_shortcode:
        body += (f"Pay by M-Pesa: Pay Bill {s.mpesa_shortcode}, account number "
                 f"{invoice.payment_reference}. It is matched at once.\n")
    if s.bank_account_number:
        body += (f"Or by bank: {s.bank_name}, account {s.bank_account_number}, "
                 f"reference {invoice.payment_reference}.\n")
    body += "\nYou can also see and pay it under Administration, Plan and billing.\n"
    if s.business_name:
        body += f"\n{s.business_name}\n"
    try:
        return email(emails, f"Invoice {invoice.number}", body,
                     [(f"{invoice.number}.pdf", pdf.invoice_pdf(invoice), "application/pdf")])
    except Exception:  # noqa: BLE001
        logger.exception("Invoice %s not emailed", invoice.number)
        return 0


def send_receipt(payment):
    inv = payment.invoice
    if inv is None or _is_training(inv.church):
        return 0
    from django.utils import timezone
    from billing.services import pdf
    emails, _ = recipients(inv.church)
    body = (f"Dear {inv.church.name},\n\nThank you: {payment.currency} {payment.amount:,.2f} "
            f"was received for invoice {inv.number}. Receipt {payment.receipt_number} is "
            f"attached.\n")
    if inv.status == inv.PAID and inv.kind == inv.RENEWAL:
        body += "\nThe invoice is paid in full and the licence has been renewed.\n"
    elif inv.balance > 0:
        body += f"\n{inv.currency} {inv.balance:,.2f} is still due on it.\n"
    sent = email(emails, f"Receipt {payment.receipt_number}", body,
                 [(f"{payment.receipt_number}.pdf", pdf.receipt_pdf(payment),
                   "application/pdf")])
    payment.receipt_sent_at = timezone.now()
    payment.save(using="control", update_fields=["receipt_sent_at"])
    return sent
