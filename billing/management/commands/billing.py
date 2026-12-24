"""Billing for church licences (SaaS plan, phase 5). Platform staff only.

Settings (prices, VAT, your details, payment details, reminders):
    manage.py billing settings                       # show them
    manage.py billing settings --vat on --vat-rate 16 --prices-include-vat no
    manage.py billing settings --module-price loans:annual:6000 --module-price loans:monthly:600
    manage.py billing settings --extra-staff annual:3000 --training annual:10000
    manage.py billing settings --business-name "..." --business-pin P000... \\
        --paybill 123456 --bank-name "..." --bank-account-number "..."
    manage.py billing settings --reminder-days=-14,-7,-1,0,7,14,30,60,90 --sms on

Church contacts and pauses:
    manage.py billing contact <church> --email billing@church.org --phone 0712...
    manage.py billing pause <church> --until 2027-02-15 --reason "Payment promised"
    manage.py billing resume <church>

Invoices:
    manage.py billing invoices [--church <church>] [--open]
    manage.py billing renewal <church>               # raise the renewal invoice now
    manage.py billing change <church> --module loans --staff 2 --reason "..."
    manage.py billing pdf INV-2027-0001 --out inv.pdf
    manage.py billing credit INV-2027-0001 --amount 500 --reason "Discount agreed"
    manage.py billing void INV-2027-0001 --reason "Raised twice"

Payments:
    manage.py billing pay INV-2027-0001 --amount 25000 --reference FT2701... \\
        --date 2027-01-05 --method bank
    manage.py billing unmatched
    manage.py billing match <payment id> INV-2027-0001

M-Pesa, the daily run and reports:
    manage.py billing register-urls
    manage.py billing daily [--dry-run]              # cron, once a day
    manage.py billing report --out billing.xlsx
"""
import datetime as dt
import getpass
import os
import secrets
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from billing.models import BillingSettings, ChurchBilling, Invoice, Payment
from tenants import lookup

ON_OFF = ("on", "off")


def _money(text):
    try:
        value = Decimal(str(text))
    except InvalidOperation as exc:
        raise CommandError(f"'{text}' is not an amount.") from exc
    if value < 0:
        raise CommandError("Amounts cannot be negative.")
    return value


def _date(text):
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise CommandError(f"'{text}' is not a date (YYYY-MM-DD).") from exc


def _term_price(text, flag):
    try:
        term, amount = text.split(":", 1)
    except ValueError as exc:
        raise CommandError(f"{flag} takes term:amount, e.g. annual:3000") from exc
    if term not in ("monthly", "annual"):
        raise CommandError(f"{flag}: the term is monthly or annual.")
    return term, _money(amount)


class Command(BaseCommand):
    help = "Prices, VAT, invoices, payments and reminders for church licences."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        p = sub.add_parser("settings", help="Show or change the billing settings.")
        for flag in ("--business-name", "--business-address", "--business-pin",
                     "--business-email", "--business-phone", "--invoice-footer",
                     "--vat-label", "--invoice-prefix", "--credit-note-prefix",
                     "--receipt-prefix", "--bank-name", "--bank-branch",
                     "--bank-account-name", "--bank-account-number", "--bank-swift",
                     "--paybill", "--mpesa-consumer-key", "--mpesa-consumer-secret",
                     "--mpesa-passkey", "--public-base-url", "--sms-api-url",
                     "--sms-api-key", "--sms-partner-id", "--sms-shortcode",
                     "--reminder-days", "--cash-instructions"):
            p.add_argument(flag)
        p.add_argument("--vat", choices=ON_OFF)
        p.add_argument("--vat-rate")
        p.add_argument("--prices-include-vat", choices=("yes", "no"))
        p.add_argument("--invoice-days-before", type=int)
        p.add_argument("--default-term", choices=("monthly", "annual"))
        p.add_argument("--module-price", action="append", default=[],
                       help="module:term:amount, e.g. loans:annual:6000 (repeat).")
        p.add_argument("--extra-staff", action="append", default=[],
                       help="term:amount for each office user above the plan.")
        p.add_argument("--training", action="append", default=[],
                       help="term:amount for a training copy the plan doesn't include.")
        p.add_argument("--mpesa", choices=ON_OFF)
        p.add_argument("--cash", choices=ON_OFF)
        p.add_argument("--mpesa-environment", choices=("sandbox", "production"))
        p.add_argument("--new-callback-token", action="store_true")
        p.add_argument("--email-reminders", choices=ON_OFF)
        p.add_argument("--sms", choices=ON_OFF, help="Send reminders by SMS too.")

        p = sub.add_parser("contact", help="A church's billing contact.")
        p.add_argument("code")
        for flag in ("--name", "--email", "--phone", "--address", "--pin"):
            p.add_argument(flag)
        p = sub.add_parser("pause", help="Pause a church's reminders.")
        p.add_argument("code")
        p.add_argument("--until", required=True)
        p.add_argument("--reason", required=True)
        p = sub.add_parser("resume", help="Resume a church's reminders.")
        p.add_argument("code")

        p = sub.add_parser("invoices", help="List invoices.")
        p.add_argument("--church")
        p.add_argument("--open", action="store_true", help="Only those with a balance.")
        p = sub.add_parser("renewal", help="Raise a church's renewal invoice now.")
        p.add_argument("code")
        p.add_argument("--no-send", action="store_true")
        p = sub.add_parser("change", help="Invoice something added mid-term.")
        p.add_argument("code")
        p.add_argument("--module", action="append", default=[])
        p.add_argument("--staff", type=int, default=0)
        p.add_argument("--training", action="store_true")
        p.add_argument("--reason", default="")
        p = sub.add_parser("pdf", help="Write an invoice PDF.")
        p.add_argument("number")
        p.add_argument("--out", required=True)
        p = sub.add_parser("credit", help="A credit note against an invoice.")
        p.add_argument("number")
        p.add_argument("--amount", required=True)
        p.add_argument("--reason", required=True)
        p = sub.add_parser("void", help="Void an unpaid invoice.")
        p.add_argument("number")
        p.add_argument("--reason", required=True)

        p = sub.add_parser("pay", help="Record a payment against an invoice.")
        p.add_argument("number")
        p.add_argument("--amount", required=True)
        p.add_argument("--reference", default="", help="Needed except for cash.")
        p.add_argument("--method", default="bank",
                       choices=[m for m, _ in Payment.METHOD_CHOICES])
        p.add_argument("--received-by", default="", help="Cash: who took the money.")
        p.add_argument("--banked-on", help="Cash: the day it was paid into the bank.")
        p.add_argument("--date")
        p.add_argument("--payer", default="")
        sub.add_parser("unmatched", help="Payments that matched no invoice.")
        p = sub.add_parser("match", help="Match an unmatched payment to an invoice.")
        p.add_argument("payment_id", type=int)
        p.add_argument("number")

        sub.add_parser("register-urls", help="Register the paybill callback addresses.")
        p = sub.add_parser("daily", help="Raise renewal invoices and send reminders.")
        p.add_argument("--dry-run", action="store_true")
        p = sub.add_parser("report", help="Every billing report, as Excel.")
        p.add_argument("--out", required=True)

    # -- helpers ------------------------------------------------------------

    def _by(self):
        return os.environ.get("SUDO_USER") or getpass.getuser() or "platform"

    def _church(self, code):
        church = lookup.church_by_code(code)
        if church is None:
            raise CommandError(f"No church with code '{code}'.")
        return church

    def _invoice(self, number):
        inv = Invoice.objects.using("control").filter(number=number).first()
        if inv is None:
            raise CommandError(f"No invoice {number}.")
        return inv

    def _line(self, inv):
        return (f"{inv.number or 'draft':<15} {inv.church.code:<16} {inv.status_label:<10} "
                f"{inv.currency} {inv.total:>12,.2f}  balance {inv.balance:>12,.2f}  "
                f"due {inv.due_date or '-'}")

    def handle(self, *args, **o):
        try:
            getattr(self, "do_" + o["action"].replace("-", "_"))(o)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

    # -- settings -----------------------------------------------------------

    def do_settings(self, o):
        s = BillingSettings.get()
        text_fields = {
            "business_name": "business_name", "business_address": "business_address",
            "business_pin": "business_pin", "business_email": "business_email",
            "business_phone": "business_phone", "invoice_footer": "invoice_footer",
            "vat_label": "vat_label", "invoice_prefix": "invoice_prefix",
            "credit_note_prefix": "credit_note_prefix", "receipt_prefix": "receipt_prefix",
            "bank_name": "bank_name", "bank_branch": "bank_branch",
            "bank_account_name": "bank_account_name",
            "bank_account_number": "bank_account_number", "bank_swift": "bank_swift",
            "paybill": "mpesa_shortcode", "mpesa_consumer_key": "mpesa_consumer_key",
            "mpesa_consumer_secret": "mpesa_consumer_secret",
            "mpesa_passkey": "mpesa_passkey", "public_base_url": "public_base_url",
            "sms_api_url": "sms_api_url", "sms_api_key": "sms_api_key",
            "sms_partner_id": "sms_partner_id", "sms_shortcode": "sms_shortcode",
            "cash_instructions": "cash_instructions"}
        for flag, field in text_fields.items():
            if o.get(flag) is not None:
                setattr(s, field, o[flag].replace("\\n", "\n"))
        if o["vat"]:
            s.vat_enabled = o["vat"] == "on"
        if o["vat_rate"] is not None:
            rate = _money(o["vat_rate"])
            if rate > 100:
                raise CommandError("A VAT rate is a percentage, e.g. 16.")
            s.vat_rate = rate
        if o["prices_include_vat"]:
            s.prices_include_vat = o["prices_include_vat"] == "yes"
        if o["invoice_days_before"] is not None:
            s.invoice_days_before = o["invoice_days_before"]
        if o["default_term"]:
            s.default_term = o["default_term"]
        prices = dict(s.module_prices or {})
        if o["module_price"]:
            from core.modules import BY_KEY, CORE
            for item in o["module_price"]:
                try:
                    key, term, amount = item.split(":", 2)
                except ValueError as exc:
                    raise CommandError("--module-price takes module:term:amount") from exc
                if key not in BY_KEY or key == CORE:
                    raise CommandError(f"Unknown module '{key}'.")
                if term not in ("monthly", "annual"):
                    raise CommandError("--module-price: the term is monthly or annual.")
                prices.setdefault(key, {})[term] = str(_money(amount))
            s.module_prices = prices
        for item in o["extra_staff"]:
            term, amount = _term_price(item, "--extra-staff")
            setattr(s, f"extra_staff_{term}", amount)
        for item in o["training"]:
            term, amount = _term_price(item, "--training")
            setattr(s, f"training_{term}", amount)
        if o["mpesa"]:
            s.mpesa_enabled = o["mpesa"] == "on"
        if o["cash"]:
            s.cash_enabled = o["cash"] == "on"
        if o["mpesa_environment"]:
            s.mpesa_environment = o["mpesa_environment"]
        if o["new_callback_token"] or not s.callback_token:
            s.callback_token = secrets.token_urlsafe(24)
            self.stdout.write("New callback token: run 'billing register-urls' again.")
        if o["email_reminders"]:
            s.remind_by_email = o["email_reminders"] == "on"
        if o["sms"]:
            s.remind_by_sms = o["sms"] == "on"
        if o["reminder_days"] is not None:
            try:
                s.reminder_days = sorted({int(x) for x in o["reminder_days"].split(",")
                                          if x.strip()})
            except ValueError as exc:
                raise CommandError("--reminder-days takes whole numbers, e.g. "
                                   "-14,-7,-1,0,7") from exc
        s.save(using="control")
        self._show_settings(s)

    def _show_settings(self, s):
        w = self.stdout.write
        w(f"Business: {s.business_name or '(not set)'}; PIN {s.business_pin or '-'}; "
          f"{s.business_email or '-'}; {s.business_phone or '-'}")
        if s.vat_enabled:
            w(f"VAT: on at {s.vat_rate}% ({'prices include VAT' if s.prices_include_vat else 'added on top'})")
        else:
            w("VAT: off")
        w(f"Numbering: {s.invoice_prefix}-YYYY-NNNN, {s.credit_note_prefix}-…, {s.receipt_prefix}-…")
        w(f"Renewal invoice {s.invoice_days_before} days before the end; trials and open "
          f"licences renew {s.default_term}")
        w(f"Extra office user: {s.extra_staff_monthly}/month, {s.extra_staff_annual}/year; "
          f"training copy: {s.training_monthly}/month, {s.training_annual}/year")
        for key, terms in sorted((s.module_prices or {}).items()):
            w(f"Add-on {key}: {terms.get('monthly', '0')}/month, {terms.get('annual', '0')}/year")
        w(f"Bank: {s.bank_name or '-'} {s.bank_account_number or ''}")
        w(f"Cash: {'on' if s.cash_enabled else 'off'}"
          + (f" ({s.cash_instructions})" if s.cash_instructions else ""))
        w(f"M-Pesa: {'on' if s.mpesa_enabled else 'off'} ({s.mpesa_environment}), paybill "
          f"{s.mpesa_shortcode or '-'}, keys {'set' if s.mpesa_consumer_key else 'not set'}, "
          f"callbacks at {s.public_base_url or '(no public address)'}")
        w(f"Reminders on days {', '.join(map(str, s.schedule()))} by "
          + " and ".join([c for c, on in (("email", s.remind_by_email), ("SMS", s.remind_by_sms))
                          if on] or ["nothing"]))

    # -- contacts -------------------------------------------------------------

    def do_contact(self, o):
        b = ChurchBilling.for_church(self._church(o["code"]))
        for flag, field in (("name", "contact_name"), ("email", "email"), ("phone", "phone"),
                            ("address", "address"), ("pin", "kra_pin")):
            if o[flag] is not None:
                setattr(b, field, o[flag].replace("\\n", "\n"))
        b.save(using="control")
        self.stdout.write(f"{b.contact_name}; {b.email or '-'}; {b.phone or '-'}; "
                          f"PIN {b.kra_pin or '-'}")

    def do_pause(self, o):
        b = ChurchBilling.for_church(self._church(o["code"]))
        b.reminders_paused_until = _date(o["until"])
        b.pause_reason = o["reason"][:200]
        b.save(using="control")
        self.stdout.write(f"Reminders paused until {b.reminders_paused_until}.")

    def do_resume(self, o):
        b = ChurchBilling.for_church(self._church(o["code"]))
        b.reminders_paused_until = None
        b.pause_reason = ""
        b.save(using="control")
        self.stdout.write("Reminders resumed.")

    # -- invoices -------------------------------------------------------------

    def do_invoices(self, o):
        qs = Invoice.objects.using("control").select_related("church").exclude(
            status=Invoice.DRAFT)
        if o["church"]:
            qs = qs.filter(church=self._church(o["church"]))
        if o["open"]:
            qs = qs.filter(status__in=(Invoice.SENT, Invoice.PART_PAID))
        for inv in qs:
            self.stdout.write(self._line(inv))

    def do_renewal(self, o):
        from billing.services import invoices
        from tenants import licensing
        church = self._church(o["code"])
        lic = licensing.ensure_licence(church)
        inv = invoices.raise_renewal(lic, by=self._by(), send=not o["no_send"])
        if inv is None:
            raise CommandError("No renewal invoice: the licence has no end date, or its "
                               "prices are not set.")
        self.stdout.write(self._line(inv))

    def do_change(self, o):
        from billing.services import invoices
        from tenants import licensing
        lic = licensing.ensure_licence(self._church(o["code"]))
        inv = invoices.raise_change(lic, modules=o["module"], staff=o["staff"],
                                    training=o["training"], by=self._by(),
                                    reason=o["reason"])
        if inv is None:
            raise CommandError("Nothing to invoice: no current term, or no price set.")
        self.stdout.write(self._line(inv))

    def do_pdf(self, o):
        from billing.services import pdf
        with open(o["out"], "wb") as fh:
            fh.write(pdf.invoice_pdf(self._invoice(o["number"])))
        self.stdout.write(f"Wrote {o['out']}.")

    def do_credit(self, o):
        from billing.services import invoices
        note = invoices.credit(self._invoice(o["number"]), _money(o["amount"]), o["reason"],
                               by=self._by())
        self.stdout.write(f"{note.number}: {note.amount} credited on {note.invoice.number}.")

    def do_void(self, o):
        from billing.services import invoices
        inv = invoices.void(self._invoice(o["number"]), o["reason"], by=self._by())
        self.stdout.write(self._line(inv))

    # -- payments -------------------------------------------------------------

    def do_pay(self, o):
        from billing.services import payments
        inv = self._invoice(o["number"])
        when = None
        if o["date"]:
            d = _date(o["date"])
            when = timezone.make_aware(dt.datetime(d.year, d.month, d.day, 12))
        if o["method"] == Payment.CASH:
            if not o["received_by"]:
                raise CommandError("Give --received-by: who took the cash.")
        elif not o["reference"]:
            raise CommandError("Give --reference: the bank or M-Pesa reference.")
        try:
            pay = payments.record(method=o["method"], amount=_money(o["amount"]),
                                  reference=o["reference"], invoice=inv,
                                  payer_name=o["payer"], received_at=when, by=self._by(),
                                  received_by=o["received_by"],
                                  banked_on=_date(o["banked_on"]) if o["banked_on"] else None,
                                  by_hand=True)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        inv.refresh_from_db(using="control")
        self.stdout.write(f"Recorded {pay.amount} as receipt {pay.receipt_number}.")
        self.stdout.write(self._line(inv))

    def do_unmatched(self, o):
        from billing.services import payments
        for p in payments.unmatched():
            self.stdout.write(f"{p.pk:>6} {p.received_at:%Y-%m-%d} {p.get_method_display():<15} "
                              f"{p.amount:>10,.2f} {p.reference:<14} account '{p.account_text}' "
                              f"{p.payer_name} {p.note}")

    def do_match(self, o):
        from billing.services import payments
        pay = Payment.objects.using("control").filter(pk=o["payment_id"]).first()
        if pay is None:
            raise CommandError("No such payment.")
        payments.allocate(pay, self._invoice(o["number"]), by=self._by())
        self.stdout.write(f"Matched; receipt {pay.receipt_number}.")

    # -- M-Pesa, daily run, reports ----------------------------------------

    def do_register_urls(self, o):
        from billing.services import mpesa
        try:
            data = mpesa.register_urls()
        except mpesa.MpesaError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"Registered: {data}")

    def do_daily(self, o):
        from billing.services import reminders
        if o["dry_run"]:
            summary = reminders.run(dry_run=True)
            self.stdout.write(f"Dry run, nothing changed: {summary['invoices']} invoice(s) "
                              f"would be raised, {summary['reminders']} reminder(s) would "
                              f"be sent, {summary['skipped']} church(es) paused.")
            return
        summary = reminders.run()
        from console.ops import heartbeat
        heartbeat("last_billing_daily")
        self.stdout.write(f"{summary['invoices']} invoice(s) raised, {summary['reminders']} "
                          f"reminder(s) sent, {summary['skipped']} church(es) paused.")

    def do_report(self, o):
        from billing.services import reports
        with open(o["out"], "wb") as fh:
            fh.write(reports.workbook())
        self.stdout.write(f"Wrote {o['out']}.")
