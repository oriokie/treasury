"""#139: Settings → Approvals → "Block petty cash disbursements that exceed the
float on hand" (on by default) now blocks petty-cash expenses the float can't
cover, on every path: the form, an edit, approval, bulk approval, the batch
screen, the import and paying a bill. Off, nothing is blocked."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import SiteConfig
from core.roles import TREASURER
from departments.models import Department

from .models import Expense, Payable, PettyCashTopUp
from .services import expenses as expense_svc
from .services import petty_guard
from .services.treasury_position import petty_balance_asof

TODAY = dt.date.today()


class PettyFloatEnforcedTests(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = False
        cfg.enforce_fund_balance = False
        cfg.enforce_petty_float = True
        cfg.save()
        self.tr = User.objects.create_user("pf_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.tr2 = User.objects.create_user("pf_tr2", password="x")
        self.tr2.groups.add(Group.objects.get(name=TREASURER))
        self.client.force_login(self.tr)
        self.fund = Department.objects.create(
            name="Youth", slug="pf-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        PettyCashTopUp.objects.create(date=TODAY - dt.timedelta(days=5),
                                      amount=Decimal("1000"), recorded_by=self.tr)

    def _off(self):
        cfg = SiteConfig.get()
        cfg.enforce_petty_float = False
        cfg.save()

    def _post(self, amount, charge="", **extra):
        return self.client.post(reverse("expense_create"), {
            "date": TODAY.isoformat(), "department": self.fund.pk,
            "description": "Snacks", "amount": str(amount), "category": "STATIONERY",
            "expenditure_type": "RECURRENT", "claimant": "Ann", "payee": "",
            "method": "CASH", "voucher_no": "", "charge": charge,
            "paid_from_petty_cash": "on", **extra})

    def test_form_blocks_over_float_including_charge(self):
        r = self._post("980", charge="30")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "petty-cash float holds only")
        self.assertFalse(Expense.objects.exists())
        self._post("950", charge="30")
        self.assertEqual(Expense.objects.filter(charge_for__isnull=True).count(), 1)
        self.assertEqual(petty_balance_asof(TODAY), Decimal("20"))

    def test_setting_off_lets_it_through(self):
        self._off()
        self._post("5000")
        self.assertEqual(Expense.objects.count(), 1)

    def test_backdated_entry_cannot_overdraw_today(self):
        Expense.objects.create(date=TODAY, department=self.fund, description="a",
                               amount=Decimal("900"), paid_from_petty_cash=True,
                               status=Expense.Status.PAID, recorded_by=self.tr)
        refusal = petty_guard.shortfall([(TODAY - dt.timedelta(days=2), Decimal("200"))])
        self.assertIsNotNone(refusal)

    def test_edit_gives_back_its_own_draw(self):
        self._post("800")
        exp = Expense.objects.get()
        url = reverse("expense_edit", args=[exp.pk])
        data = {"date": TODAY.isoformat(), "department": self.fund.pk,
                "description": "Snacks and juice", "amount": "800", "category": "STATIONERY",
                "expenditure_type": "RECURRENT", "claimant": "Ann", "payee": "",
                "method": "CASH", "voucher_no": "", "charge": "",
                "paid_from_petty_cash": "on"}
        self.client.post(url, data)
        exp.refresh_from_db()
        self.assertEqual(exp.description, "Snacks and juice")
        # a charge that doesn't fit is refused
        r = self.client.post(url, {**data, "charge": "300"})
        self.assertContains(r, "petty-cash float holds only")

    def test_approval_checks_pending_petty_expense(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = True
        cfg.save()
        a = Expense.objects.create(date=TODAY, department=self.fund, description="a",
                                   amount=Decimal("700"), paid_from_petty_cash=True,
                                   recorded_by=self.tr2)
        b = Expense.objects.create(date=TODAY, department=self.fund, description="b",
                                   amount=Decimal("700"), paid_from_petty_cash=True,
                                   recorded_by=self.tr2)
        self.client.post(reverse("expense_approve", args=[a.pk]), {"action": "approve"})
        self.client.post(reverse("expense_approve", args=[b.pk]), {"action": "approve"})
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.status, Expense.Status.APPROVED)
        self.assertEqual(b.status, Expense.Status.PENDING)

    def test_bulk_approval_skips_what_does_not_fit(self):
        ids = [Expense.objects.create(date=TODAY, department=self.fund, description=str(i),
                                      amount=Decimal("400"), paid_from_petty_cash=True,
                                      recorded_by=self.tr2).pk for i in range(3)]
        self.client.post(reverse("expense_bulk"), {"ids": ids, "action": "approve"})
        self.assertEqual(Expense.objects.filter(status=Expense.Status.APPROVED).count(), 2)

    def test_batch_service_rolls_back_whole_stack(self):
        header = {"date": TODAY, "department": self.fund, "paid_from_petty_cash": True}
        lines = [{"description": "x", "amount": "600"}, {"description": "y", "amount": "600"}]
        with self.assertRaises(expense_svc.PettyFloatShort):
            expense_svc.record_batch(header=header, lines=lines, user=self.tr)
        self.assertFalse(Expense.objects.exists())
        expense_svc.record_batch(header=header, lines=lines[:1], user=self.tr)
        self.assertEqual(Expense.objects.count(), 1)

    def test_batch_without_petty_lines_is_unaffected(self):
        header = {"date": TODAY, "department": self.fund}
        expense_svc.record_batch(header=header, user=self.tr,
                                 lines=[{"description": "x", "amount": "5000"}])
        self.assertEqual(Expense.objects.count(), 1)

    def test_already_negative_float_only_blocks_further_draws(self):
        self._off()
        self._post("1500")
        cfg = SiteConfig.get()
        cfg.enforce_petty_float = True
        cfg.save()
        header = {"date": TODAY, "department": self.fund}
        # a non-petty batch is fine; a petty one is refused
        expense_svc.record_batch(header=header, user=self.tr,
                                 lines=[{"description": "bank", "amount": "50"}])
        with self.assertRaises(expense_svc.PettyFloatShort):
            expense_svc.record_batch(header={**header, "paid_from_petty_cash": True},
                                     user=self.tr, lines=[{"description": "p", "amount": "1"}])

    def test_paying_a_bill_from_petty_is_checked(self):
        bill = Payable.objects.create(vendor="Shop", department=self.fund,
                                      description="Chairs", amount=Decimal("3000"),
                                      date=TODAY, recorded_by=self.tr)
        self.client.post(reverse("payable_settle", args=[bill.pk]), {
            "paid_on": TODAY.isoformat(), "method": "CASH", "paid_from_petty_cash": "on"})
        self.assertFalse(Expense.objects.filter(payable=bill).exists())


class PettyGuardEdgeCaseTests(TestCase):
    """Review follow-ups: an edit that leaves an existing deficit as it was,
    a batch mixing back-dated and future-dated rows, and a shared charge dated
    on a day none of the lines use."""

    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = False
        cfg.enforce_fund_balance = False
        cfg.enforce_petty_float = True
        cfg.save()
        self.tr = User.objects.create_user("pg_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.fund = Department.objects.create(
            name="Youth", slug="pg-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)

    def test_edit_that_does_not_worsen_an_existing_deficit_is_allowed(self):
        PettyCashTopUp.objects.create(date=TODAY - dt.timedelta(days=5),
                                      amount=Decimal("1000"), recorded_by=self.tr)
        exp = Expense.objects.create(
            date=TODAY - dt.timedelta(days=1), department=self.fund, description="old",
            amount=Decimal("1500"), paid_from_petty_cash=True,
            status=Expense.Status.PAID, recorded_by=self.tr)
        same = [(exp.date, exp.amount)]
        self.assertIsNone(petty_guard.shortfall(same, exclude_ids=[exp.pk]))
        smaller = [(exp.date, Decimal("1200"))]
        self.assertIsNone(petty_guard.shortfall(smaller, exclude_ids=[exp.pk]))
        larger = [(exp.date, Decimal("1600"))]
        self.assertIsNotNone(petty_guard.shortfall(larger, exclude_ids=[exp.pk]))

    def test_today_is_checked_between_backdated_and_future_rows(self):
        y, t = TODAY - dt.timedelta(days=1), TODAY + dt.timedelta(days=1)
        PettyCashTopUp.objects.create(date=y - dt.timedelta(days=1),
                                      amount=Decimal("1000"), recorded_by=self.tr)
        Expense.objects.create(date=TODAY, department=self.fund, description="today",
                               amount=Decimal("900"), paid_from_petty_cash=True,
                               status=Expense.Status.PAID, recorded_by=self.tr)
        PettyCashTopUp.objects.create(date=t, amount=Decimal("1000"), recorded_by=self.tr)
        refusal = petty_guard.shortfall([(y, Decimal("200")), (t, Decimal("1"))])
        self.assertIsNotNone(refusal)
        self.assertIn(f"{TODAY:%d %b %Y}", refusal)
        self.assertIn(TODAY, petty_guard.snapshot({y, t}))

    def test_shared_charge_on_the_header_date_is_checked(self):
        y = TODAY - dt.timedelta(days=1)
        PettyCashTopUp.objects.create(date=TODAY, amount=Decimal("1000"), recorded_by=self.tr)
        header = {"date": y, "department": self.fund, "paid_from_petty_cash": True,
                  "method": "CASH", "claimant": "Ann"}
        lines = [{"description": "Snacks", "amount": Decimal("100"), "date": TODAY}]
        with self.assertRaises(expense_svc.PettyFloatShort):
            expense_svc.record_batch(header=header, lines=lines, user=self.tr,
                                     shared_charge=Decimal("50"))
        self.assertFalse(Expense.objects.exists())
