"""Billing actions must re-check the authoritative row before mutating it.

Two objects from independent requests reproduce the stale snapshots without
relying on thread scheduling or a particular database engine.
"""
from decimal import Decimal
from unittest import mock

from django.core import mail

from billing.models import Invoice, Payment
from billing.services import invoices, payments, pricing
from billing.tests import BillingCase, D


class BillingWorkflowAuditTests(BillingCase):
    def test_stale_draft_cannot_renumber_issued_invoice(self):
        draft = invoices.create(self.church, [pricing.Line("other", "Service", Decimal("100"))])
        stale = Invoice.objects.using("control").get(pk=draft.pk)
        issued = invoices.issue(draft, today=D(2027, 1, 1), send=False)
        original_number, original_ref = issued.number, issued.payment_reference
        with self.assertRaisesRegex(ValueError, "already been issued"):
            invoices.issue(stale, today=D(2027, 1, 2), send=False)
        issued.refresh_from_db(using="control")
        self.assertEqual((issued.number, issued.payment_reference), (original_number, original_ref))
        self.assertEqual(issued.issue_date, D(2027, 1, 1))

    def test_stale_credit_cannot_over_credit_invoice(self):
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        stale = Invoice.objects.using("control").get(pk=inv.pk)
        invoices.credit(inv, Decimal("20000"), "Adjustment")
        with self.assertRaisesRegex(ValueError, "cannot be more"):
            invoices.credit(stale, Decimal("10000"), "Second adjustment")
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.amount_credited, Decimal("20000"))
        self.assertEqual(inv.credit_notes.count(), 1)

    def test_stale_credit_cannot_credit_void_invoice(self):
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        stale = Invoice.objects.using("control").get(pk=inv.pk)
        invoices.void(inv, "Incorrect term")
        with self.assertRaisesRegex(ValueError, "is void"):
            invoices.credit(stale, Decimal("100"), "Second adjustment")
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.credit_notes.count(), 1)
        self.assertEqual(inv.amount_credited, inv.total)

    def test_void_is_atomic_with_credit_note(self):
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        real_save = Invoice.save

        def fail_final_save(model, *args, **kwargs):
            if model.void_reason:
                raise RuntimeError("database failure during void")
            return real_save(model, *args, **kwargs)

        with mock.patch.object(Invoice, "save", fail_final_save):
            with self.assertRaisesRegex(RuntimeError, "during void"):
                invoices.void(inv, "Incorrect term")
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.status, Invoice.SENT)
        self.assertEqual(inv.amount_credited, Decimal("0"))
        self.assertFalse(inv.credit_notes.exists())

    def test_retry_keeps_receipt_number_and_does_not_email_twice(self):
        inv = invoices.raise_renewal(self.lic, today=D(2027, 3, 31), send=False)
        # Simulate a payment committed before either callback finished it.
        real_finish = payments.finish
        with mock.patch.object(payments, "finish", side_effect=lambda p: p):
            pay = payments.record(method=Payment.BANK, amount=100, reference="FT4", invoice=inv)
        stale = Payment.objects.using("control").get(pk=pay.pk)
        mail.outbox = []
        real_finish(pay)
        number = pay.receipt_number
        real_finish(stale)
        stale.refresh_from_db(using="control")
        self.assertEqual(stale.receipt_number, number)
        self.assertEqual(len(mail.outbox), 1)
