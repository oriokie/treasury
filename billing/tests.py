"""Phase 5: invoices, payments, M-Pesa, reminders and billing reports."""
import base64
import datetime as dt
import io
import json
import os
import shutil
import sqlite3
import tempfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from billing.models import (BillingSettings, ChurchBilling, CreditNote, Invoice, Payment,
                            PaymentPrompt, ReminderLog)
from billing.services import invoices, mpesa, payments, pricing, reminders, reports
from core.models import SiteConfig
from tenants import context, licensing, lookup
from tenants.models import Church, ChurchDomain, Licence, Plan

D = dt.date


def no_users(church, office=False):
    return (["billing@church.example"], ["254700000001"])


class BillingCase(TestCase):
    """A church with a Standard licence, prices set, no church database
    needed (the treasurers' addresses are stubbed)."""

    databases = {"default", "control"}

    def setUp(self):
        licensing.clear()
        for model in (ReminderLog, PaymentPrompt, Payment, CreditNote, Invoice):
            model.objects.using("control").all().delete()
        Licence.objects.using("control").all().delete()
        Plan.objects.using("control").all().delete()
        self.church = Church.objects.using("control").create(
            code="grace", name="Grace Church", db_name="unused-grace.sqlite3")
        self.plan = Plan.objects.using("control").create(
            code="standard", name="Standard", modules=["budget", "pledges"],
            monthly_price=Decimal("2500"), annual_price=Decimal("25000"),
            staff_user_limit=5, includes_training=False)
        self.lic = Licence.objects.using("control").create(
            church=self.church, plan=self.plan, modules=["budget", "pledges"],
            term=Licence.ANNUAL, starts_on=D(2026, 5, 1), ends_on=D(2027, 4, 30),
            staff_user_limit=5, price=Decimal("25000"))
        s = BillingSettings.get()
        s.business_name = "Treasury Ltd"
        s.mpesa_shortcode = "123456"
        s.bank_name, s.bank_account_number = "Equity", "0123456789"
        s.module_prices = {"loans": {"annual": "6000", "monthly": "600"}}
        s.extra_staff_annual = Decimal("3000")
        s.training_annual = Decimal("10000")
        s.public_base_url = "https://billing.example.org"
        s.callback_token = "secret-token"
        s.save(using="control")
        ChurchBilling.objects.using("control").filter(church=self.church).delete()
        ChurchBilling.objects.using("control").create(
            church=self.church, contact_name="Grace Church", email="billing@church.example")
        p = mock.patch("billing.services.notify.recipients", side_effect=no_users)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(licensing.clear)

    def settings(self, **kw):
        s = BillingSettings.get()
        for k, v in kw.items():
            setattr(s, k, v)
        s.save(using="control")
        return s


class PricingTests(BillingCase):
    def test_vat_off_on_top_and_included(self):
        s = self.settings(vat_enabled=False)
        self.assertEqual(pricing.totals([Decimal("1000")], s),
                         (Decimal("1000.00"), Decimal("0.00"), Decimal("1000.00")))
        s = self.settings(vat_enabled=True, vat_rate=Decimal("16"), prices_include_vat=False)
        self.assertEqual(pricing.totals([Decimal("1000")], s),
                         (Decimal("1000.00"), Decimal("160.00"), Decimal("1160.00")))
        s = self.settings(prices_include_vat=True)
        self.assertEqual(pricing.totals([Decimal("1160")], s),
                         (Decimal("1000.00"), Decimal("160.00"), Decimal("1160.00")))

    def test_renewal_lines_cover_plan_add_ons_users_and_training(self):
        self.lic.modules = ["budget", "pledges", "loans"]
        self.lic.staff_user_limit = 7
        self.lic.includes_training = True
        lines = pricing.term_lines(self.lic, "annual", D(2027, 5, 1), D(2028, 4, 30),
                                   BillingSettings.get())
        got = [(line.kind, line.amount) for line in lines]
        self.assertEqual(got, [("plan", Decimal("25000.00")), ("module", Decimal("6000.00")),
                               ("staff", Decimal("6000.00")), ("training", Decimal("10000.00"))])
        self.assertIn("1 May 2027 to 30 Apr 2028", lines[0].description)

    def test_proration_to_the_day(self):
        factor, left, days = pricing.proration(D(2026, 5, 1), D(2027, 4, 30), D(2027, 2, 1))
        self.assertEqual((left, days), (89, 365))
        self.assertEqual(pricing.money(Decimal("6000") * factor), Decimal("1463.01"))


class InvoiceTests(BillingCase):
    def test_renewal_invoice_is_numbered_sent_once_and_due_at_the_end(self):
        mail.outbox = []
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31))
        self.assertEqual(inv.number, "INV-2027-0001")
        self.assertEqual(inv.payment_reference, "INV20270001")
        self.assertEqual((inv.status, inv.due_date), (Invoice.SENT, D(2027, 4, 30)))
        self.assertEqual((inv.period_start, inv.period_end), (D(2027, 5, 1), D(2028, 4, 30)))
        self.assertEqual(inv.total, Decimal("25000.00"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].attachments[0][0], "INV-2027-0001.pdf")
        self.assertIn("M-Pesa Pay Bill: Business number 123456, account number INV20270001",
                      mail.outbox[0].body)
        # raised once
        self.assertEqual(invoices.raise_renewal(self.lic, today=D(2027, 4, 1)).pk, inv.pk)
        self.assertEqual(Invoice.objects.using("control").count(), 1)

    def test_no_invoice_while_prices_are_not_set(self):
        self.lic.price = 0
        self.lic.save(using="control")
        self.plan.annual_price = 0
        self.plan.save(using="control")
        self.assertIsNone(invoices.raise_renewal(self.lic, today=D(2027, 3, 31)))

    def test_vat_is_frozen_on_the_invoice(self):
        self.settings(vat_enabled=True, vat_rate=Decimal("16"))
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        self.assertEqual((inv.subtotal, inv.vat_amount, inv.total),
                         (Decimal("25000.00"), Decimal("4000.00"), Decimal("29000.00")))
        self.settings(vat_enabled=False)
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.total, Decimal("29000.00"))

    def test_numbers_are_never_reused_and_restart_each_year(self):
        a = invoices.issue(invoices.create(self.church, [pricing.Line("other", "A", Decimal("1"))]),
                           send=False, today=D(2027, 1, 5))
        b = invoices.create(self.church, [pricing.Line("other", "B", Decimal("1"))])
        invoices.void(b, "never sent")
        c = invoices.issue(invoices.create(self.church, [pricing.Line("other", "C", Decimal("1"))]),
                           send=False, today=D(2027, 1, 6))
        d = invoices.issue(invoices.create(self.church, [pricing.Line("other", "D", Decimal("1"))]),
                           send=False, today=D(2028, 1, 2))
        self.assertEqual([a.number, c.number, d.number],
                         ["INV-2027-0001", "INV-2027-0002", "INV-2028-0001"])
        self.assertIsNone(Invoice.objects.using("control").get(pk=b.pk).number)

    def test_void_and_credit_notes(self):
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        note = invoices.credit(inv, Decimal("5000"), "Agreed discount")
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.balance, Decimal("20000.00"))
        self.assertTrue(note.number.startswith("CN-"))
        with self.assertRaises(ValueError):
            invoices.credit(inv, Decimal("30000"), "too much")
        invoices.void(inv, "Raised in error")
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.status, Invoice.VOID)
        self.assertEqual(inv.credit_notes.count(), 2)          # the full rest credited
        self.assertEqual(inv.balance, Decimal("0.00"))

    def test_one_renewal_invoice_per_term_even_when_raised_at_once(self):
        first = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        # the other caller checked before the first one committed
        with mock.patch.object(invoices, "open_renewal", side_effect=[None, None, first]):
            second = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(Invoice.objects.using("control").exclude(
            status=Invoice.DRAFT).count(), 1)
        # voided, a new one may be raised
        invoices.void(first, "Wrong contact")
        third = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        self.assertNotEqual(third.pk, first.pk)
        # credited in full (void by credit note), likewise
        invoices.credit(third, third.total, "Not wanted")
        third.refresh_from_db(using="control")
        self.assertEqual((third.status, third.renewal_key), (Invoice.VOID, None))
        fourth = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        self.assertNotEqual(fourth.pk, third.pk)

    def test_a_negotiated_price_runs_on_at_renewal(self):
        licensing.change_plan(self.lic, self.plan, "edwin", "Board deal", term="annual",
                              price=20000)
        self.assertTrue(self.lic.price_negotiated)
        licensing.renew(self.lic, "billing", "Paid", today=D(2027, 4, 20))
        self.assertEqual(self.lic.price, Decimal("20000"))
        inv = invoices.raise_renewal(self.lic, today=D(2028, 3, 31), send=False)
        self.assertEqual(inv.lines.first().unit_price, Decimal("20000.00"))
        # other changes that send the same price again leave the deal as it is
        licensing.change_plan(self.lic, self.plan, "edwin", "Back to list price", term="annual")
        self.assertFalse(self.lic.price_negotiated)
        licensing.update(self.lic, "edwin", "More users", staff_user_limit=8,
                         price=self.lic.price)
        self.assertFalse(self.lic.price_negotiated)
        licensing.update(self.lic, "edwin", "New deal", price=21000)
        self.assertTrue(self.lic.price_negotiated)
        # a change of term takes the plan's price
        licensing.renew(self.lic, "billing", "Paid", term="monthly", today=D(2028, 4, 20))
        self.assertEqual((self.lic.price, self.lic.price_negotiated), (Decimal("2500"), False))

    def test_a_paid_invoice_cannot_be_voided(self):
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        payments.record(method=Payment.BANK, amount=100, reference="FT1", invoice=inv)
        with self.assertRaises(ValueError):
            invoices.void(inv, "oops")

    def test_mid_term_change_is_invoiced_for_the_days_left(self):
        with mock.patch("django.utils.timezone.localdate", return_value=D(2027, 2, 1)):
            inv = invoices.raise_change(self.lic, modules=["loans"], staff=1,
                                        reason="Added loans", send=False)
        amounts = [(line.kind, line.amount) for line in inv.lines.all()]
        self.assertEqual(amounts, [("module", Decimal("1463.01")), ("staff", Decimal("731.51"))])
        self.assertIn("(89 of 365 days)", inv.lines.first().description)
        self.assertEqual(inv.kind, Invoice.CHANGE)

    def test_a_removal_waits_for_the_renewal_and_is_not_invoiced(self):
        self.lic.modules = ["budget", "pledges", "loans"]
        self.lic.save(using="control")
        licensing.set_modules(self.lic, remove=["loans"], by="edwin", reason="Not needed",
                              at_renewal=True)
        self.assertIn("loans", self.lic.modules)               # still theirs this term
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        self.assertFalse(inv.lines.filter(module_key="loans").exists())
        payments.record(method=Payment.BANK, amount=inv.total, reference="FT8", invoice=inv)
        self.lic.refresh_from_db(using="control")
        self.assertNotIn("loans", self.lic.modules)
        self.assertIn("loans", self.lic.readonly_modules)      # history stays visible
        self.assertEqual(self.lic.remove_at_renewal, [])

    def test_adding_a_module_by_command_can_invoice_it(self):
        out = io.StringIO()
        with mock.patch("django.utils.timezone.localdate", return_value=D(2027, 2, 1)):
            call_command("licence", "modules", "grace", "--add", "loans", "--invoice",
                         "--reason", "Wants loans", "--by", "edwin", stdout=out)
        self.assertIn("Invoiced: INV-2027-0001", out.getvalue())

    def test_pdfs(self):
        from billing.services import pdf
        self.settings(vat_enabled=True, vat_rate=Decimal("16"), prices_include_vat=True)
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        self.assertTrue(pdf.invoice_pdf(inv).startswith(b"%PDF"))
        note = invoices.credit(inv, Decimal("100"), "Rounding")
        self.assertTrue(pdf.credit_note_pdf(note).startswith(b"%PDF"))
        pay = payments.record(method=Payment.BANK, amount=1000, reference="FT9", invoice=inv)
        self.assertTrue(pdf.receipt_pdf(pay).startswith(b"%PDF"))


    def test_what_the_invoice_pdf_says_at_the_top(self):
        from billing.services import pdf
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)

        def top(today=D(2027, 4, 1)):
            return pdf._standing(inv, today)[:3]
        self.assertEqual(top(), ("Amount due", inv.total, f"Due on {pdf._fmt_date(inv.due_date)}"))
        self.assertIn("Was due on", top(inv.due_date + dt.timedelta(days=1))[2])
        inv.amount_paid = Decimal("10000")
        self.assertEqual(top()[:2], ("Left to pay", inv.total - 10000))
        inv.amount_paid, inv.status = inv.total, Invoice.PAID
        self.assertEqual(top()[0], "Paid")
        inv.status = Invoice.VOID
        self.assertEqual(top()[:2], ("Nothing to pay", 0))
        inv.status = Invoice.DRAFT
        self.assertIn("not sent", top()[2])

    def test_the_vat_rate_is_printed_as_people_write_it(self):
        from billing.services import pdf
        self.settings(vat_enabled=True, vat_rate=Decimal("16"))
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        inv.refresh_from_db()
        self.assertIn("VAT 16%", [label for label, _, _ in pdf._totals(inv)])


class PaymentTests(BillingCase):
    def setUp(self):
        super().setUp()
        self.inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)

    def test_full_payment_renews_from_the_old_end_once(self):
        mail.outbox = []
        with mock.patch("django.utils.timezone.localdate", return_value=D(2027, 4, 10)):
            pay = payments.record(method=Payment.BANK, amount=25000, reference="FT27001",
                                  invoice=self.inv, by="edwin")
        self.inv.refresh_from_db(using="control")
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.inv.status, Invoice.PAID)
        self.assertEqual((self.lic.starts_on, self.lic.ends_on), (D(2027, 5, 1), D(2028, 4, 30)))
        self.assertTrue(pay.receipt_number.startswith("RCT-"))
        self.assertEqual(mail.outbox[-1].subject, f"Receipt {pay.receipt_number}")
        self.assertFalse(payments.apply_if_paid(self.inv))       # never twice
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.lic.ends_on, D(2028, 4, 30))

    def test_cash_settled_by_hand_renews_and_cannot_be_recorded_twice(self):
        from billing.services import pdf
        with self.assertRaisesRegex(ValueError, "more than"):
            payments.record(method=Payment.CASH, amount=30000, invoice=self.inv,
                            received_by="Edwin", by="edwin", by_hand=True)
        self.assertFalse(Payment.objects.using("control").exists())    # nothing kept
        pay = payments.record(method=Payment.CASH, amount=25000, invoice=self.inv,
                              received_by="Edwin", banked_on=D(2027, 4, 12), by="edwin",
                              by_hand=True)
        self.inv.refresh_from_db(using="control")
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.inv.status, Invoice.PAID)
        self.assertEqual(self.lic.ends_on, D(2028, 4, 30))
        self.assertTrue(pay.receipt_number)
        self.assertEqual((pay.reference, pay.received_by), ("", "Edwin"))
        self.assertTrue(pdf.receipt_pdf(pay).startswith(b"%PDF"))
        # the same cash clicked in again: the invoice has nothing left to pay
        with self.assertRaisesRegex(ValueError, "already paid"):
            payments.record(method=Payment.CASH, amount=25000, invoice=self.inv,
                            received_by="Edwin", by_hand=True)
        self.assertEqual(Payment.objects.using("control").count(), 1)

    def test_cash_and_the_paybill_on_the_invoice(self):
        from billing.services import pdf

        def lines():
            ways = pdf.ways_to_pay(self.inv, BillingSettings.get())
            return " ".join(f"{name}: {note}" for name, _, note in ways)
        self.settings(mpesa_shortcode="123456", mpesa_enabled=False)
        self.assertNotIn("Cash", lines())
        self.assertNotIn("matched to this invoice at once", lines())   # no Daraja: by hand
        self.settings(cash_enabled=True, cash_instructions="At our Nairobi office",
                      mpesa_enabled=True)
        self.assertIn("Cash: At our Nairobi office Keep the receipt", lines())
        self.assertIn("matched to this invoice at once", lines())

    def test_part_payment_leaves_the_balance_due(self):
        payments.record(method=Payment.BANK, amount=10000, reference="FT1", invoice=self.inv)
        self.inv.refresh_from_db(using="control")
        self.assertEqual((self.inv.status, self.inv.balance),
                         (Invoice.PART_PAID, Decimal("15000.00")))
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.lic.ends_on, D(2027, 4, 30))

    def test_paybill_payment_matched_by_the_account_number_and_counted_once(self):
        body = {"TransactionType": "Pay Bill", "TransID": "SAB12CD34", "TransTime": "20270410101500",
                "TransAmount": "25000.00", "BusinessShortCode": "123456",
                "BillRefNumber": "inv-2027-0001 ", "MSISDN": "254712345678",
                "FirstName": "JANE", "LastName": "DOE"}
        self.assertEqual(mpesa.confirm(body)["ResultCode"], 0)
        self.assertEqual(mpesa.confirm(body)["ResultCode"], 0)           # Safaricom retries
        self.assertEqual(Payment.objects.using("control").count(), 1)
        self.inv.refresh_from_db(using="control")
        self.assertEqual(self.inv.status, Invoice.PAID)
        # the same payment also arriving as a prompt result is not counted again
        PaymentPrompt.objects.using("control").create(
            invoice=self.inv, phone="254712345678", amount=25000, checkout_request_id="ws_1")
        mpesa.prompt_result({"Body": {"stkCallback": {
            "CheckoutRequestID": "ws_1", "ResultCode": 0, "ResultDesc": "ok",
            "CallbackMetadata": {"Item": [{"Name": "Amount", "Value": 25000},
                                          {"Name": "MpesaReceiptNumber", "Value": "SAB12CD34"},
                                          {"Name": "PhoneNumber", "Value": 254712345678}]}}}})
        self.assertEqual(Payment.objects.using("control").count(), 1)

    def test_the_database_keeps_one_row_per_mpesa_code_whichever_callback(self):
        from django.db import IntegrityError, transaction
        Payment.objects.using("control").create(
            method=Payment.MPESA_PAYBILL, amount=100, reference="SXY1", received_at=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic(using="control"):
            Payment.objects.using("control").create(
                method=Payment.MPESA_PROMPT, amount=100, reference="sxy1",
                received_at=timezone.now())
        # a bank reference that happens to match is another payment
        Payment.objects.using("control").create(
            method=Payment.BANK, amount=100, reference="SXY1", received_at=timezone.now())
        Payment.objects.using("control").create(        # no reference: no limit
            method=Payment.OTHER, amount=1, received_at=timezone.now())
        Payment.objects.using("control").create(
            method=Payment.OTHER, amount=1, received_at=timezone.now())

    def test_a_retry_finishes_a_renewal_that_failed_after_the_payment(self):
        real = licensing.renew
        with mock.patch.object(licensing, "renew", side_effect=RuntimeError("db gone")):
            with self.assertRaises(RuntimeError):
                payments.record(method=Payment.MPESA_PAYBILL, amount=25000,
                                reference="SAB99", invoice=self.inv)
        self.inv.refresh_from_db(using="control")
        self.assertEqual((self.inv.status, self.inv.applied_at), (Invoice.PAID, None))
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.lic.ends_on, D(2027, 4, 30))      # not renewed yet
        with mock.patch.object(licensing, "renew", side_effect=real):
            pay = payments.record(method=Payment.MPESA_PROMPT, amount=25000,
                                  reference="SAB99", invoice=self.inv)
        self.assertEqual(Payment.objects.using("control").count(), 1)
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.lic.ends_on, D(2028, 4, 30))
        pay.refresh_from_db(using="control")
        self.assertTrue(pay.receipt_number)

    def test_the_daily_run_finishes_a_paid_but_unapplied_renewal(self):
        with mock.patch.object(licensing, "renew", side_effect=RuntimeError("db gone")):
            with self.assertRaises(RuntimeError):
                payments.record(method=Payment.BANK, amount=25000, reference="FT9",
                                invoice=self.inv)
        s = reminders.run(today=D(2027, 4, 20))
        self.assertEqual(s["applied"], 1)
        self.lic.refresh_from_db(using="control")
        self.assertEqual(self.lic.ends_on, D(2028, 4, 30))
        self.assertTrue(Payment.objects.using("control").get().receipt_number)

    def test_an_unknown_account_number_is_kept_for_staff(self):
        self.assertEqual(mpesa.validate({"BillRefNumber": "NOPE"})["ResultCode"], "C2B00012")
        self.assertEqual(mpesa.validate({"BillRefNumber": "INV20270001"})["ResultCode"], 0)
        mpesa.confirm({"TransID": "X1", "TransAmount": "500", "BillRefNumber": "NOPE",
                       "TransTime": "20270410101500"})
        pay = payments.unmatched().get()
        payments.allocate(pay, self.inv, by="edwin")
        self.inv.refresh_from_db(using="control")
        self.assertEqual(self.inv.amount_paid, Decimal("500.00"))

    def test_payment_prompt(self):
        s = self.settings(mpesa_enabled=True, mpesa_passkey="pk")
        with mock.patch.object(mpesa, "_post", return_value=(200, {
                "ResponseCode": "0", "MerchantRequestID": "m1",
                "CheckoutRequestID": "ws_9"})) as post:
            rec = mpesa.prompt(self.inv, "0712 345 678", by="t", settings=s)
        path, sent = post.call_args.args[1], post.call_args.args[2]
        self.assertEqual(path, "/mpesa/stkpush/v1/processrequest")
        self.assertEqual(sent["PhoneNumber"], "254712345678")
        self.assertEqual(sent["AccountReference"], "INV20270001")
        self.assertEqual(sent["Amount"], 25000)
        self.assertEqual(base64.b64decode(sent["Password"]).decode(),
                         "123456pk" + sent["Timestamp"])
        self.assertEqual(sent["CallBackURL"],
                         "https://billing.example.org/platform/pay/secret-token/prompt/")
        self.assertNotIn("mpesa", sent["CallBackURL"])
        mpesa.prompt_result({"Body": {"stkCallback": {
            "CheckoutRequestID": "ws_9", "ResultCode": 1032, "ResultDesc": "Cancelled"}}})
        rec.refresh_from_db(using="control")
        self.assertEqual(rec.status, PaymentPrompt.FAILED)
        with mock.patch.object(mpesa, "_post", return_value=(400, {"errorMessage": "Bad"})):
            with self.assertRaises(mpesa.MpesaError):
                mpesa.prompt(self.inv, "0712345678", settings=s)


    def test_a_long_reference_still_matches_when_the_paybill_notice_comes_first(self):
        s = self.settings(mpesa_enabled=True, mpesa_passkey="pk", invoice_prefix="TREASURY")
        lic2 = self.lic
        invoices.void(self.inv, "test")                 # start again with the long prefix
        lic2.ends_on = D(2028, 4, 30)
        lic2.save(using="control")
        inv = invoices.raise_renewal(lic2, today=D(2028, 3, 31), send=False)
        self.assertEqual(inv.payment_reference, "TREASURY20280001")
        with mock.patch.object(mpesa, "_post", return_value=(200, {
                "ResponseCode": "0", "CheckoutRequestID": "ws_long"})) as post:
            mpesa.prompt(inv, "0712 345 678", settings=s)
        ref = post.call_args.args[2]["AccountReference"]
        self.assertEqual(ref, "SURY20280001")
        self.assertEqual(payments.find_invoice(ref), inv)
        # the paybill confirmation arrives first, carrying the short reference
        mpesa.confirm({"TransactionType": "Pay Bill", "TransID": "SLONG1",
                       "TransTime": "20280410101500", "TransAmount": str(inv.total),
                       "BusinessShortCode": "123456", "BillRefNumber": ref,
                       "MSISDN": "254712345678"})
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.status, Invoice.PAID)
        self.assertEqual(Payment.objects.using("control").count(), 1)

    def test_a_second_arrival_matches_a_payment_the_first_could_not(self):
        pay = payments.record(method=Payment.MPESA_PAYBILL, amount=25000,
                              reference="SNOMATCH", account_text="nothing-like-it")
        self.assertIsNone(pay.invoice_id)
        again = payments.record(method=Payment.MPESA_PROMPT, amount=25000,
                                reference="SNOMATCH", invoice=self.inv)
        self.assertEqual(again.pk, pay.pk)
        self.assertEqual(again.invoice_id, self.inv.pk)
        self.inv.refresh_from_db(using="control")
        self.assertEqual(self.inv.status, Invoice.PAID)

    def test_a_payment_is_never_matched_twice(self):
        pay = payments.record(method=Payment.BANK, amount=10000, reference="FT-X",
                              account_text="unknown")
        stale = Payment.objects.using("control").get(pk=pay.pk)   # a second open page
        payments.allocate(pay, self.inv, by="edwin")
        with self.assertRaises(ValueError):
            payments.allocate(stale, self.inv, by="mary")
        self.inv.refresh_from_db(using="control")
        self.assertEqual(self.inv.amount_paid, Decimal("10000.00"))


class ReminderTests(BillingCase):
    def test_the_schedule_raises_the_invoice_then_chases_it(self):
        mail.outbox = []
        reminders.run(today=D(2027, 3, 30))               # 31 days out: nothing
        self.assertEqual(Invoice.objects.using("control").count(), 0)
        s = reminders.run(today=D(2027, 3, 31))           # 30 days: invoice
        self.assertEqual(s["invoices"], 1)
        reminders.run(today=D(2027, 4, 16))               # 14 days: first reminder
        reminders.run(today=D(2027, 4, 16))               # same day again: nothing new
        logs = ReminderLog.objects.using("control").filter(day=-14)
        self.assertEqual(logs.count(), 1)
        self.assertIn("ends on 30 Apr 2027, in 14 days", mail.outbox[-1].body)
        self.assertIn("Invoice INV-2027-0001", mail.outbox[-1].body)
        # the way to pay is listed once, not in the sentence as well
        self.assertIn("M-Pesa Pay Bill: Business number 123456", mail.outbox[-1].body)
        self.assertNotIn("Pay by M-Pesa Pay Bill", mail.outbox[-1].body)

    def test_a_missed_day_sends_only_the_latest_reminder(self):
        mail.outbox = []
        reminders.run(today=D(2027, 4, 25))               # -5: the -7 reminder is due
        days = set(ReminderLog.objects.using("control").values_list("day", flat=True))
        self.assertEqual(days, {-7})
        # worded for the day it goes, not the day it was due
        self.assertIn("ends on 30 Apr 2027, in 5 days", mail.outbox[-1].body)

    def test_the_suspended_notice_is_sent_whatever_the_schedule(self):
        from tenants.models import ChurchDomain
        ChurchDomain.objects.using("control").create(church=self.church, host="grace.example.org",
                                                     is_primary=True)
        info = licensing.info_from_licence(self.lic)
        first = info.readonly_until_day + 1
        self.assertNotIn(first, BillingSettings.get().schedule())
        mail.outbox = []
        # the run on the first day of suspension was missed; three days later
        reminders.run(today=D(2027, 4, 30) + dt.timedelta(days=first + 3))
        log = ReminderLog.objects.using("control").get(day=first, channel="email")
        self.assertIn("suspended", log.subject)
        self.assertIn("https://grace.example.org/backup/data-export/", mail.outbox[-1].body)
        reminders.run(today=D(2027, 4, 30) + dt.timedelta(days=first + 4))
        self.assertEqual(ReminderLog.objects.using("control").filter(day=first).count(), 1)

    def test_a_dry_run_changes_nothing(self):
        from billing.models import NumberSequence
        mail.outbox = []
        with mock.patch("django.utils.timezone.localdate", return_value=D(2027, 4, 16)):
            out = io.StringIO()
            call_command("billing", "daily", "--dry-run", stdout=out)
            self.assertIn("1 invoice(s) would be raised, 1 reminder(s) would be sent",
                          out.getvalue())
            self.assertFalse(Invoice.objects.using("control").exists())
            self.assertFalse(NumberSequence.objects.using("control").exists())
            self.assertFalse(ReminderLog.objects.using("control").exists())
            self.assertEqual(mail.outbox, [])
            call_command("billing", "daily", stdout=io.StringIO())
        inv = Invoice.objects.using("control").get()
        self.assertEqual(inv.number, "INV-2027-0001")
        self.assertIsNotNone(inv.sent_at)
        self.assertTrue(any(m.subject == "Invoice INV-2027-0001" for m in mail.outbox))

    def test_after_the_end_the_messages_follow_the_state(self):
        info = licensing.info_from_licence(self.lic)
        s = BillingSettings.get()
        self.assertIn("becomes read-only", reminders.message(info, 7, None, s)[1])
        self.assertIn("is read-only", reminders.message(info, 30, None, s)[1])
        self.assertIn("suspended", reminders.message(info, 91, None, s)[1])
        from tenants.models import ChurchDomain
        ChurchDomain.objects.using("control").create(church=self.church, host="grace.example.org",
                                                     is_primary=True)
        self.assertIn("https://grace.example.org/backup/data-export/",
                      reminders.message(info, 91, None, s, self.church)[1])

    def test_paused_paid_and_training_churches_get_nothing(self):
        b = ChurchBilling.for_church(self.church)
        b.reminders_paused_until = D(2027, 5, 1)
        b.save(using="control")
        reminders.run(today=D(2027, 4, 16))
        self.assertFalse(ReminderLog.objects.using("control").exists())
        b.reminders_paused_until = None
        b.save(using="control")
        inv = invoices.open_renewal(self.lic)
        payments.record(method=Payment.BANK, amount=inv.total, reference="FT5", invoice=inv)
        reminders.run(today=D(2027, 4, 23))
        self.assertFalse(ReminderLog.objects.using("control").exists())

    def test_the_income_report_covers_whole_calendar_months(self):
        rows = reports.income_by_month(months=12, today=D(2027, 3, 1))
        self.assertEqual((len(rows), rows[0]["month"], rows[-1]["month"]),
                         (12, "2026-04", "2027-03"))
        rows = reports.income_by_month(months=3, today=D(2027, 1, 31))
        self.assertEqual([r["month"] for r in rows], ["2026-11", "2026-12", "2027-01"])

    def test_daily_command_and_report(self):
        out = io.StringIO()
        call_command("billing", "daily", "--dry-run", stdout=out)
        self.assertIn("reminder(s) would be sent", out.getvalue())
        invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        data = reports.workbook(today=D(2027, 4, 1))
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data))
        self.assertIn("Outstanding", wb.sheetnames)
        self.assertEqual(wb["Outstanding"]["A2"].value, "INV-2027-0001")


class SettingsCommandTests(BillingCase):
    def test_prices_and_vat_are_editable(self):
        call_command("billing", "settings", "--vat", "on", "--vat-rate", "16",
                     "--prices-include-vat", "yes", "--module-price", "assets:annual:4000",
                     "--extra-staff", "monthly:250", "--reminder-days=-10,-3,0,5",
                     stdout=io.StringIO())
        s = BillingSettings.get()
        self.assertTrue(s.vat_enabled and s.prices_include_vat)
        self.assertEqual(s.module_price("assets", "annual"), Decimal("4000"))
        self.assertEqual(s.extra_staff_monthly, Decimal("250"))
        self.assertEqual(s.schedule(), [-10, -3, 0, 5])


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=["billing.example.org"])
class BillingWebTests(TransactionTestCase):
    """The church's Billing tab and the platform's payment callbacks."""

    databases = {"default", "control"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="billing-")
        conn = connections["default"]
        conn.ensure_connection()
        cls.path = os.path.join(cls.tmp, "grace.sqlite3")
        dest = sqlite3.connect(cls.path)
        conn.connection.backup(dest)
        dest.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    @classmethod
    def _fixture_setup(cls):
        with context.home_database():
            super()._fixture_setup()

    def _fixture_teardown(self):
        with context.home_database():
            super()._fixture_teardown()

    def setUp(self):
        lookup.clear()
        licensing.clear()
        self.addCleanup(lookup.clear)
        self.addCleanup(licensing.clear)
        for model in (ReminderLog, PaymentPrompt, Payment, CreditNote, Invoice, ChurchBilling):
            model.objects.using("control").all().delete()
        Licence.objects.using("control").all().delete()
        Plan.objects.using("control").all().delete()
        Church.objects.using("control").filter(code__in=("grace", "other")).delete()
        self.church = Church.objects.using("control").create(
            code="grace", name="Grace", db_name=self.path)
        ChurchDomain.objects.using("control").create(church=self.church, host="grace.test")
        self.other = Church.objects.using("control").create(
            code="other", name="Other", db_name=self.path + ".other")
        plan = Plan.objects.using("control").create(
            code="standard", name="Standard", modules=["budget"],
            annual_price=Decimal("25000"))
        today = timezone.localdate()
        self.lic = Licence.objects.using("control").create(
            church=self.church, plan=plan, modules=["budget"], term=Licence.ANNUAL,
            starts_on=today - dt.timedelta(days=345), ends_on=today + dt.timedelta(days=20),
            price=Decimal("25000"))
        s = BillingSettings.get()
        s.mpesa_enabled, s.mpesa_shortcode, s.callback_token = True, "123456", "tok"
        s.public_base_url = "https://billing.example.org"
        s.save(using="control")
        with context.use(self.church):
            User.objects.filter(username="t").delete()
            t = User.objects.create_user("t", password="x", is_superuser=True,
                                         email="t@church.example")
            self.client_ = Client(HTTP_HOST="grace.test")
            self.client_.force_login(t)
        self.inv = invoices.raise_renewal(self.lic)

    def test_the_billing_tab_once_part_and_all_of_it_is_paid(self):
        payments.record(method="bank", amount=Decimal("10000"),
                        reference="FT1", invoice=self.inv)
        r = self.client_.get("/settings/plan/")
        self.assertContains(r, "Left to pay of 25,000")
        self.assertEqual(r.context["due"]["left"], "15,000")
        payments.record(method="bank", amount=Decimal("15000"),
                        reference="FT2", invoice=self.inv)
        licensing.clear()
        r = self.client_.get("/settings/plan/")
        self.assertContains(r, "Nothing to pay")
        self.assertContains(r, "Last payment")
        self.assertContains(r, "The next invoice comes by email on")
        self.assertNotContains(r, "Pay now with M-Pesa")
        # a plan in another currency doesn't change what was paid
        type(self.lic).objects.using("control").filter(pk=self.lic.pk).update(currency="USD")
        licensing.clear()
        r = self.client_.get("/settings/plan/")
        self.assertEqual(r.context["licence"].currency, "USD")
        self.assertContains(r, "<b>KES 15,000</b>")

    def test_the_billing_tab_lists_invoices_and_offers_pay_now(self):
        r = self.client_.get("/settings/plan/")
        self.assertContains(r, self.inv.number)
        self.assertContains(r, "Pay now with M-Pesa")
        self.assertContains(r, f"Invoice {self.inv.number} is ready")       # the banner
        self.assertContains(r, 'class="card plan-due" id="planDue"')
        self.assertEqual(r.context["due"]["left"], "25,000")
        self.assertEqual(r.context["more_due"], 0)
        r = self.client_.get(f"/settings/plan/invoices/{self.inv.pk}/pdf/")
        self.assertEqual(r["Content-Type"], "application/pdf")
        # another church's invoice is not found
        theirs = invoices.create(self.other, [pricing.Line("other", "x", Decimal("10"))])
        invoices.issue(theirs, send=False)
        self.assertEqual(
            self.client_.get(f"/settings/plan/invoices/{theirs.pk}/pdf/").status_code, 404)
        with mock.patch.object(mpesa, "_post", return_value=(200, {
                "ResponseCode": "0", "CheckoutRequestID": "ws_web"})):
            r = self.client_.post(f"/settings/plan/invoices/{self.inv.pk}/pay/",
                                  {"phone": "0712345678"}, follow=True)
        self.assertContains(r, "payment prompt")
        self.assertTrue(PaymentPrompt.objects.using("control").filter(
            checkout_request_id="ws_web").exists())

    def test_paybill_callback_on_the_platform_address(self):
        c = Client(HTTP_HOST="billing.example.org")
        body = json.dumps({"TransID": "QWE123", "TransAmount": str(self.inv.total),
                           "BillRefNumber": self.inv.payment_reference,
                           "TransTime": "20270410101500", "MSISDN": "254712345678"})
        r = c.post("/platform/pay/wrong/confirm/", body, content_type="application/json")
        self.assertEqual(r.status_code, 404)
        r = c.post("/platform/pay/tok/confirm/", body, content_type="application/json")
        self.assertEqual(r.json()["ResultCode"], 0)
        self.inv.refresh_from_db(using="control")
        self.assertEqual(self.inv.status, Invoice.PAID)
        licensing.clear()
        self.assertEqual(licensing.for_church(self.church).state(), licensing.ACTIVE)
        # church pages are not served on the platform address
        self.assertEqual(c.get("/settings/plan/").status_code, 404)
        self.assertEqual(c.get("/healthz/").status_code, 200)
