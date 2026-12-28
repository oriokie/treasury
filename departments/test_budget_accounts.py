from datetime import date
from io import BytesIO

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from core.models import YearEndClose
from departments.models import Budget, BudgetAccount, BudgetYear, Department, DevelopmentGroup
from giving.models import Transaction
from giving.test_atomicity import _tr
from members.models import Member
from reports.services.budget_documents import budget_document_context, budget_document_xlsx


class BudgetAccountTests(TestCase):
    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Camp", opening_balance=1200)
        self.child = Department.objects.create(name="Camp team", parent=self.fund, opening_balance=250)
        self.second = Department.objects.create(name="Missions", opening_balance=500)
        self.budget = Budget.objects.create(year=2026, department=self.fund, amount=600)
        self.url = reverse("budget_account_create", args=[2026])
        self.data = dict(name="SPECIAL COLLECTION", funds=[self.fund.pk, self.second.pk], version=1)

    def test_group_subtotal_without_duplicate_ledger_or_plan(self):
        self.assertContains(self.client.get(self.url), "SPECIAL COLLECTION")
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        response = self.client.get(reverse("budget"), {"year": 2026})
        self.assertContains(response, "SPECIAL COLLECTION")
        section = response.context["budget_rows"][0]
        self.assertEqual(section["opening_derived"], 1950)
        self.assertEqual(section["budget"], 600)
        self.assertEqual(section["balance"], 1350)
        self.assertEqual(response.context["totals"]["balance"], 1350)
        self.assertEqual(len(section["rows"]), 2)
        self.assertNotContains(self.client.get(reverse("budget"), {"year": 2027}), "SPECIAL COLLECTION")
        self.assertNotContains(self.client.get(reverse("department_list")), "SPECIAL COLLECTION")
        self.assertFalse(Department.objects.filter(name="SPECIAL COLLECTION").exists())
        self.fund.refresh_from_db()
        self.assertIsNone(self.fund.parent_id)
        doc = budget_document_context(2026)
        self.assertEqual(doc["totals"]["balance"], 1350)
        wb = load_workbook(BytesIO(budget_document_xlsx(doc).content))
        self.assertEqual(wb["Budget accounts"]["A5"].value, "SPECIAL COLLECTION")
        self.assertEqual(wb["Budget accounts"]["G5"].value, 1350)
        self.assertContains(self.client.get(reverse("report_budget_document"), {"year": 2026}),
                            "SPECIAL COLLECTION")

    def test_edit_preserves_real_funds_rejects_conflicts_and_stale_changes(self):
        self.client.post(self.url, dict(self.data, new_fund="Harvest"))
        account = BudgetAccount.objects.get()
        self.assertEqual(account.budgets.count(), 3)
        self.assertTrue(Department.objects.get(name="Harvest").active)
        self.client.post(self.url, dict(self.data, name="Another heading"))
        self.assertEqual(BudgetAccount.objects.count(), 1)
        edit = reverse("budget_account_edit", args=[2026, account.pk])
        self.client.post(edit, dict(self.data, funds=[self.second.pk]))
        self.client.post(edit, self.data)
        self.assertEqual(account.budgets.get().department, self.second)
        self.budget.refresh_from_db()
        self.assertIsNone(self.budget.account_id)
        self.assertEqual(self.budget.amount, 600)
        self.assertEqual(Department.objects.filter(name="Harvest").count(), 1)

    def test_locked_year_and_invalid_funds(self):
        self.client.post(self.url, dict(self.data, funds=[self.child.pk]))
        self.assertFalse(BudgetAccount.objects.exists())
        BudgetYear.objects.create(year=2026, status="APPROVED")
        self.client.post(self.url, self.data)
        YearEndClose.objects.create(year=2025, closed_by=self.user)
        self.client.post(reverse("budget_account_create", args=[2025]), self.data)
        self.assertFalse(BudgetAccount.objects.exists())

    def test_assistant_cannot_create(self):
        user = User.objects.create_user("office-assistant")
        user.groups.add(Group.objects.get_or_create(name="Assistant")[0])
        self.client.force_login(user)
        self.client.post(self.url, dict(self.data, new_fund="Unauthorized"))
        self.assertFalse(Department.objects.filter(name="Unauthorized").exists())
        self.assertFalse(BudgetAccount.objects.exists())


class DevelopmentGroupChangesTests(TestCase):
    def test_create_deactivate_then_confirm_delete(self):
        self.client.force_login(_tr())
        dept = Department.objects.create(name="Development", category="DEVELOPMENT")
        self.assertContains(self.client.get(reverse("department_list")), "Add development group")
        group = DevelopmentGroup.objects.create(number=98)
        member = Member.objects.create(name="Test", phone="254711111111", dev_group=group)
        gift = Transaction.objects.create(date=date(2026, 4, 2), amount=100, department=dept,
                                          dev_group=group, channel="CASH", allocation_status="MANUAL")
        self.client.post(reverse("dev_group_create"), {"number": 99, "name": "New", "active": "on"})
        self.assertTrue(DevelopmentGroup.objects.filter(number=99).exists())
        url = reverse("dev_group_delete", args=[group.pk])
        self.assertEqual(self.client.get(url).context["links"]["Transactions"], 1)
        self.client.post(url, {"action": "delete"})
        self.client.post(url, {"action": "deactivate"})
        group.refresh_from_db()
        self.assertFalse(group.active)
        gift.refresh_from_db()
        member.refresh_from_db()
        self.assertEqual((gift.dev_group, member.dev_group), (group, group))
        self.client.post(url, {"action": "delete", "confirm": "yes"})
        gift.refresh_from_db()
        member.refresh_from_db()
        self.assertIsNone(gift.dev_group)
        self.assertIsNone(member.dev_group)
        self.assertEqual((gift.department, gift.amount), (dept, 100))
