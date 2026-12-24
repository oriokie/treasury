"""M-Pesa through Safaricom's Daraja API: paybill payments (C2B) confirmed to
the platform, and payment prompts (STK push) sent to a treasurer's phone.

Callback addresses carry the platform's secret callback token, given to
Safaricom when the addresses are registered, so nobody else can post a
payment. Safaricom rejects callback addresses that contain words such as
"mpesa" or "safaricom", so the paths here avoid them.
"""
import base64
import datetime as dt
import json
import logging
import urllib.request
from decimal import Decimal

from django.utils import timezone

from billing.models import BillingSettings, Payment, PaymentPrompt
from billing.services import payments, pricing

logger = logging.getLogger(__name__)

HOSTS = {"sandbox": "https://sandbox.safaricom.co.ke",
         "production": "https://api.safaricom.co.ke"}


class MpesaError(Exception):
    pass


def _base(settings):
    return HOSTS.get(settings.mpesa_environment, HOSTS["sandbox"])


def callback_url(settings, kind):
    """The platform's address for one kind of callback (confirm, validate,
    prompt)."""
    base = (settings.public_base_url or "").rstrip("/")
    if not base or not settings.callback_token:
        raise MpesaError("Set the platform's public address and callback token first.")
    return f"{base}/platform/pay/{settings.callback_token}/{kind}/"


def _get(url, headers, timeout=20):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def access_token(settings):
    if not (settings.mpesa_consumer_key and settings.mpesa_consumer_secret):
        raise MpesaError("M-Pesa consumer key and secret are not set.")
    raw = f"{settings.mpesa_consumer_key}:{settings.mpesa_consumer_secret}".encode()
    status, body = _get(f"{_base(settings)}/oauth/v1/generate?grant_type=client_credentials",
                        {"Authorization": "Basic " + base64.b64encode(raw).decode()})
    try:
        token = json.loads(body).get("access_token")
    except ValueError:
        token = None
    if status != 200 or not token:
        raise MpesaError(f"M-Pesa sign-in failed ({status}): {body[:200]}")
    return token


def _post(settings, path, payload):
    from core.services.net import post_json
    token = access_token(settings)
    status, body = post_json(f"{_base(settings)}{path}", payload,
                             headers={"Authorization": f"Bearer {token}"}, timeout=30)
    try:
        data = json.loads(body)
    except ValueError:
        data = {"raw": body[:500]}
    return status, data


def register_urls(settings=None):
    """Tell Safaricom where to confirm paybill payments (done once, and again
    whenever the address or token changes)."""
    settings = settings or BillingSettings.get()
    payload = {"ShortCode": settings.mpesa_shortcode, "ResponseType": "Completed",
               "ConfirmationURL": callback_url(settings, "confirm"),
               "ValidationURL": callback_url(settings, "validate")}
    status, data = _post(settings, "/mpesa/c2b/v1/registerurl", payload)
    if status != 200:
        raise MpesaError(f"Registering the addresses failed ({status}): {data}")
    return data


def normalise_phone(phone):
    from members.models import normalize_phone
    return normalize_phone(phone) or ""


def account_reference(invoice):
    """The account number a prompt carries: the invoice's reference, or its
    last 12 characters when it is longer (Safaricom's limit). The year and
    number are at the end, so the tail stays unique, and
    payments.find_invoice matches it."""
    from billing.services.payments import PROMPT_REFERENCE_LENGTH
    ref = invoice.payment_reference or ""
    return ref[-PROMPT_REFERENCE_LENGTH:]


def prompt(invoice, phone, by="", settings=None):
    """Send a payment prompt for an invoice's balance to a phone."""
    settings = settings or BillingSettings.get()
    if not settings.mpesa_enabled:
        raise MpesaError("M-Pesa payments are not switched on.")
    phone = normalise_phone(phone)
    if not phone:
        raise MpesaError("Give a Safaricom number, e.g. 0712 345 678.")
    amount = invoice.balance
    if amount <= 0:
        raise MpesaError(f"{invoice} has nothing left to pay.")
    whole = int(amount.to_integral_value(rounding="ROUND_CEILING"))
    stamp = timezone.localtime().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{settings.mpesa_shortcode}{settings.mpesa_passkey}{stamp}".encode()).decode()
    payload = {
        "BusinessShortCode": settings.mpesa_shortcode,
        "Password": password, "Timestamp": stamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": whole, "PartyA": phone, "PartyB": settings.mpesa_shortcode,
        "PhoneNumber": phone, "CallBackURL": callback_url(settings, "prompt"),
        "AccountReference": account_reference(invoice),
        "TransactionDesc": "Treasury"[:13],
    }
    status, data = _post(settings, "/mpesa/stkpush/v1/processrequest", payload)
    record = PaymentPrompt(invoice=invoice, phone=phone, amount=Decimal(whole),
                           requested_by=by, raw={"request": {k: v for k, v in payload.items()
                                                             if k != "Password"},
                                                 "response": data})
    if status != 200 or str(data.get("ResponseCode", "")) != "0":
        record.status = PaymentPrompt.FAILED
        record.result_desc = str(data.get("errorMessage") or data.get("ResponseDescription")
                                 or data)[:300]
        record.save(using="control")
        raise MpesaError(f"M-Pesa did not send the prompt: {record.result_desc}")
    record.merchant_request_id = data.get("MerchantRequestID", "")
    record.checkout_request_id = data.get("CheckoutRequestID")
    record.save(using="control")
    return record


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------

def _trans_time(value):
    try:
        naive = dt.datetime.strptime(str(value), "%Y%m%d%H%M%S")
        return timezone.make_aware(naive)
    except (TypeError, ValueError):
        return timezone.now()


def validate(payload):
    """Safaricom asks before accepting a paybill payment (when validation is
    switched on for the paybill). Accept a known invoice number; reject a
    wrong one so the payer can correct it at once."""
    account = payload.get("BillRefNumber", "")
    if payments.find_invoice(account) is None:
        return {"ResultCode": "C2B00012", "ResultDesc": "Rejected: unknown invoice number"}
    return {"ResultCode": 0, "ResultDesc": "Accepted"}


def confirm(payload):
    """A paybill payment that went through. Recorded once, matched to the
    invoice whose number was typed as the account number."""
    name = " ".join(p for p in (payload.get("FirstName"), payload.get("MiddleName"),
                                payload.get("LastName")) if p)
    payments.record(
        method=Payment.MPESA_PAYBILL, amount=payload.get("TransAmount") or 0,
        reference=str(payload.get("TransID") or ""),
        account_text=str(payload.get("BillRefNumber") or ""),
        payer_name=name, payer_phone=str(payload.get("MSISDN") or ""),
        received_at=_trans_time(payload.get("TransTime")), raw=payload, by="M-Pesa")
    return {"ResultCode": 0, "ResultDesc": "Confirmation received successfully"}


def prompt_result(payload):
    """The outcome of a payment prompt."""
    cb = (payload.get("Body") or {}).get("stkCallback") or {}
    checkout = cb.get("CheckoutRequestID")
    rec = PaymentPrompt.objects.using("control").select_related("invoice").filter(
        checkout_request_id=checkout).first()
    if rec is None:
        logger.warning("Payment prompt result for unknown request %s", checkout)
        return {"ResultCode": 0, "ResultDesc": "Accepted"}
    rec.result_code = str(cb.get("ResultCode", ""))
    rec.result_desc = str(cb.get("ResultDesc", ""))[:300]
    rec.raw = dict(rec.raw or {}, callback=payload)
    rec.completed_at = timezone.now()
    if rec.result_code == "0":
        items = {i.get("Name"): i.get("Value")
                 for i in (cb.get("CallbackMetadata") or {}).get("Item", [])}
        rec.status = PaymentPrompt.PAID
        rec.save(using="control")
        payments.record(
            method=Payment.MPESA_PROMPT, amount=items.get("Amount") or rec.amount,
            reference=str(items.get("MpesaReceiptNumber") or checkout),
            invoice=rec.invoice, payer_phone=str(items.get("PhoneNumber") or rec.phone),
            received_at=_trans_time(items.get("TransactionDate")), raw=payload,
            by=rec.requested_by or "M-Pesa")
    else:
        rec.status = PaymentPrompt.FAILED
        rec.save(using="control")
    return {"ResultCode": 0, "ResultDesc": "Accepted"}


def money(value):
    return pricing.money(value)
