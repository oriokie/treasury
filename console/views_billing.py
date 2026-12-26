"""Console billing pages: invoices, payments, unmatched payments, reminder
log, billing settings, plans and the reports (on screen and in Excel)."""
import datetime as dt
import secrets

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import URLValidator, validate_email
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone

from console import inputs
from console.auth import audit, staff_required
from console.views import done, page, post_only


def _rows(request, qs, key="page"):
    return Paginator(qs, 50).get_page(request.GET.get(key))


def _money(text):
    try:
        value = inputs.amount(text)
    except ValueError:
        return None
    return value if value > 0 else None


@staff_required
def invoices(request):
    from billing.models import Invoice
    status = request.GET.get("status", "open")
    qs = Invoice.objects.using("control").select_related("church")
    if status == "open":
        qs = qs.filter(status__in=(Invoice.SENT, Invoice.PART_PAID))
    elif status == "overdue":
        qs = qs.filter(status__in=(Invoice.SENT, Invoice.PART_PAID),
                       due_date__lt=timezone.localdate())
    elif status in dict(Invoice.STATUS_CHOICES):
        qs = qs.filter(status=status)
    q = (request.GET.get("q") or "").strip()
    if q:
        from django.db.models import Q
        qs = qs.filter(Q(number__icontains=q) | Q(church__name__icontains=q)
                       | Q(church__code__icontains=q))
    from billing.services import payments
    return page(request, "console/billing_invoices.html", {
        "query": request.GET,
        "rows": _rows(request, qs), "status": status, "q": q,
        "statuses": [("open", "Open"), ("overdue", "Overdue"), ("draft", "Draft"),
                     ("paid", "Paid"), ("void", "Void"), ("all", "All")],
        "unmatched": payments.unmatched().count()}, "billing")


@staff_required
def invoice_detail(request, pk):
    from billing.models import Invoice
    inv = get_object_or_404(Invoice.objects.using("control").select_related("church"), pk=pk)
    return page(request, "console/billing_invoice.html", {
        "inv": inv, "lines": inv.lines.all(), "notes": inv.credit_notes.all(),
        "payments": inv.payments.all(),
        # one per page view: a cash payment sent twice (a retry, a double
        # click) is recorded once
        "pay_token": secrets.token_hex(8),
        "today": timezone.localdate()}, "billing")


@staff_required
def invoice_action(request, pk, action):
    bad = post_only(request)
    if bad:
        return bad
    from billing.models import Invoice, Payment
    from billing.services import invoices as inv_service, payments
    inv = get_object_or_404(Invoice.objects.using("control").select_related("church"), pk=pk)
    back = f"/console/billing/invoices/{inv.pk}/"
    by = request.staff.username
    reason = (request.POST.get("reason") or "").strip()
    try:
        if action == "issue":
            send = request.POST.get("send") == "1"
            inv_service.issue(inv, by=by, send=send)
            msg = f"Issued {inv.number}."
            if send and not inv.sent_at:
                msg += " Email was not sent. Check the contact and mail settings, then retry."
                audit(request, "billing.invoice_issue", inv.church, msg)
                return done(back, msg, "error")
        elif action == "send":
            if inv.status in (Invoice.DRAFT, Invoice.VOID):
                raise ValueError("Issue the invoice first.")
            if not inv_service.email_issued(inv):
                audit(request, "billing.invoice_send_failed", inv.church, inv.number)
                return done(back, "Email was not sent. Check the billing contact and mail settings.",
                            "error")
            msg = "Invoice emailed."
        elif action == "pay":
            amount = _money(request.POST.get("amount"))
            if amount is None:
                raise ValueError("Give a positive amount with up to two decimal places.")
            reference = (request.POST.get("reference") or "").strip()
            method = request.POST.get("method") or Payment.BANK
            if method not in dict(Payment.METHOD_CHOICES):
                raise ValueError("Choose how it was paid.")
            received_by = (request.POST.get("received_by") or "").strip()
            if method == Payment.CASH:
                if not received_by:
                    raise ValueError("Give the name of whoever took the cash.")
                token = "".join(c for c in request.POST.get("pay_token", "") if c.isalnum())[:16]
                if not reference and not token:
                    if inv.balance <= 0:
                        raise ValueError("This invoice is already paid in full.")
                    raise ValueError("Reopen the invoice to record the cash payment.")
                if not reference:
                    # a cash payment has no bank reference: the form's own
                    # token stands in, so the same submission counts once
                    reference = f"CASH-{token}"
            elif not reference:
                raise ValueError("Give the bank or M-Pesa reference.")
            day = request.POST.get("date") or ""
            received = None
            if day:
                received = timezone.make_aware(dt.datetime.combine(
                    dt.date.fromisoformat(day), dt.time(12)))
            banked = request.POST.get("banked_on") or ""
            banked = dt.date.fromisoformat(banked) if banked else None
            pay = payments.record(method=method, amount=amount, reference=reference,
                                  invoice=inv, by=by, received_at=received,
                                  note=request.POST.get("note", ""),
                                  received_by=received_by, banked_on=banked, by_hand=True)
            msg = f"Recorded {pay.currency} {pay.amount}"
            msg += f" in cash, receipt {pay.receipt_number}." if method == Payment.CASH else "."
        elif action == "credit":
            amount = _money(request.POST.get("amount"))
            if amount is None or not reason:
                raise ValueError("Give the amount and the reason.")
            note = inv_service.credit(inv, amount, reason, by=by)
            msg = f"Credit note {note.number}."
        elif action == "void":
            if not reason:
                raise ValueError("Give the reason.")
            inv_service.void(inv, reason, by=by)
            msg = "Voided."
        else:
            raise Http404
    except (ValueError, TypeError) as exc:
        return done(back, str(exc), "error")
    audit(request, f"billing.invoice_{action}", inv.church, f"{inv.number or inv.pk}: {msg}")
    return done(back, msg)


@staff_required
def invoice_pdf(request, pk, kind="invoice"):
    from billing.models import CreditNote, Invoice, Payment
    from billing.services import pdf
    if kind == "invoice":
        obj = get_object_or_404(Invoice.objects.using("control"), pk=pk)
        data, name = pdf.invoice_pdf(obj), f"{obj.number or 'draft'}.pdf"
    elif kind == "credit":
        obj = get_object_or_404(CreditNote.objects.using("control"), pk=pk)
        data, name = pdf.credit_note_pdf(obj), f"{obj.number}.pdf"
    else:
        obj = get_object_or_404(Payment.objects.using("control"), pk=pk)
        data, name = pdf.receipt_pdf(obj), f"{obj.receipt_number or 'receipt'}.pdf"
    response = HttpResponse(data, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{name}"'
    return response


@staff_required
def payments_list(request):
    from billing.models import Invoice, Payment
    from billing.services import payments
    if request.method == "POST":
        back = request.get_full_path()
        pay = get_object_or_404(Payment.objects.using("control"), pk=request.POST.get("payment"))
        inv = Invoice.objects.using("control").filter(
            number__iexact=(request.POST.get("invoice") or "").strip()).first()
        if inv is None:
            return done(back, "No invoice with that number.", "error")
        try:
            payments.allocate(pay, inv, by=request.staff.username)
        except ValueError as exc:
            return done(back, str(exc), "error")
        audit(request, "billing.payment_matched", inv.church, f"{pay.reference} to {inv.number}")
        return done(back, f"Matched to {inv.number}.")
    return page(request, "console/billing_payments.html", {
        "unmatched": _rows(request, payments.unmatched(), "queue"),
        "query": request.GET,
        "rows": _rows(request, Payment.objects.using("control").select_related("church", "invoice"))},
        "billing")


@staff_required
def reminders(request):
    from billing.models import ChurchBilling, ReminderLog
    return page(request, "console/billing_reminders.html", {
        "query": request.GET,
        "rows": _rows(request, ReminderLog.objects.using("control").select_related("church")
                      .order_by("-sent_at", "-pk")),
        "paused": ChurchBilling.objects.using("control").select_related("church")
        .filter(reminders_paused_until__gte=timezone.localdate())}, "billing")


@staff_required
def reports(request):
    from billing.services import reports as r
    if request.GET.get("format") == "xlsx":
        response = HttpResponse(
            r.workbook(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = (f'attachment; filename="treasury-billing-'
                                           f'{timezone.localdate():%Y-%m-%d}.xlsx"')
        return response
    plans, modules = r.per_plan_and_module()
    return page(request, "console/billing_reports.html", {
        "income": r.income_by_month(), "outstanding": r.outstanding(), "ending": r.ending(),
        "lapsed": r.lapsed(), "plans": plans, "modules": modules}, "billing")


# ---------------------------------------------------------------- settings

TEXT_FIELDS = ["business_name", "business_address", "business_pin", "business_email",
               "business_phone", "invoice_footer", "vat_label", "invoice_prefix",
               "credit_note_prefix", "receipt_prefix", "default_term", "bank_name",
               "bank_branch", "bank_account_name", "bank_account_number", "bank_swift",
               "mpesa_environment", "mpesa_shortcode", "public_base_url", "sms_api_url",
               "sms_partner_id", "sms_shortcode", "cash_instructions"]
SECRET_FIELDS = ["mpesa_consumer_key", "mpesa_consumer_secret", "mpesa_passkey",
                 "sms_api_key"]
BOOL_FIELDS = ["vat_enabled", "prices_include_vat", "remind_by_email", "remind_by_sms",
               "mpesa_enabled", "cash_enabled"]
MONEY_FIELDS = ["vat_rate", "extra_staff_monthly", "extra_staff_annual", "training_monthly",
                "training_annual"]


@staff_required
def billing_settings(request):
    from billing.models import BillingSettings
    from core.modules import OPTIONAL
    s = BillingSettings.get()
    if request.method == "POST":
        errors = []
        for f in TEXT_FIELDS:
            if f in request.POST:
                setattr(s, f, request.POST.get(f, "").strip())
        for f in SECRET_FIELDS:
            value = request.POST.get(f, "").strip()
            if value:                       # blank keeps the stored secret
                setattr(s, f, value)
        for f in BOOL_FIELDS:
            setattr(s, f, request.POST.get(f) == "1")
        for f in MONEY_FIELDS:
            if f not in request.POST:
                continue
            text = (request.POST.get(f) or "0").strip()
            try:
                setattr(s, f, inputs.amount(text, digits=5 if f == "vat_rate" else 12))
            except ValueError as exc:
                errors.append(f"{f.replace('_', ' ')}. {exc}")
        if "invoice_days_before" in request.POST:
            try:
                s.invoice_days_before = inputs.count(
                    request.POST["invoice_days_before"], "Days before invoice",
                    minimum=1, maximum=32767)
            except ValueError as exc:
                errors.append(str(exc))
        if "reminder_days" in request.POST:
            raw = request.POST["reminder_days"].strip()
            try:
                # Removing embedded spaces would turn “1 4” into day 14.
                days = [int(part.strip()) for part in raw.split(",")] if raw else []
                if "_" in raw:
                    raise ValueError
                s.reminder_days = sorted(set(days))
            except ValueError:
                errors.append("Use whole numbers separated by commas for reminder days.")
        prices = dict(s.module_prices or {})
        for m in OPTIONAL:
            for term in ("monthly", "annual"):
                key = f"module_{m.key}_{term}"
                if key not in request.POST:
                    continue
                text = request.POST[key].strip()
                if text:
                    try:
                        prices.setdefault(m.key, {})[term] = str(inputs.amount(text))
                    except ValueError as exc:
                        errors.append(f"{m.label} {term} price. {exc}")
                elif m.key in prices:
                    prices[m.key].pop(term, None)
                    if not prices[m.key]:
                        prices.pop(m.key)
        s.module_prices = prices
        for key, label, validate in (
                ("business_email", "Invoice email", validate_email),
                ("public_base_url", "Public address", URLValidator(schemes=["http", "https"])),
                ("sms_api_url", "SMS address", URLValidator(schemes=["http", "https"]))):
            if key in request.POST and getattr(s, key):
                try:
                    validate(getattr(s, key))
                except ValidationError as exc:
                    errors.append(f"{label}. {exc.messages[0]}")
        try:
            s.full_clean()
        except ValidationError as exc:
            for key, problems in exc.message_dict.items():
                errors.append(f"{key.replace('_', ' ').capitalize()}. {' '.join(problems)}")
        if request.POST.get("new_callback_token") == "1" or not s.callback_token:
            import secrets
            s.callback_token = secrets.token_urlsafe(24)
        if errors:
            return done("/console/billing/settings/", "Not saved: " + "; ".join(errors) + ".",
                        "error")
        s.save(using="control")
        audit(request, "billing.settings")
        return done("/console/billing/settings/", "Saved.")
    modules = [{"m": m, "monthly": s.module_price(m.key, "monthly") or "",
                "annual": s.module_price(m.key, "annual") or ""} for m in OPTIONAL]
    return page(request, "console/billing_settings.html", {
        "s": s, "modules": modules, "days": ",".join(str(d) for d in s.schedule())},
        "billing")


@staff_required
def register_urls(request):
    bad = post_only(request)
    if bad:
        return bad
    from billing.services import mpesa
    try:
        mpesa.register_urls()
    except mpesa.MpesaError as exc:
        return done("/console/billing/settings/", f"Registration failed. {exc}", "error")
    except OSError:
        return done("/console/billing/settings/", "Registration could not be confirmed. "
                    "Check the payment addresses with Safaricom before retrying.", "error")
    audit(request, "billing.register_urls")
    return done("/console/billing/settings/", "Payment addresses registered with Safaricom.")


@staff_required
def plans(request):
    from core.modules import OPTIONAL
    from tenants.models import LicenceSettings, Plan
    if request.method == "POST":
        return _save_plan(request)
    return page(request, "console/plans.html", {
        "plans": Plan.objects.using("control").order_by("sort_order", "code"),
        "modules": OPTIONAL, "ls": LicenceSettings.get()}, "plans")


def _save_plan(request):
    from core.modules import BY_KEY
    from tenants.models import CODE_VALIDATOR, LicenceSettings, Plan
    action = request.POST.get("action")
    if action == "licence_settings":
        ls = LicenceSettings.get()
        try:
            for f in ("trial_days", "expiring_days", "grace_days", "readonly_until_day",
                      "archive_after_days"):
                setattr(ls, f, inputs.count(
                    request.POST.get(f), f.replace("_", " ").capitalize(),
                    minimum=1 if f in ("trial_days", "expiring_days") else 0, maximum=32767))
            if ls.grace_days > ls.readonly_until_day:
                raise ValueError("The read-only cutoff must be on or after the last grace day.")
        except ValueError as exc:
            return done("/console/plans/", str(exc), "error")
        ls.currency = (request.POST.get("currency") or "KES").strip()[:3].upper()
        ls.support_contact = (request.POST.get("support_contact") or "").strip()
        ls.save(using="control")
        audit(request, "licence.settings")
        from tenants import licensing
        licensing.clear()
        return done("/console/plans/", "Saved.")
    pk = request.POST.get("plan")
    if pk and not (pk.isascii() and pk.isdecimal() and len(pk) <= 18):
        return done("/console/plans/", "Choose an existing plan.", "error")
    p = Plan.objects.using("control").filter(pk=pk).first() if pk else Plan()
    if p is None:
        raise Http404
    if not p.pk:
        code = (request.POST.get("code") or "").strip().lower()
        try:
            CODE_VALIDATOR(code)
        except Exception:  # noqa: BLE001
            return done("/console/plans/", "The plan code must be lower-case letters, "
                                           "digits and hyphens.", "error")
        if Plan.objects.using("control").filter(code=code).exists():
            return done("/console/plans/", "A plan with that code exists.", "error")
        p.code = code
    p.name = (request.POST.get("name") or p.code).strip()[:80]
    p.modules = [k for k in request.POST.getlist("modules") if k in BY_KEY]
    try:
        for f in ("monthly_price", "annual_price"):
            setattr(p, f, inputs.amount(request.POST.get(f) or "0"))
        for f in ("staff_user_limit", "member_limit"):
            text = (request.POST.get(f) or "").strip()
            setattr(p, f, inputs.count(text, f.replace("_", " ").capitalize()) if text else None)
        p.sort_order = inputs.count(request.POST.get("sort_order") or "0", "Order", maximum=32767)
    except ValueError as exc:
        return done("/console/plans/", str(exc), "error")
    p.includes_training = request.POST.get("includes_training") == "1"
    p.active = request.POST.get("active") == "1"
    from django.core.exceptions import ValidationError
    try:
        p.full_clean(validate_unique=False)
    except ValidationError as exc:
        return done("/console/plans/", " ".join(exc.messages), "error")
    p.save(using="control")
    audit(request, "plan.saved", None, f"{p.code}: {p.name}")
    return done("/console/plans/", f"Saved {p.name}. Licences on it keep their own copy "
                                   f"until their plan is changed or renewed.")
