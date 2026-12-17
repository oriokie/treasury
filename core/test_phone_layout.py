"""Phone-width layout (G2).

A grid track of plain ``1fr`` cannot shrink below its widest table, and
``.main`` clips overflow, so on a phone the right-hand figures of the board
report and the Sabbath summary were cut off with no scroll bar. These pages
were checked at 390px wide; the tests keep the fixes in place.
"""
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

T = Path(settings.BASE_DIR) / "templates" / "reports"


class PhoneLayoutTests(SimpleTestCase):
    def test_board_report_columns_can_shrink(self):
        s = (T / "board_report.html").read_text()
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))", s)
        self.assertIn(".two-col{grid-template-columns:minmax(0,1fr)}", s)

    def test_sabbath_summary_scrolls_instead_of_clipping(self):
        s = (T / "envelope_sabbath.html").read_text()
        self.assertIn(".es-summary-grid{grid-template-columns:minmax(0,1fr)}", s)
        self.assertIn(".es-summary{overflow-x:auto", s)

    def test_monthly_report_tables_scroll_on_phones(self):
        s = (T / "monthly_treasurer.html").read_text()
        self.assertIn(".mtr .sec>.bd,.mtr details.appendix{overflow-x:auto", s)
