"""Report PDFs (core/reporting/pdf.py) and printed report pages: laid out
like a printed statement, figures in their column's own format, wide tables
on landscape paper, and every page saying what it is and which page it is."""
import datetime as dt
import io
from decimal import Decimal

from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import RequestFactory, TestCase
from django.urls import reverse
from pypdf import PdfReader

from core.reporting.context import ReportContext
from core.reporting.engine import Column, Report, RenderedReport, Row, SectionData
from core.reporting.pdf import fmt_value
from core.reporting.renderers import renderer_registry


def _rendered(sections, title="Fund statement", accounting=False):
    report = Report(key="pdftest", title=title, sections=[])
    report.accounting = accounting
    ctx = ReportContext.for_period(dt.date(2026, 1, 1), dt.date(2026, 12, 31),
                                   label=title)
    return RenderedReport(report=report, context=ctx, filters={}, sections=sections)


def _pdf(rendered, user=None):
    req = RequestFactory().get("/x")
    req.user = user or User(username="anon")
    resp = renderer_registry.get("pdf").render(rendered, church="Hillside Church",
                                               request=req)
    reader = PdfReader(io.BytesIO(resp.content))
    text = "\n".join(p.extract_text() or "" for p in reader.pages)
    return reader, text


class FormatTests(TestCase):
    def test_columns_keep_their_own_format(self):
        money = Column("a", "Amount", numeric=True)
        whole = Column("a", "Amount", numeric=True, places=0)
        count = Column("n", "Entries", numeric=True, fmt="count")
        pct = Column("p", "Share", numeric=True, fmt="percent")
        self.assertEqual(fmt_value(Decimal("1234.5"), money), "1,234.50")
        self.assertEqual(fmt_value(Decimal("1234.5"), whole), "1,234")
        self.assertEqual(fmt_value(12, count), "12")
        self.assertEqual(fmt_value(Decimal("61.04"), pct), "61.0%")
        self.assertEqual(fmt_value(Decimal("-5"), money), "-5.00")
        self.assertEqual(fmt_value(Decimal("-5"), money, accounting=True), "(5.00)")
        self.assertEqual(fmt_value(None, money), "")
        self.assertEqual(fmt_value("Tithe", Column("f", "Fund")), "Tithe")
        self.assertEqual(fmt_value(dt.date(2026, 3, 7), Column("d", "Date")), "07 Mar 2026")


class PdfTests(TestCase):
    def test_letterhead_table_and_page_furniture(self):
        user = User.objects.create_user("g", password="x", first_name="Grace",
                                        last_name="Mwangi")
        s = SectionData(
            key="t", title="Funds", kind="table",
            columns=[Column("fund", "Fund"), Column("n", "Entries", numeric=True, fmt="count"),
                     Column("amt", "Amount", numeric=True)],
            rows=[Row({"fund": "Tithe & offerings <main>", "n": 3, "amt": Decimal("1500")}),
                  Row({"fund": "Building", "n": 1, "amt": Decimal("-20")})],
            total=Row({"fund": "Total", "n": 4, "amt": Decimal("1480")}))
        reader, text = _pdf(_rendered([s]), user)
        self.assertIn("Hillside Church", text)
        self.assertIn("Fund statement", text)
        self.assertIn("Period: 01 January 2026 to 31 December 2026", text)
        self.assertIn("Tithe & offerings <main>", text)      # escaped, not markup
        self.assertIn("1,500.00", text)
        self.assertIn("-20.00", text)
        self.assertNotIn("3.00", text)                        # a count, not money
        self.assertIn("Page 1 of 1", text)
        self.assertIn("Printed", text)
        self.assertIn("Grace Mwangi", text)
        page = reader.pages[0].mediabox
        self.assertLess(float(page.width), float(page.height))  # portrait

    def test_a_wide_table_prints_landscape(self):
        cols = [Column("fund", "Fund")] + [Column(f"c{i}", f"Week {i}", numeric=True)
                                           for i in range(10)]
        s = SectionData(key="w", title="Sabbaths", kind="table", columns=cols,
                        rows=[Row({"fund": "Tithe", **{f"c{i}": i * 100 for i in range(10)}})])
        reader, _ = _pdf(_rendered([s]))
        page = reader.pages[0].mediabox
        self.assertGreater(float(page.width), float(page.height))

    def test_long_table_starts_on_the_first_page_and_repeats_its_header(self):
        rows = [Row({"d": f"Line {i}", "a": Decimal(i)}) for i in range(150)]
        s = SectionData(key="l", title="Cash book", kind="table",
                        columns=[Column("d", "Description"), Column("a", "Amount", numeric=True)],
                        rows=rows)
        reader, _ = _pdf(_rendered([s]))
        self.assertGreater(len(reader.pages), 2)
        first = reader.pages[0].extract_text()
        self.assertIn("Line 0", first)
        self.assertIn("Description", reader.pages[1].extract_text())
        self.assertIn(f"Page 2 of {len(reader.pages)}", reader.pages[1].extract_text())

    def test_keyvalue_kpi_and_accounting_negatives(self):
        kv = SectionData(key="k", title="Summary", kind="keyvalue", columns=[],
                         rows=[Row({"label": "Receipts", "value": Decimal("900")}),
                               Row({"label": "Net", "value": Decimal("-100")},
                                   meta={"level": "grand"})])
        kpi = SectionData(key="p", title="Headlines", kind="kpi", columns=[],
                          rows=[Row({"label": "Cash at bank", "value": Decimal("25000")})])
        _, text = _pdf(_rendered([kv, kpi], accounting=True))
        self.assertIn("(100.00)", text)
        self.assertIn("Cash at bank", text)
        self.assertIn("25,000", text)
        self.assertNotIn("25,000.00", text)               # KPI read to the shilling


class PrintPageTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_superuser("t", "t@example.org", "x")
        self.client.force_login(self.u)

    def test_printed_page_names_itself_and_numbers_its_pages(self):
        body = self.client.get(reverse("engine_report", args=["daily_v2"])).content.decode()
        self.assertIn('counter(page) " of " counter(pages)', body)
        self.assertIn("rpt-print-church", body)
        self.assertNotIn("size:A4 landscape", body)

    def test_print_link_opens_the_print_dialog(self):
        body = self.client.get(reverse("engine_report", args=["daily_v2"])
                               + "?print=1").content.decode()
        self.assertIn("window.print()", body)

    def test_css_str_escapes_for_a_css_string(self):
        out = Template("{% load treasury_extras %}{{ v|css_str }}").render(
            Context({"v": 'Treasurer\'s "Report" </style>'}))
        self.assertNotIn("'", out)
        self.assertNotIn('"', out)
        self.assertNotIn("</style>", out)
        self.assertIn("Treasurer\\27 s", out)


class PrintStylesheetTests(TestCase):
    """The print rules in app.css: the app's chrome must stay off paper."""

    def test_sidebar_toolbar_and_buttons_are_hidden_when_printing(self):
        import re
        from django.conf import settings
        css = (settings.BASE_DIR / "static" / "css" / "app.css").read_text()
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        blocks, at = [], css.find("@media print{")
        while at != -1:                          # each print block, braces matched
            start = at + len("@media print{")
            depth = 1
            i = start
            while depth:
                depth += {"{": 1, "}": -1}.get(css[i], 0)
                i += 1
            blocks.append(css[start:i - 1])
            at = css.find("@media print{", i)
        hidden = set()
        for block in blocks:
            for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block):
                if re.search(r"display:\s*none", body):
                    hidden.update(s.strip() for s in selectors.split(","))
        for chrome in (".sidebar", ".topbar", ".filters", ".btn", "form.toolbar",
                       ".rpt-actions", ".ask-ai-link"):
            self.assertIn(chrome, hidden)
        self.assertNotIn(".page-head", hidden)
