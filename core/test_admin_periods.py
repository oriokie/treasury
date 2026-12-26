"""Accounting locks also cover direct Django admin forms and change history."""
import datetime as dt
from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.models import PeriodLock
from departments.models import Department
from giving.models import Transaction
from ledger.models import JournalEntry, JournalLine
from ledger.services.posting import _acct, ensure_chart
from statements.models import BankReconciliation, ReconciliationItem


DEC = dt.date(2024, 12, 31)
JAN = dt.date(2025, 1, 1)


class AdminPeriodProtectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser("local-staff", password="x")
        cls.fund = Department.objects.create(name="Ministry")
        cls.gifts = [Transaction.objects.create(
            date=day, channel="CASH", direction="CREDIT", amount=Decimal("80.31"),
            department=cls.fund, allocation_status="MANUAL") for day in (DEC, JAN)]
        cls.expenses = [Expense.objects.create(
            date=day, department=cls.fund, description="Office", amount=Decimal("10.50"),
            status="PAID", recorded_by=cls.user) for day in (DEC, JAN)]
        PeriodLock.objects.create(year=2024, month=12, locked_by=cls.user)

    def setUp(self):
        self.client.force_login(self.user)

    def _url(self, obj, action="change", version=None):
        args = [] if action in ("add", "changelist") else [obj.pk]
        if version:
            args.append(version)
        return reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_{action}", args=args)

    def _post(self, obj, date=JAN, **overrides):
        data = {"date": date.isoformat(), "amount": "39.14", "department": self.fund.pk}
        if isinstance(obj, Transaction):
            data.update(channel="CASH", direction="CREDIT", confirmed="on", allocation_status="MANUAL")
        else:
            data.update(description="Office", category="OTHER", method="CASH",
                        funding_source=Expense.FundingSource.CONTRIBUTION,
                        expenditure_type=Expense.ExpenditureType.RECURRENT,
                        status="PAID", recorded_by=self.user.pk)
        return {**data, **overrides}

    def test_locked_rows_can_be_viewed_but_not_moved_or_deleted(self):
        for obj in (self.gifts[0], self.expenses[0]):
            self.assertEqual(self.client.get(self._url(obj)).status_code, 200)
            self.assertEqual(self.client.get(self._url(obj, "history")).status_code, 200)
            self.assertEqual(self.client.post(self._url(obj), self._post(obj)).status_code, 403)
            self.assertEqual(self.client.post(self._url(obj, "delete"), {"post": "yes"}).status_code, 403)
            obj.refresh_from_db()
            self.assertEqual(obj.date, DEC)

    def test_destination_dates_checked_on_add_and_change_with_open_control(self):
        for obj in (self.gifts[1], self.expenses[1]):
            for action in ("add", "change"):
                r = self.client.post(self._url(obj, action), self._post(obj, date=DEC))
                self.assertContains(r, "This accounting period is locked.")
            self.assertEqual(type(obj).objects.count(), 2)
            obj.refresh_from_db()
            self.assertEqual(obj.date, JAN)
            r = self.client.post(self._url(obj), self._post(obj))
            self.assertEqual(r.status_code, 302)
            obj.refresh_from_db()
            self.assertEqual(obj.amount, Decimal("39.14"))

    def test_secondary_booking_dates_cannot_be_backdated(self):
        for obj, field in [(self.gifts[1], "service_sabbath"), (self.expenses[1], "paid_date")]:
            res = self.client.post(self._url(obj), self._post(obj, **{field: DEC.isoformat()}))
            self.assertContains(res, "This accounting period is locked.")
            obj.refresh_from_db()
            self.assertNotEqual(getattr(obj, field), DEC)

    def test_mixed_bulk_delete_rejects_the_entire_set(self):
        for previous, current in (self.gifts, self.expenses):
            data = {"action": "delete_selected", "_selected_action": [previous.pk, current.pk],
                    "post": "yes"}
            path = self._url(previous, "changelist")
            self.assertEqual(self.client.post(path, data).status_code, 403)
            self.assertEqual(type(previous).objects.count(), 2)
            data["_selected_action"] = [current.pk]
            self.assertEqual(self.client.post(path, data).status_code, 302)
            self.assertEqual(list(type(previous).objects.all()), [previous])

    def test_old_and_current_dates_are_both_checked_during_history_restore(self):
        for previous, current in (self.gifts, self.expenses):
            for obj, new_day in [(previous, JAN), (current, DEC)]:
                version = obj.history.first().history_id
                # Simulate records moved between dates before December was locked.
                type(obj).objects.filter(pk=obj.pk).update(date=new_day)
                path = self._url(obj, "simple_history", version)
                self.assertEqual(self.client.get(path).status_code, 200)
                self.assertEqual(self.client.post(path, self._post(obj)).status_code, 403)
                obj.refresh_from_db()
                self.assertEqual(obj.date, new_day)

    def test_legacy_inline_links_cannot_edit_journals_or_adjustments_independently(self):
        ensure_chart()
        entry = JournalEntry.objects.create(date=DEC, source_type="manual")
        line = JournalLine.objects.create(entry=entry, account=_acct("CASH"), debit=10)
        sheet = BankReconciliation.objects.create(statement_date=DEC, bank_balance=20,
                                                  book_balance=10, created_by=self.user)
        adjustment = ReconciliationItem.objects.create(reconciliation=sheet, amount=10)
        for obj in (entry, line, adjustment):
            self.assertEqual(self.client.get(self._url(obj)).status_code, 200)
            self.assertEqual(self.client.post(self._url(obj), {}).status_code, 403)
            self.assertEqual(self.client.post(self._url(obj, "delete"), {"post": "yes"}).status_code, 403)
        new_line = {"entry": entry.pk, "account": line.account_id, "debit": "20", "credit": "0"}
        self.assertContains(self.client.post(self._url(line, "add"), new_line),
                            "This accounting period is locked.")
        self.assertEqual(entry.lines.count(), 1)

    def test_recheck_after_form_was_validated_aborts_both_save_and_delete(self):
        gift = self.gifts[1]
        request = RequestFactory().post("/")
        request.user = self.user
        ma = admin.site.get_model_admin(Transaction)
        form = ma.get_form(request, gift)(self._post(gift), instance=gift)
        self.assertTrue(form.is_valid(), form.errors)
        PeriodLock.objects.create(year=JAN.year, month=JAN.month, locked_by=self.user)
        with self.assertRaises(PermissionDenied):
            ma.save_model(request, form.save(commit=False), form, change=True)
        with self.assertRaises(PermissionDenied):
            ma.delete_queryset(request, Transaction.objects.filter(pk=gift.pk))
        gift.refresh_from_db()
        self.assertEqual(gift.amount, Decimal("80.31"))
