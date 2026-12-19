"""Batch 3 — trust and remittance pages on the report registry: figures equal
the legacy pages' for the same dates, each renders, and each .xlsx carries the
expected headers and totals."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from cashbook.models import RemittanceBatch
from reports.registry_test_utils import RegistryCase
from reports.services import balances

S_D, E_D = dt.date(2026, 3, 1), dt.date(2026, 4, 30)

S, E = "2026-03-01", "2026-04-30"


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        RemittanceBatch.create_batch(total_amount=Decimal("300"),
                                     created_by=self.u)


class TrustTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("trust_v2", start=S, end=E)
        from reports.services.remittance import recent_batches
        t = balances.sum_columns(balances.trust_summary(S_D, E_D),   # retired page's
                                 *balances.TRUST_COLUMNS)
        legacy = {"total_to_remit": t["to_remit"], "total_unreceipted": t["unreceipted"],
                  "total_liability": t["total_liability"], "remitted_total": t["remitted"],
                  "batches": recent_batches(25)}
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
        t = balances.sum_columns(balances.trust_summary(S_D, E_D),   # retired page's
                                 "to_remit", "unreceipted")
        legacy = {"total": t["to_remit"], "total_unreceipted": t["unreceipted"]}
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
        legacy = {"totals": balances.sum_columns(   # the retired page's totals
            balances.trust_summary(S_D, E_D), *balances.TRUST_COLUMNS)}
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
        # the retired download's TOTAL row ended with the total trust liability
        t = balances.sum_columns(balances.trust_summary(S_D, E_D),
                                 *balances.TRUST_COLUMNS)
        self.assertTotal(ws, "TOTAL", t["total_liability"])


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
