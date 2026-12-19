"""Batch 2 — collections pages on the report registry.

For each report: the registry version's figures equal the legacy page's for
the same dates and filters, it renders, and its .xlsx opens with the expected
headers and totals."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from reports.registry_test_utils import RegistryCase
from reports.services import balances, envelope_reports, monthly

S, E = "2026-03-01", "2026-04-30"
S_D, E_D = dt.date(2026, 3, 1), dt.date(2026, 4, 30)


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()


class MonthlyTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("monthly_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_monthly"),
                                 {"start": S, "end": E}).context
        table = self.section(r, "fund_summary_table")
        for k in ("opening", "receipts", "expenses", "closing"):
            self.assertEqual(table.total.cells[k], legacy["totals"][k])
        head = self.kv(self.section(r, "monthly_headline"))
        self.assertEqual(head["Trust funds"], legacy["trust_total"])
        self.assertEqual(head["Local funds"], legacy["local_total"])
        self.assertEqual(len(table.rows), len(legacy["rows"]))

    def test_page_and_xlsx(self):
        self.assertPageRenders("monthly_v2", start=S, end=E)
        wb = self.workbook("monthly_v2", start=S, end=E)
        ws = wb.active
        self.assertHeader(ws, "Fund", "Type", "Opening", "Receipts",
                          "Expenses", "Closing")
        total = balances.totals(balances.department_summary(S_D, E_D))
        self.assertTotal(ws, "TOTAL", total["closing"])


class OfferingSummaryTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("offering_summary_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_offering"),
                                 {"start": S, "end": E}).context
        sec = r.sections[0]
        self.assertEqual(sec.total.cells["total"],
                         sum(x["total"] for x in legacy["rows"].values()))
        self.assertEqual(len(sec.columns), len(legacy["sabbaths"]) + 2)

    def test_page_and_xlsx(self):
        self.assertPageRenders("offering_summary_v2", start=S, end=E)
        ws = self.workbook("offering_summary_v2", start=S, end=E).active
        self.assertHeader(ws, "Fund", "07 Mar")
        self.assertTotal(ws, "TOTAL", Decimal("2250"))


class GivingByGroupTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("giving_by_group_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_by_group"),
                                 {"start": S, "end": E}).context
        sec = r.sections[0]
        self.assertEqual(sec.total.cells["total"], legacy["grand_total"])
        self.assertEqual([x.cells["group"] for x in sec.rows],
                         [x["group"] for x in legacy["rows"]])

    def test_page_and_xlsx(self):
        self.assertPageRenders("giving_by_group_v2", start=S, end=E)
        ws = self.workbook("giving_by_group_v2", start=S, end=E).active
        self.assertHeader(ws, "Group", "Total given")
        self.assertTotal(ws, "TOTAL", Decimal("1550"))


class TrustMonthlyTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("trust_monthly_v2", year="2026")
        legacy = monthly.trust_monthly(2026)
        sec = r.sections[0]
        self.assertEqual(sec.total.cells["total"], legacy["grand"])
        # the legacy page lists every trust account; the registry one only
        # those with collections — their figures agree account by account
        legacy_nonzero = {str(x["dept"]): x["total"] for x in legacy["rows"]
                          if x["total"]}
        self.assertEqual({x.cells["fund"]: x.cells["total"] for x in sec.rows},
                         legacy_nonzero)
        self.assertEqual(r.context.start, dt.date(2026, 1, 1))

    def test_page_and_xlsx(self):
        self.assertPageRenders("trust_monthly_v2", year="2026")
        ws = self.workbook("trust_monthly_v2", year="2026").active
        self.assertHeader(ws, "Trust account", "Jan 2026")
        self.assertTotal(ws, "TOTAL TRUST FUNDS", Decimal("1700"))


class CollectionsDetailTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("collections_detail_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_collections_detail"),
                                 {"start": S, "end": E}).context["d"]
        sec = self.section(r, "collections_by_fund")
        self.assertEqual(sec.total.cells["amount"], legacy["tot_collections"])
        self.assertEqual(sec.total.cells["n"], legacy["n_receipts"])
        head = self.kv(self.section(r, "collections_headline"))
        self.assertEqual(head["Trust funds"], legacy["tot_trust"])
        self.assertEqual(head["Net"], legacy["tot_net"])
        # and it reconciles to the collections summary, as the legacy does
        summary = monthly.collections_summary_period(S_D, E_D)
        self.assertEqual(head["Collections"], summary["totals"]["collections"])

    def test_page_and_xlsx(self):
        self.assertPageRenders("collections_detail_v2", start=S, end=E)
        ws = self.workbook("collections_detail_v2", start=S, end=E).active
        self.assertTotal(ws, "Trust funds — subtotal", Decimal("1700"))
        self.assertTotal(ws, "TOTAL COLLECTIONS", Decimal("2250"))


class EnvelopeSabbathTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("envelope_sabbath_v2", date="2026-03-07")
        legacy = envelope_reports.sabbath_statement(dt.date(2026, 3, 7))
        sec = self.section(r, "sabbath_envelopes")
        self.assertEqual(sec.total.cells["total"], legacy["grand_total"])
        self.assertEqual(len(sec.rows), len(legacy["rows"]))
        self.assertEqual(self.kv(self.section(r, "sabbath_totals"))["Trust funds"],
                         legacy["trust_total"])
        page = self.client.get(reverse("report_envelope_sabbath"),
                               {"date": "2026-03-07"}).context["d"]
        self.assertEqual(page["grand_total"], legacy["grand_total"])

    def test_page_and_xlsx(self):
        self.assertPageRenders("envelope_sabbath_v2", date="2026-03-07")
        ws = self.workbook("envelope_sabbath_v2", date="2026-03-07").active
        self.assertHeader(ws, "Receipt", "Contributor", "Tithe")
        self.assertTotal(ws, "TOTAL", Decimal("350"))


class PastorTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("pastor_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_pastor"),
                                 {"start": S, "end": E}).context
        head = self.kv(self.section(r, "pastor_headline"))
        self.assertEqual(head["Total giving"], legacy["total_income"]["receipts"])
        self.assertEqual(head["Tithe"], legacy["tithe"])
        self.assertEqual(head["Active members"], legacy["active_members"])
        self.assertEqual(head["Distinct givers"], legacy["givers"])
        self.assertEqual(self.section(r, "giving_by_group").total.cells["total"],
                         sum(legacy["by_group"].values()))
        self.assertEqual(self.section(r, "income_by_channel").total.cells["total"],
                         sum(x["total"] for x in legacy["by_channel"]))

    def test_page_and_xlsx(self):
        self.assertPageRenders("pastor_v2", start=S, end=E)
        ws = self.workbook("pastor_v2", start=S, end=E).active
        self.assertHeader(ws, "Channel", "Gifts", "Total")
        self.assertIsNotNone(self.find_row(ws, "Distinct givers", 2))
