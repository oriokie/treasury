from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cashbook.models import Expense, FundTransfer
from core.models import PeriodLock
from departments.models import Department, DepartmentStatusLog, expense_departments
from giving.models import Transaction
from giving.test_atomicity import _tr
from reports.services.balances import fund_balance


class BulkCollectionTests(TestCase):
    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        self.url = reverse("department_bulk_consolidate")
        self.day = timezone.localdate()
        self.p = Department.objects.create(name="Music", children_in_expenses=True)
        self.q = Department.objects.create(name="Camp")
        self.a = self.child("Group A", self.p)
        self.b = self.child("Group B", self.q)

    def child(self, name, parent, **flags):
        return Department.objects.create(name=name, parent=parent, **{
            "collection_only": True, "opening_balance": Decimal("123.45"), **flags})

    def test_only_active_collection_funds_transfer_once(self):
        self.child("Negative", self.p, opening_balance=-10)
        self.child("Closed", self.q, status="CLOSED")
        self.child("Ordinary", self.q, collection_only=False)
        self.child("Spending", self.p, collection_only=False)
        self.child("Restricted", Department.objects.create(name="Tithe", fund_type="TRUST"))
        today_receipt = Transaction.objects.create(date=self.day, amount=45, channel="CASH",
            department=self.a, allocation_status="MANUAL")
        Transaction.objects.create(date=self.day + timedelta(days=1), amount=500, channel="CASH",
            department=self.a, allocation_status="MANUAL")
        self.assertContains(self.client.get(reverse("department_list")), "Bulk consolidate")
        page = self.client.get(self.url)
        self.assertEqual(page.context["total"], Decimal("291.90"))
        self.assertEqual({r["child"] for r in page.context["rows"]}, {self.a, self.b})
        data = {"choice": [r["choice"] for r in page.context["rows"]]}
        self.client.post(self.url, data)
        self.client.post(self.url, data)
        self.assertEqual(FundTransfer.objects.count(), 2)
        self.assertEqual(DepartmentStatusLog.objects.count(), 2)
        self.assertEqual(fund_balance(self.a, self.day), 0)
        self.assertEqual(fund_balance(self.p), Decimal("168.45"))
        self.assertEqual(fund_balance(self.q), Decimal("123.45"))
        self.assertFalse(Expense.objects.exists())
        today_receipt.refresh_from_db()
        self.assertEqual(today_receipt.department, self.a)

    def test_stale_batch_and_period_lock_move_nothing(self):
        data = {"choice": [r["choice"] for r in self.client.get(self.url).context["rows"]]}
        self.a.opening_balance = Decimal("124.50")
        self.a.save()
        self.client.post(self.url, data)
        self.assertFalse(FundTransfer.objects.exists())
        page = self.client.get(self.url)
        PeriodLock.objects.create(year=self.day.year, month=self.day.month, locked_by=self.user)
        self.client.post(self.url, {"choice": [page.context["rows"][0]["choice"]]})
        self.assertFalse(FundTransfer.objects.exists())

    def test_expense_picker_and_direct_post_reject_collection_only(self):
        self.assertNotIn(self.a, expense_departments())
        debit = Transaction.objects.create(date=self.day, amount=25, channel="BANK",
            direction="DEBIT", allocation_status="REVIEW")
        self.assertNotContains(self.client.get(reverse("debit_queue")), self.a.name)
        for kind in ("expense", "bank_charge"):
            self.client.post(reverse("debit_resolve", args=[debit.pk]),
                             {"kind": kind, "department": self.a.pk})
        self.assertFalse(Expense.objects.exists())
