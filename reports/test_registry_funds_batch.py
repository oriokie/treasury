"""Batch 4 — fund ledger, fund members and development groups on the report
registry: figures equal the legacy pages' for the same fund / group / dates,
each renders, and each .xlsx carries the expected sheets, headers and totals.
The detailed development-groups workbook is the legacy one, cell for cell."""
import datetime as dt
import io
from decimal import Decimal

import openpyxl
from django.test import TestCase
from django.urls import reverse

from cashbook.models import FundTransfer
from departments.models import Department, DevelopmentGroup
from giving.models import Transaction
from reports.registry_test_utils import RegistryCase

S, E = "2026-03-01", "2026-04-30"


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        FundTransfer.objects.create(date=dt.date(2026, 3, 25), source=self.lcb,
                                    destination=self.tithe,
                                    amount=Decimal("30"), reason="Top-up",
                                    recorded_by=self.u)
        self.dev = Department.objects.create(
            name="Development", fund_type="LOCAL",
            category=Department.Category.DEVELOPMENT)
        self.g1 = DevelopmentGroup.objects.create(number=1, name="Alpha",
                                                  target=Decimal("1000"),
                                                  leader_name="Leader A")
        for amt, group, member in [("120", self.g1, self.m1),
                                   ("80", self.g1, self.m2),
                                   ("55", None, None)]:
            Transaction.objects.create(
                date=dt.date(2026, 3, 28), amount=Decimal(amt),
                direction="CREDIT", confirmed=True, channel="CASH",
                allocation_status="MANUAL", department=self.dev,
                dev_group=group, member=member, payer_name="Walk-in")


class FundLedgerTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("fund_ledger_v2", start=S, end=E, fund=self.lcb.id)
        from reports.services.fund_ledger import fund_ledger
        legacy = fund_ledger(self.lcb, dt.date(2026, 3, 1),   # the retired page's data
                             dt.date(2026, 4, 30))
        entries = self.section(r, "fund_ledger_entries")
        self.assertEqual(entries.total.cells["balance"], legacy["closing"])
        self.assertEqual(len(entries.rows), len(legacy["entries"]) + 1)
        self.assertEqual(entries.rows[0].cells["balance"], legacy["opening"])
        head = self.kv(self.section(r, "fund_ledger_summary"))
        self.assertEqual(head["Closing balance"], legacy["closing"])
        self.assertEqual(head["Combined closing"], legacy["combined_closing"])
        subs = self.section(r, "fund_subaccounts")
        self.assertEqual(subs.total.cells["closing"], legacy["subgroup_total"])

    def test_asks_for_a_fund(self):
        r = self.render("fund_ledger_v2", start=S, end=E)
        self.assertEqual(r.sections[0].kind, "info")

    def test_page_and_xlsx_match_legacy_closing(self):
        self.assertPageRenders("fund_ledger_v2", start=S, end=E, fund=self.lcb.id)
        ws = self.workbook("fund_ledger_v2", start=S, end=E,
                           fund=self.lcb.id).active
        self.assertHeader(ws, "ID", "Type", "Date", "Description", "Debit",
                          "Credit", "Balance")
        self.assertHeader(ws, "ID", "Subgroup", "Type", "Opening", "Receipts")
        self.assertIsNotNone(self.find_row(ws, "Fund: Local Church Budget"))
        from reports.services.fund_ledger import fund_ledger
        closing = fund_ledger(self.lcb, dt.date(2026, 3, 1),
                              dt.date(2026, 4, 30))["closing"]
        self.assertTotal(ws, "Closing balance", closing)
        dates = [c.value for row in ws.iter_rows() for c in row
                 if isinstance(c.value, dt.datetime)]
        self.assertTrue(dates)                    # real Excel dates


class FundMembersTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("fund_members_v2", start=S, end=E, fund=self.lcb.id)
        from reports.services.fund_ledger import fund_giving_by_member
        legacy = fund_giving_by_member(self.lcb, dt.date(2026, 3, 1),
                                       dt.date(2026, 4, 30))
        sec = self.section(r, "fund_members")
        self.assertEqual(sec.total.cells["total"], legacy["grand_total"])
        self.assertEqual(sec.total.cells["total"], Decimal("550"))  # incl. sub
        self.assertEqual([x.cells["name"] for x in sec.rows],
                         [m["name"] for m in legacy["members"]])

    def test_page_and_xlsx(self):
        self.assertPageRenders("fund_members_v2", start=S, end=E, fund=self.lcb.id)
        ws = self.workbook("fund_members_v2", start=S, end=E,
                           fund=self.lcb.id).active
        self.assertHeader(ws, "Member", "Gifts", "Total")
        self.assertTotal(ws, "TOTAL", Decimal("550"))


class DevGroupsTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("dev_groups_v2", start=S, end=E)
        from reports.services import balances
        from reports.services.devgroup_reports import unassigned_summary
        s_d, e_d = dt.date(2026, 3, 1), dt.date(2026, 4, 30)
        un = unassigned_summary()
        legacy = {"rows": balances.dev_group_progress(s_d, e_d),
                  "unassigned_count": un["count"], "unassigned_total": un["total"]}
        sec = self.section(r, "dev_group_progress")
        self.assertEqual(sec.total.cells["collected"],
                         sum(x["collected"] for x in legacy["rows"]))
        self.assertEqual(sec.total.cells["collected"], Decimal("200"))
        un = self.kv(self.section(r, "dev_unassigned"))
        self.assertEqual(un["Contributions"], legacy["unassigned_count"])
        self.assertEqual(un["Amount"], legacy["unassigned_total"])

    def test_page_and_xlsx(self):
        self.assertPageRenders("dev_groups_v2", start=S, end=E)
        ws = self.workbook("dev_groups_v2", start=S, end=E).active
        self.assertHeader(ws, "Group", "Collected", "Target",
                          "Balance to target", "% complete")
        self.assertIsNotNone(self.find_row(ws, "Contributions", 1))

    def test_detailed_workbook_is_the_legacy_one(self):
        url = reverse("engine_report", args=["dev_groups_v2"])
        new = self.client.get(url, {"export": "detail", "start": S, "end": E})
        from reports.services.devgroup_reports import DETAILED_FILENAME
        self.assertIn(DETAILED_FILENAME, new["Content-Disposition"])
        a = openpyxl.load_workbook(io.BytesIO(new.content))
        self.assertEqual(a.sheetnames, ["Summary", "G1"])
        # the old Excel link lands on the same workbook
        old = self.client.get(reverse("dev_groups_excel"), {"start": S, "end": E})
        self.assertRedirects(old, f"{url}?start={S}&end={E}&export=detail",
                             fetch_redirect_response=False)


class DevGroupMembersTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("dev_group_members_v2", start=S, end=E, group=self.g1.id)
        from reports.services import balances
        data = balances.dev_group_members(self.g1, dt.date(2026, 3, 1),
                                          dt.date(2026, 4, 30))
        legacy = {"rows": data["rows"], "grand_total": data["total"]}
        sec = r.sections[0]
        self.assertEqual(sec.total.cells["total"], legacy["grand_total"])
        self.assertEqual(len(sec.rows), len(legacy["rows"]))

    def test_page_and_xlsx(self):
        self.assertPageRenders("dev_group_members_v2", start=S, end=E,
                               group=self.g1.id)
        ws = self.workbook("dev_group_members_v2", start=S, end=E,
                           group=self.g1.id).active
        self.assertHeader(ws, "Member", "Phone", "Contributions", "Total")
        self.assertTotal(ws, "TOTAL", Decimal("200"))


class StaleSelectionTests(_Batch):
    """A bookmark to a fund or group that has since been deleted asks for a
    new choice instead of raising."""

    def test_stale_fund_and_group_ask_again(self):
        for key, query, section in (
                ("fund_ledger_v2", {"fund": 999999}, "fund_ledger_entries"),
                ("fund_members_v2", {"fund": 999999}, "fund_members"),
                ("dev_group_members_v2", {"group": 999999},
                 "dev_group_member_rows")):
            with self.subTest(key=key):
                self.assertPageRenders(key, start=S, end=E, **query)
                s = self.section(self.render(key, start=S, end=E, **query),
                                 section)
                self.assertEqual(s.kind, "info")
                self.assertIn("no longer exists", s.extra["text"])
