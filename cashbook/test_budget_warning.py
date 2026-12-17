"""B3: warn before an expense takes its fund over the year's budget.

Behind Settings → Approvals → warn_budget_overspend, OFF by default. When on,
the expense screen shows the budget left and asks for confirmation before
saving an expense that goes over; it never blocks.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import SiteConfig
from core.roles import TREASURER
from departments.models import Budget, Department
from reports.services.budget import fund_budget_position

from .models import Expense

TODAY = dt.date.today()


class BudgetWarningTests(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = True
        cfg.enforce_fund_balance = False
        cfg.save()
        self.tr = User.objects.create_user("bw_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)
        self.fund = Department.objects.create(
            name="Youth", slug="bw-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        self.sub = Department.objects.create(
            name="Youth camp", slug="bw-youth-camp", parent=self.fund,
            fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        Budget.objects.create(year=TODAY.year, department=self.fund, amount=Decimal("10000"))
        Expense.objects.create(date=TODAY, department=self.sub, description="Tents",
                               amount=Decimal("6000"), status=Expense.Status.APPROVED,
                               recorded_by=self.tr)
        Expense.objects.create(date=TODAY, department=self.fund, description="Bus",
                               amount=Decimal("1000"), status=Expense.Status.PENDING,
                               recorded_by=self.tr)

    def _on(self):
        cfg = SiteConfig.get()
        cfg.warn_budget_overspend = True
        cfg.save()

    def _post(self, amount, dept=None, **extra):
        return self.client.post(reverse("expense_create"), {
            "date": TODAY.isoformat(), "department": (dept or self.fund).pk,
            "description": "Snacks", "amount": str(amount), "category": "STATIONERY",
            "expenditure_type": "RECURRENT", "claimant": "Leader", "payee": "",
            "method": "CASH", "voucher_no": "", "charge": "", **extra})

    def test_position_rolls_sub_accounts_into_the_parent(self):
        pos = fund_budget_position(self.sub, TODAY.year)
        self.assertEqual(pos["fund"], self.fund)
        self.assertEqual(pos["spent"], Decimal("6000"))
        self.assertEqual(pos["pending"], Decimal("1000"))
        self.assertEqual(pos["available"], Decimal("3000"))

    def test_no_budget_no_position(self):
        other = Department.objects.create(name="Music", slug="bw-music",
                                          fund_type=Department.FundType.LOCAL)
        self.assertIsNone(fund_budget_position(other, TODAY.year))

    def test_off_by_default_saves_without_asking(self):
        self.assertFalse(SiteConfig.get().warn_budget_overspend)
        self._post(5000)
        self.assertTrue(Expense.objects.filter(description="Snacks").exists())

    def test_on_over_budget_asks_first(self):
        self._on()
        r = self._post(5000)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'name="confirm_over_budget"')
        self.assertFalse(Expense.objects.filter(description="Snacks").exists())
        self._post(5000, confirm_over_budget="1")
        self.assertTrue(Expense.objects.filter(description="Snacks").exists())

    def test_on_within_budget_saves(self):
        self._on()
        self._post(2500)
        self.assertTrue(Expense.objects.filter(description="Snacks").exists())

    def test_edit_does_not_weigh_an_expense_against_itself(self):
        self._on()
        bus = Expense.objects.get(description="Bus")
        # raising Bus from 1,000 to 3,500 leaves 6,000 + 3,500 = 9,500 ≤ 10,000
        self.assertIsNone(__import__("cashbook.views", fromlist=["x"])._budget_overspend(
            Expense(pk=bus.pk, department=self.fund, date=TODAY, amount=Decimal("3500")),
            exclude_expense_id=bus.pk))

    def test_balance_json_carries_budget_only_when_on(self):
        url = reverse("department_balance") + f"?id={self.fund.pk}"
        self.assertIsNone(self.client.get(url).json()["budget"])
        self._on()
        b = self.client.get(url).json()["budget"]
        self.assertEqual(b["available"], 3000.0)

    # --- review follow-ups -------------------------------------------------

    def test_charge_counts_towards_the_budget(self):
        self._on()
        # 2,900 fits in the 3,000 left, but 2,900 + a 200 charge does not
        r = self._post(2900, charge="200")
        self.assertContains(r, 'name="confirm_over_budget"')
        self.assertFalse(Expense.objects.filter(description="Snacks").exists())

    def test_edit_json_leaves_out_the_expense_being_edited(self):
        self._on()
        bus = Expense.objects.get(description="Bus")
        url = reverse("department_balance") + f"?id={self.fund.pk}&exclude={bus.pk}"
        self.assertEqual(self.client.get(url).json()["budget"]["available"], 4000.0)

    def test_both_guards_keep_each_others_confirmation(self):
        self._on()
        cfg = SiteConfig.get()
        cfg.enforce_fund_balance = True
        cfg.save()
        # Over the fund's cash (nothing received) and over the budget.
        r = self._post(5000)
        self.assertContains(r, 'name="override_balance"')
        r = self._post(5000, override_balance="1")
        self.assertContains(r, 'name="confirm_over_budget"')
        self.assertContains(r, 'name="override_balance" value="1" checked')
        self.assertFalse(Expense.objects.filter(description="Snacks").exists())
        self._post(5000, override_balance="1", confirm_over_budget="1")
        self.assertTrue(Expense.objects.filter(description="Snacks").exists())

    def test_payment_choices_survive_the_warning(self):
        self._on()
        r = self._post(5000, raise_payable="1", payment_reference="CHQ-77")
        self.assertContains(r, 'name="raise_payable" value="1" checked')
