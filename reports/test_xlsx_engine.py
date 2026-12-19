"""The shared Excel builder: every registry report and every legacy download
gets the heading, formats, totals, widths, frozen header and print setup
without per-report code."""
import datetime as dt
import io
from decimal import Decimal

import openpyxl
from django.test import SimpleTestCase, TestCase

from reports.exports import (MONEY_FMT, XlColumn, XlTable, build_workbook,
                             xlsx_response)
from reports.registry_test_utils import RegistryCase


def _load(resp):
    return openpyxl.load_workbook(io.BytesIO(resp.content))


class LegacyXlsxResponseTests(SimpleTestCase):
    """xlsx_response keeps its signature and layout (church, title, blank,
    header) and gains the shared formatting."""

    def setUp(self):
        self.wb = _load(xlsx_response(
            "x.xlsx", ["Date", "Fund", "Gifts", "Amount"],
            [["2026-03-07", "Tithe", 3, Decimal("1000.50")],
             [dt.date(2026, 3, 14), "LCB", 1, Decimal("-40")],
             ["", "TOTAL", 4, Decimal("960.50")]],
            title="Collections", church="Central Church"))
        self.ws = self.wb.active

    def test_layout_is_unchanged(self):
        self.assertEqual(self.ws["A1"].value, "Central Church")
        self.assertEqual(self.ws["A2"].value, "Collections")
        self.assertEqual([c.value for c in self.ws[4]],
                         ["Date", "Fund", "Gifts", "Amount"])

    def test_money_negatives_and_dates(self):
        self.assertEqual(self.ws["D5"].number_format, MONEY_FMT)
        self.assertIn("(", self.ws["D6"].number_format)
        self.assertIsInstance(self.ws["A5"].value, dt.datetime)   # ISO string
        self.assertIsInstance(self.ws["A6"].value, dt.datetime)
        self.assertEqual(self.ws["C5"].number_format, "#,##0")     # a count

    def test_total_row_is_bold_and_header_frozen(self):
        self.assertTrue(self.ws["B7"].font.bold)
        self.assertTrue(self.ws["D7"].font.bold)
        self.assertEqual(self.ws.freeze_panes, "A5")

    def test_widths_and_print_setup(self):
        self.assertGreaterEqual(self.ws.column_dimensions["B"].width, 8)
        self.assertEqual(self.ws.page_setup.fitToWidth, 1)
        self.assertTrue(self.ws.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual(self.ws.print_title_rows, "$4:$4")

    def test_row_highlight_still_supported(self):
        wb = _load(xlsx_response("x.xlsx", ["Name"], [["a"], ["b"]],
                                 row_highlight=[False, True]))
        self.assertEqual(wb.active["A3"].fill.fgColor.rgb[-6:], "F2E6D0")


class BuildWorkbookTests(SimpleTestCase):
    def _table(self, title, n):
        return XlTable(title, [XlColumn("Name"), XlColumn("Amount", "money")],
                       [[f"r{i}", Decimal(i)] for i in range(n)])

    def test_several_large_tables_get_a_sheet_each(self):
        wb = build_workbook([self._table("Receipts", 40),
                             self._table("Payments", 40)], title="T")
        self.assertEqual(wb.sheetnames, ["Receipts", "Payments"])
        self.assertEqual(wb["Receipts"]["A1"].value, "T")    # heading repeats

    def test_small_tables_share_one_sheet(self):
        wb = build_workbook([self._table("A", 3), self._table("B", 3)],
                            title="Short")
        self.assertEqual(wb.sheetnames, ["Short"])

    def test_wide_tables_print_landscape(self):
        cols = [XlColumn(f"C{i}") for i in range(10)]
        wb = build_workbook([XlTable("Wide", cols, [list(range(10))])])
        self.assertEqual(wb.active.page_setup.orientation, "landscape")


class RegistryWorkbookTests(RegistryCase, TestCase):
    """A registry report's workbook: heading with period and filters, a
    styled title and header per section, real numbers and bold totals."""

    def setUp(self):
        self.seed()

    def test_heading_sections_and_totals(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.church_name = "Central Church"
        cfg.save()
        wb = self.workbook("collections_detail_v2",
                           start="2026-03-01", end="2026-04-30")
        ws = wb.active
        self.assertEqual(ws["A1"].value, "Central Church")
        self.assertEqual(ws["A2"].value, "Collections detail")
        self.assertIn("01 March 2026", ws["A3"].value)
        self.assertIsNotNone(self.find_row(ws, "Summary"))
        self.assertHeader(ws, "Item", "Amount")          # never a blank header
        self.assertHeader(ws, "Fund", "Type", "Receipts", "Collected")
        self.assertTotal(ws, "TOTAL COLLECTIONS", Decimal("2250"))
        amount_cells = [c for row in ws.iter_rows() for c in row
                        if c.value == 2250]
        self.assertTrue(amount_cells)
        self.assertEqual(amount_cells[-1].number_format, MONEY_FMT)

    def test_filters_are_listed(self):
        wb = self.workbook("trust_monthly_v2", year="2026")
        self.assertIsNotNone(self.find_row(wb.active, "Year: 2026"))
