import datetime as dt
from decimal import Decimal
from django.test import TestCase
from assets.models import FixedAsset, DepreciationRule


class DepreciationTests(TestCase):
    def test_straight_line(self):
        a = FixedAsset.objects.create(name="Chairs", category="FURNITURE",
            acquired_on=dt.date(2021, 1, 20), cost=Decimal("300000"),
            method="STRAIGHT", rate=Decimal("12.5"))
        # monthly: 300,000 * 12.5% / 12 = 3,125/month; 66 months to 2026-06 = 206,250
        self.assertEqual(a.accumulated_depreciation(dt.date(2026, 6, 6)), Decimal("206250.00"))
        self.assertEqual(a.net_book_value(dt.date(2026, 6, 6)), Decimal("93750.00"))

    def test_straight_line_capped_at_salvage(self):
        a = FixedAsset.objects.create(name="Old", category="EQUIPMENT",
            acquired_on=dt.date(2000, 1, 1), cost=Decimal("100000"),
            salvage_value=Decimal("10000"), method="STRAIGHT", rate=Decimal("20"))
        # cannot depreciate below cost - salvage
        self.assertEqual(a.accumulated_depreciation(dt.date(2026, 1, 1)), Decimal("90000.00"))
        self.assertEqual(a.net_book_value(dt.date(2026, 1, 1)), Decimal("10000.00"))

    def test_reducing_balance(self):
        a = FixedAsset.objects.create(name="Laptops", category="IT",
            acquired_on=dt.date(2024, 9, 1), cost=Decimal("240000"),
            method="REDUCING", rate=Decimal("30"))
        # monthly reducing balance at 30%/12 = 2.5%/month, 22 months from 2024-09
        self.assertEqual(a.accumulated_depreciation(dt.date(2026, 6, 6)), Decimal("102496.81"))

    def test_none_method(self):
        a = FixedAsset.objects.create(name="Land", category="LAND",
            acquired_on=dt.date(2000, 1, 1), cost=Decimal("5000000"),
            method="NONE", rate=Decimal("0"))
        self.assertEqual(a.accumulated_depreciation(dt.date(2026, 1, 1)), Decimal("0"))
        self.assertEqual(a.net_book_value(dt.date(2026, 1, 1)), Decimal("5000000.00"))

    def test_policy_falls_back_to_category_rule(self):
        DepreciationRule.objects.create(category="MUSICAL", method="STRAIGHT", rate=Decimal("15"))
        a = FixedAsset.objects.create(name="Keyboard", category="MUSICAL",
            acquired_on=dt.date(2026, 1, 1), cost=Decimal("100000"))  # no per-asset override
        method, rate = a._policy()
        self.assertEqual((method, rate), ("STRAIGHT", Decimal("15")))

    def test_disposed_asset_has_zero_nbv(self):
        a = FixedAsset.objects.create(name="Van", category="VEHICLE",
            acquired_on=dt.date(2020, 1, 1), cost=Decimal("1000000"),
            method="REDUCING", rate=Decimal("25"), disposed=True,
            disposed_on=dt.date(2026, 1, 1))
        self.assertEqual(a.net_book_value(dt.date(2026, 6, 1)), Decimal("0"))


class FinancialStatementTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from departments.models import Department
        from giving.models import Transaction
        from cashbook.models import Expense
        self.u = User.objects.create_superuser("fs", password="x")
        self.local = Department.objects.create(name="Youth", fund_type=Department.FundType.LOCAL)
        self.trust = Department.objects.create(name="Tithe", fund_type=Department.FundType.TRUST)
        Transaction.objects.create(date=dt.date(2026, 5, 10), channel="CASH", direction="CREDIT",
            amount=Decimal("5000"), department=self.local, allocation_status="MANUAL")
        Transaction.objects.create(date=dt.date(2026, 5, 10), channel="BANK", direction="CREDIT",
            amount=Decimal("9000"), department=self.trust, allocation_status="AUTO")
        Expense.objects.create(date=dt.date(2026, 5, 12), department=self.local,
            description="snacks", amount=Decimal("1200"), category="REFRESHMENTS",
            status=Expense.Status.PAID, recorded_by=self.u)
        FixedAsset.objects.create(name="PA", category="EQUIPMENT",
            acquired_on=dt.date(2026, 1, 1), cost=Decimal("100000"),
            method="STRAIGHT", rate=Decimal("0"))   # no depreciation -> NBV 100000
        self.client.login(username="fs", password="x")

    def test_income_statement_surplus_excludes_trust(self):
        from django.urls import reverse
        from django.contrib.auth.models import User
        from reports.registry_test_utils import income_statement
        from reports.services import balances
        ctx = income_statement(User.objects.get(username="fs"), year="2026", month="5")
        # local income 5000 - expenses 1200 = 3800 surplus; trust 9000 excluded
        self.assertEqual(ctx["total_income"], Decimal("5000"))
        self.assertEqual(ctx["surplus"], Decimal("3800"))
        import datetime as dt
        trust = sum((r["receipts"] for r in balances.department_summary(
            dt.date(2026, 5, 1), dt.date(2026, 5, 31)) if r["is_trust"]), Decimal(0))
        self.assertEqual(trust, Decimal("9000"))

    def test_financial_position_balances(self):
        from django.urls import reverse
        from django.contrib.auth.models import User
        from reports.registry_test_utils import position
        ctx = position(User.objects.get(username="fs"), as_of="2026-05-31")
        # classified Net Assets format: assets == liabilities + net assets
        self.assertEqual(ctx["total_assets"], ctx["total_liabilities"] + ctx["net_assets"])
        self.assertTrue(ctx["balanced"])
        self.assertEqual(ctx["net_assets"],
                         ctx["unallocated"] + ctx["allocated"] + ctx["nbv"])
        self.assertEqual(ctx["nbv"], Decimal("100000.00"))


class DisposalAccountingTests(TestCase):
    def setUp(self):
        import datetime as dt
        from decimal import Decimal
        from django.contrib.auth.models import User
        from departments.models import Department
        from assets.models import FixedAsset
        self.u = User.objects.create_superuser("dz", password="x")
        self.fund = Department.objects.create(name="General", fund_type="LOCAL")
        self.asset = FixedAsset.objects.create(name="Old Van", cost=Decimal("100000"),
            salvage_value=Decimal("0"), acquired_on=dt.date(2026, 1, 1),
            category="VEHICLE", method="NONE", rate=Decimal("0"))  # NBV stays 100000
        self.client.login(username="dz", password="x")

    def test_proceeds_excluded_from_income_only_gain_counts(self):
        import datetime as dt
        from decimal import Decimal
        from django.urls import reverse
        # sell for 120,000 when NBV is 100,000 -> gain 20,000
        self.client.post(reverse("asset_dispose", args=[self.asset.pk]), {
            "disposed_on": "2026-05-10", "proceeds": "120000",
            "method": "SOLD", "fund": str(self.fund.pk)})
        from reports.services.cash_reports import cash_income_expenditure
        ctx = cash_income_expenditure(dt.date(2026, 1, 1), dt.date(2026, 12, 31))
        # income must NOT include the 120k proceeds
        self.assertEqual(ctx["income"], Decimal("0"))
        # only the 20k gain is in the result
        self.assertEqual(ctx["disposal_gain_loss"], Decimal("20000"))
        self.assertEqual(ctx["net"], Decimal("20000"))

    def test_proceeds_still_in_fund_cash(self):
        import datetime as dt
        from decimal import Decimal
        from django.urls import reverse
        from reports.services.balances import fund_balance
        self.client.post(reverse("asset_dispose", args=[self.asset.pk]), {
            "disposed_on": "2026-05-10", "proceeds": "120000",
            "method": "SOLD", "fund": str(self.fund.pk)})
        # cash in the fund DID increase by the proceeds (real money received)
        self.assertEqual(fund_balance(self.fund, dt.date(2026, 12, 31)), Decimal("120000"))

    def test_sofp_balances_after_disposal(self):
        from django.urls import reverse
        self.client.post(reverse("asset_dispose", args=[self.asset.pk]), {
            "disposed_on": "2026-05-10", "proceeds": "120000",
            "method": "SOLD", "fund": str(self.fund.pk)})
        from reports.registry_test_utils import position
        self.assertTrue(position(self.u)["balanced"])


class AssetViewTests(TestCase):
    def setUp(self):
        import datetime as dt
        from decimal import Decimal
        from django.contrib.auth.models import User, Group
        from core.roles import TREASURER, AUDITOR
        from assets.models import FixedAsset
        g = Group.objects.get_or_create(name=TREASURER)[0]
        self.tr = User.objects.create_user("av_tr", password="x"); self.tr.groups.add(g)
        self.au = User.objects.create_user("av_au", password="x")
        self.au.groups.add(Group.objects.get_or_create(name=AUDITOR)[0])
        self.asset = FixedAsset.objects.create(name="Generator", cost=Decimal("60000"),
            salvage_value=Decimal("0"), acquired_on=dt.date.today(),
            category="EQUIPMENT", method="STRAIGHT", rate=Decimal("10"))
        self.client.force_login(self.tr)

    def test_list_and_detail_render(self):
        from django.urls import reverse
        self.assertEqual(self.client.get(reverse("asset_list")).status_code, 200)
        self.assertEqual(self.client.get(
            reverse("asset_detail", args=[self.asset.pk])).status_code, 200)

    def test_create_asset(self):
        import datetime as dt
        from django.urls import reverse
        from assets.models import FixedAsset
        r = self.client.post(reverse("asset_create"), {
            "name": "Sound System", "category": "EQUIPMENT",
            "acquired_on": dt.date.today().isoformat(), "cost": "45000",
            "salvage_value": "5000", "method": "REDUCING", "rate": "20",
            "department": "", "location": "Sanctuary", "reference": "", "notes": ""})
        self.assertIn(r.status_code, (200, 302))
        self.assertTrue(FixedAsset.objects.filter(name="Sound System").exists())

    def test_depreciation_rules_page(self):
        from django.urls import reverse
        self.assertEqual(self.client.get(reverse("depreciation_rules")).status_code, 200)

    def test_auditor_cannot_create_asset(self):
        import datetime as dt
        from django.urls import reverse
        from assets.models import FixedAsset
        self.client.force_login(self.au)
        r = self.client.post(reverse("asset_create"), {
            "name": "Forbidden", "category": "EQUIPMENT",
            "acquired_on": dt.date.today().isoformat(), "cost": "100",
            "salvage_value": "0", "method": "NONE", "rate": "0"})
        self.assertIn(r.status_code, (302, 403))
        self.assertFalse(FixedAsset.objects.filter(name="Forbidden").exists())
