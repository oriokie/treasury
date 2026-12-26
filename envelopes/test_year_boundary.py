"""A January receipt is not authority to alter December's bank book."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from core.models import PeriodLock
from departments.models import Department
from envelopes.models import Envelope, EnvelopeLine
from giving.models import Transaction
from reports.registry_test_utils import make_treasurer


class CrossYearEnvelopeTests(TestCase):
    def setUp(self):
        self.user = make_treasurer()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Building", fund_type="LOCAL")
        self.payment = Transaction.objects.create(
            date=dt.date(2026, 12, 31), channel="BANK", amount=Decimal("120.05"),
            direction="CREDIT", department=self.fund, confirmed=True,
            processed_via_envelope=True, allocation_status="MANUAL")
        self.env = Envelope.objects.create(
            date=dt.date(2027, 1, 2), receipt_no="B103", contributor_name="Visitor",
            channel="BANK", bank_transaction=self.payment, recorded_by=self.user)
        EnvelopeLine.objects.create(envelope=self.env, department=self.fund,
                                    amount=self.payment.amount, transaction=self.payment)

    def lock(self):
        PeriodLock.objects.create(year=2026, month=12, locked_by=self.user)

    def test_receipt_reassignment_does_not_move_a_bank_deposit(self):
        self.client.post(reverse("envelope_reassign", args=[self.env.pk]),
                         {"sabbath": "2027-01-09"})
        self.env.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.env.date, dt.date(2027, 1, 9))
        self.assertEqual(self.payment.date, dt.date(2026, 12, 31))

    def test_single_and_batch_commands_respect_linked_lock(self):
        self.lock()
        for command in ("envelope_delete", "envelope_reverse", "envelope_reassign",
                        "envelope_bulk_reassign"):
            args = [] if command in ("envelope_reverse", "envelope_bulk_reassign") else [self.env.pk]
            self.client.post(reverse(command, args=args), {"date": "2027-01-02",
                             "ids": [self.env.pk], "sabbath": "2027-01-09"})
            self.env.refresh_from_db()
            self.payment.refresh_from_db()
            self.assertEqual(self.env.date, dt.date(2027, 1, 2))
            self.assertTrue(self.payment.processed_via_envelope)
            self.assertEqual(self.payment.date, dt.date(2026, 12, 31))

    def test_reverse_and_split_check_the_original_posting(self):
        self.lock()
        with self.assertRaisesRegex(ValueError, "locked"):
            self.payment.reverse(self.user)
        with self.assertRaisesRegex(ValueError, "locked"):
            self.payment.split_into([(self.fund, "120.05", None)], allow_single=True)
        self.assertEqual(Transaction.objects.count(), 1)

    def test_partial_envelope_reversal_rolls_back(self):
        other = Transaction.objects.create(date=self.env.date, channel="ENVELOPE",
                                           department=self.fund, amount=Decimal("75"))
        EnvelopeLine.objects.create(envelope=self.env, transaction=other,
                                    amount=other.amount, department=self.fund)
        self.lock()
        self.client.post(reverse("transaction_reverse", args=[other.pk]))
        self.assertEqual(Transaction.objects.count(), 2)
        self.assertFalse(Transaction.objects.filter(is_reversed=True).exists())
        self.assertTrue(Envelope.objects.filter(pk=self.env.pk).exists())


class CrossYearBankReceiptTests(TestCase):
    def setUp(self):
        self.user = make_treasurer()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.sabbath = dt.date(2027, 1, 2)
        self.dec = self.credit(dt.date(2026, 12, 31), "1750.60")
        self.jan = self.credit(self.sabbath, "19.99")
        PeriodLock.objects.create(year=2026, month=12, locked_by=self.user)

    def credit(self, day, amount):
        return Transaction.objects.create(
            date=day, service_sabbath=self.sabbath, channel="BANK",
            amount=Decimal(amount), direction="CREDIT", department=self.fund,
            confirmed=True, allocation_status="AUTO")

    def test_neither_manual_nor_system_receipt_can_touch_december(self):
        from departments.models import current_cash_position
        url = reverse("receipt_one_bank", args=[self.dec.pk])
        self.assertEqual(current_cash_position(self.dec.date), Decimal("1750.60"))
        for data in ({"mark_only": "1"}, {"receipt_no": "B301"}):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(url, data).status_code, 302)
                self.dec.refresh_from_db()
                self.assertFalse(self.dec.processed_via_envelope)
                self.assertFalse(self.dec.manual_receipt)
                self.assertEqual(self.dec.department, self.fund)
                self.assertFalse(Envelope.objects.exists())
                self.assertEqual(current_cash_position(self.dec.date), Decimal("1750.60"))

    def test_mixed_sabbath_pull_receipts_only_open_gifts(self):
        from unittest.mock import patch
        with patch("envelopes.views.send_receipt_sms"):
            self.client.post(reverse("envelope_pull_bank"), {"month": "2027-01"})
        self.dec.refresh_from_db()
        self.jan.refresh_from_db()
        self.assertFalse(self.dec.processed_via_envelope)
        self.assertTrue(self.jan.processed_via_envelope)
        self.assertEqual(Envelope.objects.get().total, Decimal("19.99"))
