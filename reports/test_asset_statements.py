"""Asset transactions as they appear in the financial statements.

The invariant at the centre of this file: cost, accumulated depreciation and net
book value must all be drawn from the same population of assets. They were not —
net book value was summed over every asset while the other two were temporal, so
at any past date net book value was overstated by the cost of everything acquired
later. It reconciled today and was wrong yesterday, which is the worst way for an
accounting figure to be wrong.
"""
import calendar
import datetime as dt
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User, Group
from django.test import TestCase
from django.urls import reverse

from assets.models import FixedAsset, Acquisition, DepreciationRun
from assets.services import runs
from cashbook.models import Expense
from core.metrics import metrics
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction
from ledger.services import posting
from reports.registry_test_utils import income_statement, position


class StatementBase(TestCase):
    def report_date(self):
        return dt.date.today()

    def setUp(self):
        self.fund = Department.objects.create(name="General", fund_type=Department.FundType.LOCAL)
        self.tr = User.objects.create_user("st_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)
        self.year = self.report_date().year
        Transaction.objects.create(date=dt.date(self.year, 1, 5), amount=Decimal("1000"),
                                   direction="CREDIT", channel="CASH", confirmed=True,
                                   allocation_status="MANUAL", department=self.fund,
                                   reference="ANCHOR")

    def _asset(self, name, cost, acquired, method="STRAIGHT", rate="10"):
        return FixedAsset.objects.create(
            name=name, category="EQUIPMENT", cost=Decimal(cost), salvage_value=Decimal(0),
            acquired_on=acquired, in_service_on=acquired, method=method,
            rate=Decimal(rate), department=self.fund)

    def _post_everything(self):
        through = self.report_date()
        DepreciationRun.objects.all().delete()
        posting.rebuild()
        for m in range(1, through.month + 1):
            runs.post_run(runs.generate_run(through.year, m))


class AssetFigureConsistencyTests(StatementBase):
    def test_net_book_value_equals_cost_less_depreciation_at_any_date(self):
        """The regression: an asset acquired mid-year must not appear in net book
        value at a date before the church owned it."""
        self._asset("Old pews", "500000", dt.date(self.year - 3, 1, 1))
        self._asset("New generator", "420000", dt.date(self.year, 6, 12))
        for when in (dt.date(self.year - 1, 12, 31),
                     dt.date(self.year, 3, 31),
                     dt.date(self.year, 12, 31)):
            cost = metrics.fixed_assets_cost(when)
            accdep = metrics.accumulated_depreciation(when)
            nbv = metrics.net_book_value(when)
            self.assertEqual(cost - accdep, nbv,
                             f"net book value disagrees with cost less depreciation at {when}")

    def test_an_asset_is_absent_before_it_was_acquired(self):
        self._asset("New generator", "420000", dt.date(self.year, 6, 12))
        self.assertEqual(metrics.net_book_value(dt.date(self.year, 1, 31)), Decimal("0"))
        self.assertGreater(metrics.net_book_value(dt.date(self.year, 6, 30)), Decimal("0"))

    def test_a_disposed_asset_leaves_all_three_figures_together(self):
        a = self._asset("Old van", "100000", dt.date(self.year - 2, 1, 1))
        a.disposed = True
        a.disposed_on = dt.date(self.year, 4, 15)
        a.disposal_proceeds = Decimal("50000")
        a.disposal_fund = self.fund
        a.save()
        after = dt.date(self.year, 5, 31)
        self.assertEqual(metrics.fixed_assets_cost(after), Decimal("0"))
        self.assertEqual(metrics.accumulated_depreciation(after), Decimal("0"))
        self.assertEqual(metrics.net_book_value(after), Decimal("0"))


class DatedCapitalImprovementsTests(StatementBase):
    def setUp(self):
        super().setUp()
        self.dec = dt.date(self.year - 2, 12, 31)
        self.jan = dt.date(self.year - 1, 1, 15)

    def payment(self, amount, day):
        return Expense.objects.create(
            date=day, amount=Decimal(amount), description="Capital improvement",
            category="EQUIPMENT", expenditure_type=Expense.ExpenditureType.CAPITAL,
            department=self.fund, status=Expense.Status.PAID, recorded_by=self.tr)

    def add_to(self, asset, amount, day):
        exp = self.payment(amount, day)
        response = self.client.post(reverse("expense_capitalise", args=[exp.pk]),
                                    {"existing": asset.pk})
        self.assertEqual(response.status_code, 302)
        asset.refresh_from_db()
        return exp

    def test_january_improvement_does_not_restate_cost_or_depreciation(self):
        from assets.services import depreciation, preflight
        from core.reporting import ReportContext
        from reports.asset_reports import AssetRegisterSection, DepreciationScheduleSection
        from reports.services.net_assets import changes_in_net_assets

        a = self._asset("Sound system", "12000", self.dec)
        before = position(self.tr, as_of=self.dec.isoformat())
        self.add_to(a, "1200", self.jan)
        self.assertEqual(a.cost, Decimal("13200"))
        self.assertEqual(a.cost_asof(self.dec), Decimal("12000"))
        self.assertEqual(metrics.fixed_assets_cost(self.dec), Decimal("12000"))
        self.assertEqual(metrics.net_book_value(self.dec), Decimal("11900"))
        self.assertEqual(metrics.asset_additions_at_cost(self.dec, self.dec), Decimal("12000"))
        self.assertEqual(position(self.tr, as_of=self.dec.isoformat())["nbv"], before["nbv"])
        register = self.client.get(reverse("asset_list"), {"as_of": self.dec.isoformat()})
        self.assertEqual(register.context["t_cost"], Decimal("12000"))
        ctx = ReportContext.for_period(self.dec, self.dec)
        for section in (AssetRegisterSection(), DepreciationScheduleSection()):
            cells = section.build(ctx).rows[0].cells
            self.assertEqual(cells["cost"], Decimal("12000"))
            self.assertEqual(cells["nbv"], Decimal("11900"))
        self.assertEqual(a.cost_asof(self.jan.replace(day=14)), Decimal("12000"))
        self.assertEqual(a.cost_asof(self.jan), Decimal("13200"))
        self.assertEqual(depreciation.charge_for_month(a, self.jan.year, 1), Decimal("110"))
        jan = changes_in_net_assets(self.jan.replace(day=1), self.jan)
        self.assertEqual(jan["prop"]["additions"], Decimal("1200"))
        self.assertEqual(jan["prop"]["depr"], Decimal("110"))
        self.assertEqual(jan["prop"]["unexplained"], Decimal(0))
        self.assertTrue(preflight.acquisition_coverage(self.jan)["ready"])
        posting.rebuild()
        self.assertEqual(metrics.register_vs_ledger(self.jan)["cost"]["diff"], Decimal(0))

    def test_multiple_improvements_and_reducing_balance(self):
        a = self._asset("Generator", "10000", self.dec, method="REDUCING", rate="12")
        self.add_to(a, "2000", self.jan)
        self.add_to(a, "500", self.jan.replace(month=2))
        self.assertEqual(a.net_book_value(self.dec), Decimal("9900"))
        self.assertEqual(a.net_book_value(self.jan), Decimal("11781"))
        self.assertEqual(a.net_book_value(self.jan.replace(month=2)), Decimal("12158.19"))
        self.assertEqual(metrics.asset_additions_at_cost(self.jan, self.jan), Decimal("2000"))

    def test_construction_accumulation_preserves_opening_and_excludes_unrelated_payments(self):
        a = FixedAsset.objects.create(name="Hall", category="CONSTRUCTION",
                                      cost=Decimal("5000"), acquired_on=self.dec)
        self.payment("323.56", self.jan)
        self.payment("100.11", self.jan)
        self.payment("430.29", self.jan.replace(month=2))
        self.client.post(reverse("asset_accumulate", args=[a.pk]),
                         {"fund": self.fund.pk, "end": self.jan.isoformat()})
        a.refresh_from_db()
        self.assertEqual(a.cost, Decimal("5423.67"))
        self.assertEqual(metrics.net_book_value(self.dec), Decimal("5000"))
        self.assertEqual(metrics.net_book_value(self.jan), Decimal("5423.67"))
        self.assertEqual(metrics.asset_additions_at_cost(self.jan, self.jan), Decimal("423.67"))

    def test_manual_cost_change_is_not_evidence_of_the_linked_amount(self):
        a = self._asset("Opening asset", "1000", self.dec)
        a.cost = Decimal("1500")
        a.save(update_fields=["cost"])
        exp = self.payment("300", self.jan)
        exp.capitalized_asset = a
        exp.save(update_fields=["capitalized_asset"])
        self.assertEqual(a.cost_asof(self.dec), Decimal("1500"))
        self.assertEqual(metrics.asset_additions_at_cost(self.jan, self.jan), Decimal(0))

    def test_later_payment_for_original_acquisition_is_not_an_improvement(self):
        exp = self.payment("3000", self.jan)
        self.client.post(reverse("expense_capitalise", args=[exp.pk]),
                         {"name": "Mixer", "acquired_on": self.dec.isoformat(),
                          "in_service_on": self.dec.isoformat()})
        asset = FixedAsset.objects.get(name="Mixer")
        self.add_to(asset, "128", self.jan.replace(month=2))
        self.assertEqual(asset.cost_asof(self.dec), Decimal("3000"))
        self.assertEqual(metrics.asset_additions_at_cost(self.jan, self.jan), Decimal(0))
        self.assertEqual(asset.cost, Decimal("3128"))


class IncomeExpenditureAssetTests(StatementBase):
    def _ie(self):
        """The cash income & expenditure statement for the year: the figures
        from the service it is built on, and the registry page itself."""
        from reports.services.cash_reports import cash_income_expenditure
        ctx = cash_income_expenditure(dt.date(self.year, 1, 1),
                                      dt.date(self.year, 12, 31))
        page = self.client.get(reverse("engine_report",
                                       args=["income_expenditure_cash_v2"]),
                               {"period": "ANNUAL", "year": self.year})
        return ctx, page

    def test_depreciation_is_reported_even_though_it_is_not_a_payment(self):
        self._asset("Church van", "1200000", dt.date(self.year - 1, 1, 1))
        self._post_everything()
        ctx, r = self._ie()
        self.assertGreater(ctx["depreciation"], Decimal("0"))
        self.assertContains(r, "Non-cash items")
        self.assertContains(r, "Depreciation")

    def test_depreciation_does_not_disturb_the_cash_figures(self):
        self._asset("Church van", "1200000", dt.date(self.year - 1, 1, 1))
        self._post_everything()
        ctx, _page = self._ie()
        self.assertEqual(ctx["net"], ctx["income"] - ctx["expense"] + ctx["disposal_gain_loss"])
        self.assertEqual(ctx["net_after_noncash"],
                         ctx["net"] + ctx["donated_assets"] - ctx["depreciation"])

    def test_january_and_december_depreciation_belong_to_their_own_year(self):
        from core.reporting import ReportContext
        from reports.asset_reports import DepreciationScheduleSection
        from reports.services.cash_reports import cash_income_expenditure
        from reports.services.net_assets import changes_in_net_assets

        year = self.year - 2  # two completed years, including a January rollover
        first = dt.date(year, 1, 1)
        last = dt.date(year, 12, 31)
        jan = dt.date(year + 1, 1, 1)
        year_two_end = dt.date(year + 1, 12, 31)
        van = self._asset("Van", "12000", first)  # 10% yearly, 100 per month
        for start, end in ((first, last), (jan, year_two_end)):
            self.assertEqual(metrics.depreciation_expense(start, start), Decimal("100"))
            self.assertEqual(metrics.depreciation_expense(start, end), Decimal("1200"))
            self.assertEqual(cash_income_expenditure(start, end)["depreciation"], Decimal("1200"))
            self.assertEqual(changes_in_net_assets(start, end)["prop"]["depr"], Decimal("1200"))
        self.assertEqual(metrics.depreciation_expense(last, last), Decimal(0))
        self.assertEqual(metrics.depreciation_expense(first, year_two_end), Decimal("2400"))

        van.disposed, van.disposed_on = True, jan
        van.save()
        ctx = ReportContext.for_period(first, last)
        row = DepreciationScheduleSection().build(ctx).rows[0].cells
        self.assertEqual(row["name"], "Van")
        self.assertEqual(row["charge"], Decimal("1200"))
        self.assertEqual(metrics.net_book_value(last), Decimal("10800"))
        self.assertEqual(metrics.depreciation_expense(jan, year_two_end), Decimal("100"))

    def test_depreciation_is_not_projected_past_today(self):
        """An annual period that has not finished must not show a full year of
        depreciation beside income that only runs to date."""
        self._asset("Church van", "1200000", dt.date(self.year - 1, 1, 1))
        self._post_everything()
        ctx, _page = self._ie()
        to_date = metrics.depreciation_expense(dt.date(self.year, 1, 1), dt.date.today())
        self.assertEqual(ctx["depreciation"], to_date)


class ChangesInNetAssetsTests(StatementBase):
    def report_date(self):
        # March additions and April disposals must already have occurred.
        return dt.date(dt.date.today().year - 1, 12, 31)

    def _movement(self):
        from reports.services.net_assets import changes_in_net_assets
        return changes_in_net_assets(dt.date(self.year, 1, 1),
                                     dt.date(self.year, 12, 31))["prop"]

    def test_the_movement_in_fixed_assets_ties(self):
        self._asset("Old pews", "500000", dt.date(self.year - 3, 1, 1))
        self._asset("New generator", "420000", dt.date(self.year, 3, 12))
        self._post_everything()
        p = self._movement()
        self.assertEqual(p["unexplained"], Decimal("0"),
                         "opening + additions - depreciation - disposals must equal closing")
        self.assertEqual(p["opening"] + p["additions"] - p["depr"] - p["disposals"],
                         p["closing"])

    def test_depreciation_is_the_posted_figure_not_a_balancing_number(self):
        self._asset("Old pews", "500000", dt.date(self.year - 3, 1, 1))
        self._post_everything()
        p = self._movement()
        expected = (metrics.accumulated_depreciation(self.report_date())
                    - metrics.accumulated_depreciation(dt.date(self.year - 1, 12, 31)))
        self.assertEqual(p["depr"], expected)

    def test_a_donated_asset_is_an_addition_not_negative_depreciation(self):
        """The old balancing figure swept donations in, so a gift read as though
        the assets had appreciated."""
        donated = self._asset("Donated organ", "250000", dt.date(self.year, 3, 1))
        Acquisition.objects.create(asset=donated, source=Acquisition.Source.DONATION,
                                   date=donated.acquired_on, amount=donated.cost,
                                   fund=self.fund)
        self._post_everything()
        p = self._movement()
        self.assertEqual(p["donated"], Decimal("250000"))
        self.assertGreaterEqual(p["depr"], Decimal("0"), "depreciation must never be negative")
        self.assertEqual(p["unexplained"], Decimal("0"))

    def test_capital_spending_not_yet_on_the_register_is_not_an_addition(self):
        """Money paid towards an asset that is not linked to a register record is
        work in progress, not an addition to the register."""
        Expense.objects.create(
            date=dt.date(self.year, 2, 1), amount=Decimal("120000"),
            description="Building materials", category="EQUIPMENT",
            expenditure_type=Expense.ExpenditureType.CAPITAL, department=self.fund,
            status=Expense.Status.PAID, recorded_by=self.tr)
        self._post_everything()
        p = self._movement()
        self.assertEqual(p["additions"], Decimal("0"))
        self.assertEqual(p["unexplained"], Decimal("0"))

    def test_a_disposal_appears_at_its_carrying_value(self):
        a = self._asset("Old van", "100000", dt.date(self.year - 2, 1, 1))
        a.disposed = True
        a.disposed_on = dt.date(self.year, 4, 15)
        a.disposal_proceeds = Decimal("50000")
        a.disposal_fund = self.fund
        a.disposal_gain_loss = Decimal("50000") - a.net_book_value(a.disposed_on)
        a.save()
        self._post_everything()
        p = self._movement()
        self.assertGreater(p["disposals"], Decimal("0"))
        self.assertEqual(p["unexplained"], Decimal("0"))


class NetAssetsArticulationTests(StatementBase):
    """The Income Statement reports fund balances; the Statement of Financial
    Position reports net assets. They are different measures, and the bridge
    between them must tie exactly — it used to be out by the whole asset
    register, and later by the accrual adjustment, because each statement
    assembled its own total. Both now read one registered definition."""

    def test_annual_cutoff_agrees_at_rollover_and_preserves_explicit_dates(self):
        from core.reporting import registry
        from django.test import RequestFactory

        def period(key, **query):
            ctx = registry.get(key).build_context(RequestFactory().get("/", query))
            return ctx.start, ctx.end

        first = dt.date(2027, 1, 1)
        with patch("reports.financial_statements.date", wraps=dt.date) as clock:
            clock.today.return_value = first
            for key in ("income_statement_v2", "financial_position_v2"):
                self.assertEqual(period(key, period="ANNUAL", year=2027), (first, first))
                self.assertEqual(period(key, year=2027), (first, first))
                self.assertEqual(period(key, year=2026),
                                 (dt.date(2026, 1, 1), dt.date(2026, 12, 31)))
                self.assertEqual(period(key, year=2027, month=1), (first, dt.date(2027, 1, 31)))
                self.assertEqual(period(key, year=2027, start="2026-12-20", end="2026-12-24"),
                                 (dt.date(2026, 12, 20), dt.date(2026, 12, 24)))
            self.assertEqual(period("financial_position_v2", year=2027, as_of="2026-12-30"),
                             (dt.date(2026, 1, 1), dt.date(2026, 12, 30)))

    def test_the_bridge_ties_to_the_financial_position(self):
        self._asset("Church van", "1200000", dt.date(self.year - 1, 1, 1))
        self._post_everything()
        q = {"period": "ANNUAL", "year": str(self.year)}
        inc = income_statement(self.tr, **q)
        pos = position(self.tr, **q)
        self.assertEqual(pos["as_of"], dt.date.today())
        self.assertEqual(inc["na_total"], pos["net_assets"],
                         "the income statement's bridge must reach the same net "
                         "assets the financial position reports")
        self.assertNotIn("Not accounted for — investigate", inc["lines"],
                         "the funds figure must match the one the metric used")

    def test_the_bridge_starts_from_the_funds_and_adds_the_asset_register(self):
        self._asset("Church van", "1200000", dt.date(self.year - 1, 1, 1))
        self._post_everything()
        inc = income_statement(self.tr, period="ANNUAL", year=str(self.year))
        bridge = ("Fixed assets at written-down value", "Prepayments not yet expired",
                  "Less amounts owed to suppliers", "Less expenses accrued",
                  "Less loans still to repay")
        self.assertIn("Fixed assets at written-down value", inc["lines"])
        bridged = inc["na_close"] + sum(inc["lines"].get(label, Decimal(0))
                                        for label in bridge)
        self.assertEqual(bridged, inc["na_total"])

    def test_the_financial_position_reads_the_registered_definition(self):
        self._asset("Church van", "1200000", dt.date(self.year - 1, 1, 1))
        self._post_everything()
        pos = position(self.tr, period="ANNUAL", year=str(self.year))
        # compare at the date the statement itself used, not one we assumed
        self.assertEqual(pos["net_assets"], metrics.net_assets(pos["as_of"])["total"])
        self.assertTrue(pos["balanced"], "assets must still equal liabilities plus net assets")
