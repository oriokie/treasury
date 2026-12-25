"""The bulk expense actions must enforce the same audit trail as single actions."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.roles import TREASURER
from departments.models import Department
from ledger.models import JournalEntry
from ledger.services import posting


class BulkExpenseWorkflowAuditTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.tr = User.objects.create_user("bulk_audit", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.other = User.objects.create_user("original_approver")
        self.client.force_login(self.tr)
        self.fund = Department.objects.create(name="Equipment", fund_type="LOCAL")

    def _expense(self, status):
        return Expense.objects.create(date=dt.date.today(), department=self.fund,
                                      description="Expense", amount=Decimal("100"),
                                      status=status, recorded_by=self.tr,
                                      approved_by=self.other if status != Expense.Status.PENDING else None)

    def test_bulk_delete_cannot_erase_posted_expenses(self):
        pending = self._expense(Expense.Status.PENDING)
        approved = self._expense(Expense.Status.APPROVED)
        paid = self._expense(Expense.Status.PAID)
        self.client.post(reverse("expense_bulk"), {"action": "delete", "ids": [pending.pk, approved.pk, paid.pk]})
        self.assertFalse(Expense.objects.filter(pk=pending.pk).exists())
        self.assertEqual(Expense.objects.filter(pk__in=[approved.pk, paid.pk]).count(), 2)
        self.assertEqual(JournalEntry.objects.filter(source_type="expense", source_id__in=[approved.pk, paid.pk]).count(), 2)

    def test_bulk_rejection_does_not_replace_approval_actor(self):
        approved = self._expense(Expense.Status.APPROVED)
        self.client.post(reverse("expense_bulk"), {"action": "reject", "ids": [approved.pk]})
        approved.refresh_from_db()
        self.assertEqual(approved.status, Expense.Status.REJECTED)
        self.assertEqual(approved.approved_by_id, self.other.pk)
        self.assertEqual(approved.rejected_by_id, self.tr.pk)
