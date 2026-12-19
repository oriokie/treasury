"""Batch 3 — trust and remittance pages on the report registry: figures equal
the legacy pages' for the same dates, each renders, and each .xlsx carries the
expected headers and totals."""
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from cashbook.models import RemittanceBatch
from reports.registry_test_utils import RegistryCase

S, E = "2026-03-01", "2026-04-30"


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        RemittanceBatch.create_batch(total_amount=Decimal("300"),
                                     created_by=self.u)


class TrustTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("trust_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_trust"),
                                 {"start": S, "end": E}).context
        t = self.section(r, "trust_funds").total.cells
        self.assertEqual(t["to_remit"], legacy["total_to_remit"])
        self.assertEqual(t["unreceipted"], legacy["total_unreceipted"])
        self.assertEqual(t["total_liability"], legacy["total_liability"])
        self.assertEqual(t["remitted"], legacy["remitted_total"])
        self.assertEqual(t["collected"], Decimal("1700"))
        self.assertEqual(len(self.section(r, "remittance_batches").rows),
                         len(legacy["batches"]))

    def test_page_and_xlsx(self):
        self.assertPageRenders("trust_v2", start=S, end=E)
        ws = self.workbook("trust_v2", start=S, end=E).active
        self.assertHeader(ws, "Trust fund", "Collected", "Remitted")
        self.assertHeader(ws, "Batch", "Date", "Status")
        liability = self.section(self.render("trust_v2", start=S, end=E),
                                 "trust_funds").total.cells["total_liability"]
        self.assertTotal(ws, "TOTAL", liability)


class RemittanceTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("remittance_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_remittance"),
                                 {"start": S, "end": E}).context
        t = r.sections[0].total.cells
        self.assertEqual(t["to_remit"], legacy["total"])
        self.assertEqual(t["unreceipted"], legacy["total_unreceipted"])

    def test_page_and_xlsx(self):
        self.assertPageRenders("remittance_v2", start=S, end=E)
        ws = self.workbook("remittance_v2", start=S, end=E).active
        self.assertHeader(ws, "Trust fund", "Outstanding to remit (receipted)",
                          "Unreceipted (pending)")


class ConferenceTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("conference_v2", start=S, end=E)
        legacy = self.client.get(reverse("report_conference"),
                                 {"start": S, "end": E}).context
        t = r.sections[0].total.cells
        for k, v in legacy["totals"].items():
            self.assertEqual(t[k], v)

    def test_page_and_xlsx_match_legacy_download(self):
        import io
        import openpyxl
        self.assertPageRenders("conference_v2", start=S, end=E)
        ws = self.workbook("conference_v2", start=S, end=E).active
        self.assertHeader(ws, "Trust fund", "Collected", "Remitted",
                          "Outstanding to remit (receipted)",
                          "Unreceipted (pending)", "Total trust liability")
        legacy = openpyxl.load_workbook(io.BytesIO(self.client.get(
            reverse("report_conference"),
            {"start": S, "end": E, "export": "xlsx"}).content)).active
        legacy_total = self.find_row(legacy, "TOTAL")
        self.assertTotal(ws, "TOTAL", legacy_total[-1])


class RemittanceDashboardTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("remittance_dashboard_v2")
        legacy = self.client.get(reverse("remittance_dashboard")).context
        t = r.sections[0].total.cells
        self.assertEqual(t["outstanding"], legacy["total_outstanding"])
        self.assertEqual(t["collected"], legacy["total_collected"])
        self.assertEqual(t["remitted"], legacy["total_remitted"])
        self.assertEqual(t["unreceipted"], legacy["total_unreceipted"])
        self.assertEqual(t["days"], legacy["max_days"])
        self.assertIsNone(r.context.start)            # whole history

    def test_month_picker_matches_legacy(self):
        r = self.render("remittance_dashboard_v2", month="2026-03")
        legacy = self.client.get(reverse("remittance_dashboard"),
                                 {"month": "2026-03"}).context
        self.assertEqual(r.sections[0].total.cells["collected"],
                         legacy["total_collected"])
        self.assertEqual(legacy["total_collected"], Decimal("1000"))

    def test_page_and_xlsx(self):
        self.assertPageRenders("remittance_dashboard_v2")
        ws = self.workbook("remittance_dashboard_v2").active
        self.assertHeader(ws, "Trust fund", "Collected", "Remitted",
                          "Outstanding", "Unreceipted", "Days outstanding")
        self.assertTotal(ws, "TOTAL", self.render(
            "remittance_dashboard_v2").sections[0].total.cells["days"])
