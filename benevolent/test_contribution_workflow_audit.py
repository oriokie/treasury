"""A scheme's receipt and its contribution index are one financial action."""
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError

from benevolent.models import BenevolentContribution
from benevolent.services import contributions
from benevolent.test_phase4 import EngineFixture, TODAY
from giving.models import Transaction
from ledger.models import JournalEntry
from ledger.services import posting


class ContributionWorkflowAuditTests(EngineFixture):
    def test_failure_indexing_new_receipt_rolls_back_the_money(self):
        posting.ensure_chart()
        before = Transaction.objects.count()
        journal_count = JournalEntry.objects.count()
        with mock.patch.object(BenevolentContribution.objects, "create",
                               side_effect=RuntimeError("index failed")):
            with self.assertRaisesRegex(RuntimeError, "index failed"):
                contributions.record_contribution(self.scheme, date=TODAY, amount=Decimal("100"),
                                                  membership=self.m, user=self.treasurer)
        self.assertEqual(Transaction.objects.count(), before)
        self.assertEqual(JournalEntry.objects.count(), journal_count)

    def test_failure_indexing_existing_receipt_rolls_back_reallocation(self):
        from departments.models import Department
        old_fund = Department.objects.create(name="Other", fund_type="LOCAL")
        txn = self._bank_receipt(amount="200", department=old_fund)
        with mock.patch.object(BenevolentContribution.objects, "create",
                               side_effect=RuntimeError("index failed")):
            with self.assertRaisesRegex(RuntimeError, "index failed"):
                contributions.record_contribution(self.scheme, date=TODAY, amount=txn.amount,
                                                  membership=self.m, existing_transaction=txn,
                                                  user=self.treasurer)
        txn.refresh_from_db()
        self.assertEqual(txn.department_id, old_fund.pk)
        self.assertIsNone(txn.member_id)

    def test_membership_and_different_member_cannot_receive_same_receipt(self):
        with self.assertRaisesRegex(ValidationError, "does not match the membership"):
            contributions.record_contribution(self.scheme, date=TODAY, amount=Decimal("100"),
                                              membership=self.m, member=self.john,
                                              user=self.treasurer)
        self.assertFalse(Transaction.objects.filter(department=self.fund).exists())
