from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import PeriodLock
from departments.models import Department
from giving.models import BulkPostingError, NarrationRule, Transaction
from giving.test_atomicity import _tr
from ledger.models import JournalEntry
from ledger.services import posting


class NarrationTests(TestCase):
    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Youth project")
        self.url = reverse("queue_narration")
        self.data = dict(phrase="CAMP group 1", valid_from="2026-06-01",
                         valid_to="2026-06-30", department=self.fund.pk, remember="on")

    def credit(self, **kwargs):
        return Transaction.objects.create(**dict(dict(
            channel="BANK", direction="CREDIT", confirmed=True, date=date(2026, 6, 1),
            raw_narration="PAYBILL camp-group 1 Jane", amount=500,
            allocation_status="REVIEW"), **kwargs))

    def test_review_selected_only_and_future_suggestions(self):
        posting.ensure_chart()
        a = self.credit()
        b = self.credit(date=date(2026, 6, 30), raw_narration="Camp  group / 1 Peter")
        for changes in (dict(date=date(2026, 7, 1)), dict(date=date(2026, 5, 31)),
                        dict(raw_narration="Camp group 10"), dict(is_banking=True),
                        dict(manual_receipt=True), dict(excluded_from_income=True),
                        dict(is_reversed=True), dict(direction="DEBIT"), dict(confirmed=False)):
            self.credit(**changes)
        page = self.client.post(self.url, self.data)
        self.assertEqual([t.pk for t in page.context["rows"]], [a.pk, b.pk])
        self.assertFalse(NarrationRule.objects.exists())
        choice = page.context["rows"][0].choice
        self.assertRedirects(self.client.post(self.url, dict(
            self.data, action="apply", choice=[choice])), reverse("queue"))
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.department, self.fund)
        self.assertEqual(a.history.first().history_user, self.user)
        self.assertTrue(JournalEntry.objects.filter(source_type="transaction", source_id=a.pk).exists())
        self.assertEqual(b.allocation_status, "REVIEW")
        rule = NarrationRule.objects.get()
        self.assertContains(self.client.get(reverse("queue")), "Review matches → Youth project", count=1)
        self.assertEqual(self.client.get(self.url, {"rule": rule.pk}).context["rows"], [b])
        self.client.post(self.url, {"action": "archive", "rule": rule.pk})
        self.assertNotContains(self.client.get(reverse("queue")), "Review matches → Youth project")

    def test_new_fund_and_posting_are_atomic(self):
        self.credit()
        self.credit()
        data = dict(self.data, department="", new_name="Camp class", parent=self.fund.pk)
        rows = self.client.post(self.url, data).context["rows"]
        confirm = dict(data, action="apply", choice=[r.choice for r in rows])
        with patch.object(Transaction, "bulk_save_changed", side_effect=BulkPostingError):
            self.client.post(self.url, confirm)
        self.assertFalse(Department.objects.filter(name="Camp class").exists())
        self.assertFalse(NarrationRule.objects.exists())
        self.client.post(self.url, confirm)
        fund = Department.objects.get(name="Camp class")
        self.assertTrue(fund.collection_only)
        self.assertFalse(fund.show_in_expenses)
        self.assertEqual(Transaction.objects.filter(department=fund).count(), 2)

    def test_stale_selection_and_locked_dates(self):
        t = self.credit()
        choice = self.client.post(self.url, self.data).context["rows"][0].choice
        confirm = dict(self.data, action="apply", choice=[choice])
        self.client.post(self.url, dict(confirm, phrase="Jane"))
        self.client.post(self.url, dict(confirm, choice=["invalid"]))
        Transaction.objects.filter(pk=t.pk).update(amount=900)
        self.client.post(self.url, confirm)
        choice = self.client.post(self.url, self.data).context["rows"][0].choice
        PeriodLock.objects.create(year=2026, month=6, locked_by=self.user)
        self.client.post(self.url, dict(confirm, choice=[choice]))
        t.refresh_from_db()
        self.assertEqual(t.allocation_status, "REVIEW")
        self.assertFalse(NarrationRule.objects.exists())

    def test_invalid_period_and_creation_permissions(self):
        user = User.objects.create_user("narration-assistant")
        user.groups.add(Group.objects.get_or_create(name="Assistant")[0])
        self.client.force_login(user)
        self.assertNotContains(self.client.get(self.url), "New collection fund name")
        bad = self.client.post(self.url, dict(self.data, valid_to="2026-05-01"))
        self.assertContains(bad, "on or after")
        forged = self.client.post(self.url, dict(self.data, department="", new_name="Test"))
        self.assertFalse(forged.context["form"].is_valid())

    def test_quick_allocate_only_confirms_successes_and_handles_rollback(self):
        a, b = self.credit(), self.credit(date=date(2026, 7, 1))
        PeriodLock.objects.create(year=2026, month=7, locked_by=self.user)
        url = reverse("queue_bulk_allocate")
        data = {"txn": [a.pk, b.pk], "department": self.fund.pk}
        with patch.object(Transaction, "bulk_save_changed", side_effect=BulkPostingError), \
                patch("core.utils.log_exception"):
            result = self.client.post(url, data, HTTP_ACCEPT="application/json")
            self.assertEqual(result.status_code, 409)
            self.assertEqual(result.json()["allocated"], [])
        result = self.client.post(url, data, HTTP_ACCEPT="application/json")
        self.assertEqual(result.json()["allocated"], [a.pk])
        self.assertIn("locked", result.json()["message"])
        b.refresh_from_db()
        self.assertIsNone(b.department_id)
