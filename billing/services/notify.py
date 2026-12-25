"""Sending invoices, receipts and reminders to a church: its billing contact
and every active treasurer, by email and (when switched on) SMS. Nothing ever
goes to a training copy."""
import logging

from django.conf import settings as dj_settings

from billing.models import BillingSettings, ChurchBilling
from tenants.letter import Button, Facts, Letter, church_url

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
        if context.database_missing(church):
            raise FileNotFoundError("Church database file missing.")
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


def _footer(church):
    """Who to ask, at the end of every letter about money."""
    from tenants.models import LicenceSettings
    ask = LicenceSettings.get().support_contact
    if BillingSettings.get().business_email:
        return "Questions? Reply to this email" + (f", or contact {ask}." if ask else ".")
    return f"Questions? {ask}" if ask else ""


def letter(church, headline, blocks):
    return Letter(headline, f"Dear {church.name}", blocks,
                  sender=BillingSettings.get().business_name or "Treasury",
                  footer=_footer(church))


def email(to, subject, message, attachments=()):
    return message.send(subject, to, attachments=attachments, from_email=_from(),
                        reply_to=_reply_to())


def plan_button(church, label):
    """A button to the church's Plan and billing page."""
    url = church_url(church, "/settings/plan/")
    return Button(label, url) if url else \
        "You can see and pay it under Administration, Plan and billing."


def pay_facts(invoice, settings):
    """How to pay, as the invoice says it, one line for each way."""
    from billing.services.pdf import ways_to_pay
    rows = []
    for name, pairs, note in ways_to_pay(invoice, settings):
        words = ", ".join(f"{k.lower()} {v}" for k, v in pairs if v and k != "Bank")
        bank = next((v for k, v in pairs if k == "Bank"), "")
        rows.append((name, ". ".join(x.rstrip(".") for x in (bank, words[:1].upper() + words[1:],
                                                             note) if x) + "."))
    return rows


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
    due = f"{invoice.due_date:%-d %b %Y}"
    amount = f"{invoice.currency} {invoice.total:,.2f}"
    message = letter(church, f"{amount}, due on {due}", [
        f"Invoice {invoice.number} for {amount} is attached"
        + (f", for {invoice.period_start:%-d %b %Y} to {invoice.period_end:%-d %b %Y}"
           if invoice.period_start and invoice.period_end else "")
        + f". It is due on {due}.",
        Facts(pay_facts(invoice, s)),
        plan_button(church, "See and pay it" if s.mpesa_enabled else "See the invoice")])
    try:
        return email(emails, f"Invoice {invoice.number}", message,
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
    amount = f"{payment.currency} {payment.amount:,.2f}"
    blocks = [f"Thank you: {amount} was received for invoice {inv.number}. Receipt "
              f"{payment.receipt_number} is attached."]
    if inv.status == inv.PAID and inv.kind == inv.RENEWAL:
        blocks.append("The invoice is paid in full and the licence has been renewed.")
    elif inv.balance > 0:
        blocks += [f"{inv.currency} {inv.balance:,.2f} is still due on it.",
                   plan_button(inv.church, "See what is left to pay")]
    sent = email(emails, f"Receipt {payment.receipt_number}",
                 letter(inv.church, f"We received {amount}", blocks),
                 [(f"{payment.receipt_number}.pdf", pdf.receipt_pdf(payment),
                   "application/pdf")])
    if sent:
        payment.receipt_sent_at = timezone.now()
        payment.save(using="control", update_fields=["receipt_sent_at"])
    return sent
