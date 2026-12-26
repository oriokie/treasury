"""A January queue action must not change a closed December statement."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from core.models import PeriodLock
from departments.models import Department, current_cash_position
from giving.models import AllocationRule, Transaction
from reports.registry_test_utils import make_treasurer


class YearEndQueueTests(TestCase):
    end = dt.date(2026, 12, 31)
    sabbath = dt.date(2027, 1, 2)

    def setUp(self):
        self.user = make_treasurer()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Choir", fund_type="LOCAL")
        self.dec = self.transaction(self.end, "110.10")
        self.jan = self.transaction(self.sabbath, "403.40")

    def lock(self):
        PeriodLock.objects.create(year=2026, month=12, locked_by=self.user)

    def transaction(self, day, amount, direction="CREDIT"):
        return Transaction.objects.create(
            channel="BANK", date=day, service_sabbath=self.sabbath,
            direction=direction, confirmed=True, amount=Decimal(amount),
            reference="CHOIR", allocation_status="REVIEW")

    def claim(self, txn):
        return self.client.post(reverse("queue_claim", args=[txn.pk]),
                                {"department": self.fund.pk, "remember_rule": "on"})

    def test_closed_credit_cannot_be_claimed_or_create_rule(self):
        self.lock()
        self.assertEqual(self.claim(self.dec).status_code, 302)
        self.dec.refresh_from_db()
        self.assertEqual(self.dec.allocation_status, "REVIEW")
        self.assertIsNone(self.dec.department_id)
        self.assertFalse(AllocationRule.objects.exists())
        self.assertEqual(current_cash_position(self.end), Decimal("0"))

    def test_learned_rule_only_allocates_open_credits(self):
        other = self.transaction(self.sabbath, "81.12")
        debit = self.transaction(self.sabbath, "21.08", "DEBIT")
        self.lock()
        self.assertEqual(self.claim(self.jan).status_code, 302)
        for txn in [self.dec, debit]:
            txn.refresh_from_db()
            self.assertEqual(txn.allocation_status, "REVIEW")
            self.assertIsNone(txn.department_id)
        self.jan.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.jan.allocation_status, "MANUAL")
        self.assertEqual(other.allocation_status, "LEARNED")
        self.assertEqual(other.department, self.fund)
        self.assertEqual(current_cash_position(self.end), Decimal("0"))
        self.assertEqual(current_cash_position(self.sabbath), Decimal("484.52"))

    def test_fetch_unallocated_skips_closed_credit(self):
        Transaction.objects.update(allocation_status="AUTO")
        self.lock()
        self.client.post(reverse("queue_fetch_unallocated"))
        self.dec.refresh_from_db()
        self.jan.refresh_from_db()
        self.assertEqual(self.dec.allocation_status, "AUTO")
        self.assertEqual(self.jan.allocation_status, "REVIEW")

    def test_service_date_changes_cannot_touch_closed_posting(self):
        Transaction.objects.update(sabbath_confirm_pending=True)
        self.lock()
        self.client.post(reverse("transaction_shift_sabbath", args=[self.dec.pk]),
                         {"dir": "next"})
        self.client.post(reverse("sabbath_queue"), {"action": "move",
                         "sabbath": self.sabbath.isoformat()})
        self.dec.refresh_from_db()
        self.jan.refresh_from_db()
        self.assertTrue(self.dec.sabbath_confirm_pending)
        self.assertEqual(self.dec.service_sabbath, self.sabbath)
        self.assertFalse(self.jan.sabbath_confirm_pending)
        self.assertEqual(self.jan.service_sabbath, dt.date(2027, 1, 9))

    def test_split_cash_delete_and_manual_receipt_protect_closed_siblings(self):
        # Both dates are in the past because manual transaction edits reject
        # dates too far in the future.
        end, jan = dt.date(2025, 12, 31), dt.date(2026, 1, 3)
        parts = []
        for channel, action in [("CASH", "cash_delete"), ("BANK", "transaction_edit")]:
            original = Transaction.objects.create(
                channel=channel, date=end, amount=Decimal("150"), confirmed=True,
                direction="CREDIT", department=self.fund, allocation_status="AUTO")
            sibling = Transaction.objects.create(
                channel=channel, date=jan, amount=Decimal("15"), confirmed=True,
                direction="CREDIT", department=self.fund, allocation_status="AUTO",
                split_of=original)
            parts.append((action, original, sibling))
        PeriodLock.objects.create(year=end.year, month=12, locked_by=self.user)
        self.assertEqual(current_cash_position(end), Decimal("300"))
        for action, original, sibling in parts:
            with self.subTest(action=action):
                response = self.client.post(reverse(action, args=[sibling.pk]), {
                    "date": jan.isoformat(), "amount": "15.00",
                    "channel": sibling.channel, "direction": "CREDIT",
                    "allocation_status": "AUTO", "department": self.fund.pk,
                    "manual_receipt": "on"})
                self.assertEqual(response.status_code, 302)
                original.refresh_from_db()
                sibling.refresh_from_db()
                self.assertFalse(original.manual_receipt)
                self.assertFalse(sibling.manual_receipt)
                self.assertEqual(current_cash_position(end), Decimal("300"))
