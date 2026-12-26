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
