"""The shared presentation layer must not obscure or recalculate money."""
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.reporting import Column, registry
from core.reporting.narrative import kes
from core.templatetags.report_display import chart_table, column_span, report_number
from reports.registry_test_utils import RegistryCase


class FormattingTests(SimpleTestCase):
    def test_money_matches_narrative_including_cents(self):
        column = Column("amount", "Value", numeric=True)
        for amount, expected in (("0.01", "0.01"), ("1320.32", "1,320.32"),
                                 ("999999999999999.99", "999,999,999,999,999.99")):
            self.assertEqual(report_number(Decimal(amount), column), expected)
            self.assertEqual(kes(Decimal(amount)), "KES " + expected)
        self.assertEqual(kes(Decimal("1300.00")), "KES 1,300")
        self.assertEqual(report_number(Decimal("-0.01"), column, True), "(0.01)")

    def test_numeric_column_kinds(self):
        self.assertEqual(report_number(21, Column("n", "Count", fmt="count")), "21")
        self.assertEqual(report_number(Decimal("52.1"), Column("pct", "Share",
                                                               fmt="percent", places=1)), "52.1%")

    def test_grid_and_chart_values(self):
        self.assertEqual([column_span(n) for n in [0, 4, 6, None, 90]], [1, 4, 6, 12, 12])
        table = chart_table({"data": {"labels": ["December", "January"], "datasets": [
            {"label": "Sales", "data": [12.8, 0]}, {"label": "Cost", "data": [6]}]}})
        self.assertEqual(table["heads"], ["Sales", "Cost"])
        self.assertEqual(table["rows"], [("December", [12.8, 6]), ("January", [0, None])])


class ReportSectionsTests(RegistryCase, TestCase):
    def setUp(self):
        self.seed()

    def test_statement_navigation_and_readability(self):
        r = self.assertPageRenders("financial_statements_pack", start="2026-01-01", end="2026-12-31")
        self.assertContains(r, 'aria-label="Report sections"')
        self.assertContains(r, 'href="#section-2"')
        self.assertContains(r, 'id="section-2"')
        self.assertContains(r, 'data-ledger-scroll')
        self.assertContains(r, '--span:6')
        self.assertContains(r, 'scope="row"')
        self.assertContains(r, '550.00')
        self.assertContains(r, 'class="section-unit"')

    def test_registries_share_search_and_component_links_check_access(self):
        for view in ("metrics_catalogue", "component_catalogue"):
            r = self.client.get(reverse(view))
            self.assertContains(r, 'id="rxSearch"')
            self.assertContains(r, 'id="reportJump"')
            self.assertContains(r, 'data-count')
            self.assertContains(r, "js/report-search.js")
        key = "income_statement_v2"
        with patch.object(registry.get(key), "allows", return_value=False):
            self.assertNotContains(self.client.get(reverse("component_catalogue")),
                                   reverse("engine_report", args=[key]))

    def test_catalogue_matches_examples_and_measure_links_to_visible_sections(self):
        url = reverse("component_catalogue")
        page = self.client.get(url)
        self.assertNotContains(page, "No description available")
        self.assertContains(page, reverse("metrics_catalogue") + "#metric-fund_summary")
        self.assertContains(self.client.get(reverse("metrics_catalogue")), 'id="metric-fund_summary"')
        example = registry.get("treasurer_report")
        section = next(s for s in example.sections if s.key == "fund_summary")

        def examples(response):
            return next(e for items in response.context["by_category"].values()
                        for e in items if e["key"] == "fund_summary").get("examples", {})

        self.assertIn(example.key, examples(page))
        with patch.object(section, "visible_to", return_value=False):
            self.assertNotIn(example.key, examples(self.client.get(url)))

    def test_liability_commentary_matches_the_table_including_unreceipted_trust(self):
        import datetime as dt

        from cashbook.models import Accrual, Payable
        from giving.models import Transaction

        day = dt.date(2026, 12, 31)
        for fund, amount in [(self.tithe, "34.99"), (None, "10.25")]:
            Transaction.objects.create(
                date=day, department=fund, amount=Decimal(amount), direction="CREDIT",
                confirmed=True, channel="BANK", allocation_status="MANUAL" if fund else "REVIEW")
        Payable.objects.create(department=self.lcb, date=day, amount=Decimal("170"),
                               vendor="Hall supplier", description="Chairs", recorded_by=self.u)
        Accrual.objects.create(department=self.lcb, date=day, amount=Decimal("50"),
                               description="Water", recorded_by=self.u)
        statement = self.render("financial_position_v2", as_of=day)
        cells = self.kv(statement.sections[0])
        self.assertEqual(cells["TOTAL LIABILITIES"], Decimal("1965.24"))
        text = self.section(statement, "narrative_liability_position").extra["text"]
        self.assertIn("Total liabilities are KES 1,965.24.", text)
        self.assertIn("Trust funds payable amount to KES 1,734.99.", text)
        self.assertIn("Unallocated receipts amount to KES 10.25.", text)
