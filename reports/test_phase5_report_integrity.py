"""Audit regressions: exports must be literal data and report totals must tie."""
import csv
import datetime as dt
import io
import json
import re
from decimal import Decimal

import openpyxl
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from core.models import SiteConfig
from departments.models import Department, DevelopmentGroup
from giving.models import Transaction
from reports.exports import (XlColumn, XlTable, build_workbook, csv_response,
                             workbook_response, xlsx_response)
from reports.registry_test_utils import make_treasurer
from reports.services import balances


def _workbook(response):
    return openpyxl.load_workbook(io.BytesIO(response.content))


class LiteralExportTests(SimpleTestCase):
    def test_csv_formula_like_text_cannot_become_a_formula_but_money_is_numeric(self):
        payloads = ["=1+1", "+1+1", "-1+1", "@SUM(1)", "  =1+1",
                    "\t=1+1", "\r=1+1", "\n=1+1", "＝1+1"]
        response = csv_response("test.csv", ["=1+1", "Amount"],
                                [[p, Decimal("-12.50")] for p in payloads])
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0], ["'=1+1", "Amount"])
        self.assertEqual(rows[1:], [["'" + p, "-12.50"] for p in payloads])

    def test_legacy_xlsx_keeps_formula_like_data_as_exact_literal_text(self):
        response = xlsx_response(
            "test.xlsx", ["=1+1", "Amount"],
            [["=2+2", Decimal("-12.50")], ["#N/A", 1]],
            title="=3+3", church="=4+4")
        sheet = _workbook(response).active
        for ref, expected in {"A1": "=4+4", "A2": "=3+3", "A4": "=1+1",
                              "A5": "=2+2", "A6": "#N/A"}.items():
            self.assertEqual(sheet[ref].value, expected)
            self.assertEqual(sheet[ref].data_type, "s")
        self.assertEqual(sheet["B5"].value, -12.5)
        self.assertEqual(sheet["B5"].data_type, "n")

    def test_registry_workbook_preserves_iso_shaped_identifiers_and_dates(self):
        table = XlTable("=1+1",
                        [XlColumn("Note", "text"), XlColumn("Ref", "id"),
                         XlColumn("Date", "date")],
                        [["2026-03-14", "2026-03-15", "2026-03-16"]],
                        note="=2+2")
        wb = build_workbook([table])
        ws = _workbook(workbook_response(wb, "test.xlsx")).active
        self.assertEqual(ws["A1"].data_type, "s")
        self.assertEqual(ws["A3"].value, "2026-03-14")
        self.assertEqual(ws["B3"].value, "2026-03-15")
        self.assertEqual(ws["C3"].value, dt.datetime(2026, 3, 16))
        self.assertEqual(ws["A4"].data_type, "s")


class ReportPeriodValidationTests(SimpleTestCase):
    def test_invalid_year_or_month_falls_back_instead_of_raising(self):
        from core.utils import parse_period
        factory = RequestFactory()
        today = dt.date.today()
        fallback = (today.replace(day=1), today)
        for params in ({"year": "bad"}, {"year": "0"}, {"year": "10000"},
                       {"year": "2026", "month": "13"},
                       {"year": "2026", "month": "bad"}):
            with self.subTest(params=params):
                self.assertEqual(parse_period(factory.get("/", params)), fallback)

    def test_valid_month_uses_its_inclusive_last_day(self):
        from core.utils import parse_period
        req = RequestFactory().get("/", {"year": "2024", "month": "2"})
        self.assertEqual(parse_period(req),
                         (dt.date(2024, 2, 1), dt.date(2024, 2, 29)))


class ReportAuditIntegrationTests(TestCase):
    def setUp(self):
        self.u = make_treasurer("phase5_audit")
        self.client.force_login(self.u)

    def _credit(self, fund, day, amount, **kwargs):
        return Transaction.objects.create(
            date=day, department=fund, direction="CREDIT", channel="ENVELOPE",
            amount=Decimal(amount), confirmed=True, allocation_status="MANUAL",
            **kwargs)

    def _get(self, key, **params):
        response = self.client.get(reverse("engine_report", args=[key]), params)
        self.assertEqual(response.status_code, 200)
        return response

    def test_invalid_year_filter_and_mangled_remittance_id_do_not_500(self):
        self._get("monthly_v2", year="bad", month="13")
        self._get("envelope_summary_v2", year="10000", month="3", pending="²")

    def test_closed_trust_fund_is_reported_on_screen_and_in_workbook(self):
        fund = Department.objects.create(name="Closed trust", fund_type="TRUST")
        empty = Department.objects.create(name="Retired empty trust", fund_type="TRUST",
                                          status=Department.Status.CLOSED)
        self._credit(fund, dt.date(2026, 3, 14), "750")
        # A post already accepted before closure can finish after closure (and
        # a historical period can of course include a subsequently closed fund).
        fund.status = Department.Status.CLOSED
        fund.save()
        start, end = dt.date(2026, 4, 1), dt.date(2026, 4, 30)
        rows = {r["department"].id: r for r in balances.trust_summary(start, end)}
        self.assertEqual(rows[fund.id]["to_remit"], Decimal("750"))
        self.assertEqual(rows[fund.id]["collected"], Decimal(0))
        self.assertNotIn(empty.id, rows)
        response = self._get("trust_v2", start=start.isoformat(), end=end.isoformat())
        self.assertContains(response, "Closed trust")
        section = next(s for s in response.context["sections"] if s.key == "trust_funds")
        self.assertEqual(section.total.cells["to_remit"], Decimal("750"))
        ws = _workbook(self._get("trust_v2", start=start.isoformat(),
                                 end=end.isoformat(), export="xlsx")).active
        self.assertTrue(any(row[0].value == "Closed trust"
                            and any(c.value == 750 for c in row[1:])
                            for row in ws.iter_rows()))

    def test_development_detail_workbook_uses_report_period_and_excludes_financing(self):
        fund = Department.objects.create(name="Development", fund_type="LOCAL",
                                         category=Department.Category.DEVELOPMENT)
        group = DevelopmentGroup.objects.create(number=1, name="=1+1", target=Decimal("1000"),
                                                leader_name="=2+2")
        self._credit(fund, dt.date(2026, 2, 28), "500", dev_group=group)
        self._credit(fund, dt.date(2026, 3, 14), "250", dev_group=group, payer_name="=3+3")
        self._credit(fund, dt.date(2026, 3, 14), "800", dev_group=group,
                     excluded_from_income=True, payer_name="Loan proceeds")
        self._credit(fund, dt.date(2026, 4, 4), "100", dev_group=group)
        # A year/month filter does not put start/end in the URL. The workbook
        # must still use the resolved period, not all-time totals.
        filters = {"year": "2026", "month": "3"}
        response = self._get("dev_groups_v2", **filters)
        section = next(s for s in response.context["sections"]
                       if s.key == "dev_group_progress")
        self.assertEqual(section.total.cells["collected"], Decimal("250"))
        detail = self.client.get(section.rows[0].url)
        self.assertEqual(detail.status_code, 200)
        detail_section = next(s for s in detail.context["sections"]
                              if s.key == "dev_group_member_rows")
        self.assertEqual(detail_section.total.cells["total"], Decimal("250"))
        wb = _workbook(self._get("dev_groups_v2", export="detail", **filters))
        summary = wb["Summary"]
        self.assertEqual(summary["D2"].value, 250)
        self.assertEqual(summary["A2"].value, "=1+1")
        self.assertEqual(summary["A2"].data_type, "s")
        self.assertEqual(summary["B2"].data_type, "s")
        sheet = wb["G1"]
        self.assertEqual(sheet["A3"].value, "=3+3")
        self.assertEqual(sheet["A3"].data_type, "s")
        self.assertEqual(sheet["A4"].value, "TOTAL")
        self.assertEqual(sheet["D4"].value, 250)

    def test_formula_like_fund_name_is_literal_in_registry_csv_and_xlsx(self):
        fund = Department.objects.create(name="=1+1", fund_type="LOCAL",
                                         slug="literal-fund")
        self._credit(fund, dt.date(2026, 3, 14), "125")
        params = {"start": "2026-03-01", "end": "2026-03-31"}
        response = self._get("monthly_v2", export="csv", **params)
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertTrue(any(row and row[0] == "'=1+1" for row in rows))
        wb = _workbook(self._get("monthly_v2", export="xlsx", **params))
        cells = [c for ws in wb.worksheets for row in ws.iter_rows() for c in row
                 if c.value == "=1+1"]
        self.assertTrue(cells)
        self.assertTrue(all(c.data_type == "s" for c in cells))

    def test_registry_member_identifier_that_looks_like_date_stays_text(self):
        fund = Department.objects.create(name="Development", fund_type="LOCAL",
                                         category=Department.Category.DEVELOPMENT)
        group = DevelopmentGroup.objects.create(number=1, name="Group")
        self._credit(fund, dt.date(2026, 3, 14), "25", dev_group=group,
                     payer_name="2026-01-01")
        wb = _workbook(self._get("dev_group_members_v2", export="xlsx",
                                 group=group.pk, start="2026-03-01", end="2026-03-31"))
        cells = [c for ws in wb.worksheets for row in ws.iter_rows() for c in row
                 if c.value == "2026-01-01"]
        self.assertTrue(cells)
        self.assertTrue(all(c.data_type == "s" for c in cells))

    def test_signed_offering_workbook_treats_signatory_as_text(self):
        cfg = SiteConfig.get()
        cfg.sig_treasurer = "=1+1"
        cfg.save()
        wb = _workbook(self._get("envelope_summary_v2", export="xlsx",
                                 start="2026-03-01", end="2026-03-31"))
        cells = [c for row in wb.active.iter_rows() for c in row if c.value == "=1+1"]
        self.assertTrue(cells)
        self.assertTrue(all(c.data_type == "s" for c in cells))

    def test_chart_json_cannot_end_its_script_element(self):
        name = "</script><script>window.reportProbe=1</script>"
        fund = Department.objects.create(name=name, fund_type="LOCAL",
                                         slug="chart-fund", opening_balance=Decimal("9999"))
        self._credit(fund, dt.date(2026, 3, 14), "125")
        response = self._get("board_pack_demo", start="2026-03-01", end="2026-03-31")
        html = response.content.decode()
        self.assertNotIn(name, html)
        match = re.search(r'<script id="engine-charts" type="application/json">(.*?)</script>',
                          html, re.S)
        self.assertIsNotNone(match)
        charts = json.loads(match[1])
        self.assertIn(name, charts["chart_fund_balances"]["data"]["labels"])


class JournalReportsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from ledger.models import Account, JournalEntry, JournalLine
        cls.u = make_treasurer("journal_audit")
        cash = Account.objects.create(code="101", name="Audit cash", type="ASSET")
        revenue = Account.objects.create(code="401", name="Audit revenue", type="INCOME")
        entries = JournalEntry.objects.bulk_create([
            JournalEntry(date=dt.date(2026, 3, 14), source_type="manual",
                         memo=f"Journal test {i}", number=f"JV-AUDIT-{i:05d}")
            for i in range(2001)
        ])
        JournalLine.objects.bulk_create([
            line for en in entries for line in (
                JournalLine(entry=en, account=cash, debit=10),
                JournalLine(entry=en, account=revenue, credit=10))
        ])
        # The period filter still excludes out-of-period records.
        extra = JournalEntry.objects.create(date=dt.date(2026, 4, 1),
                                             source_type="manual",
                                             number="JV-AUDIT-OUT")
        JournalLine.objects.bulk_create([
            JournalLine(entry=extra, account=cash, debit=10),
            JournalLine(entry=extra, account=revenue, credit=10),
        ])

    def setUp(self):
        self.client.force_login(self.u)
        self.params = {"start": "2026-03-01", "end": "2026-03-31"}

    def test_complete_csv_and_xlsx_cover_more_than_2000_entries(self):
        url = reverse("journal")
        response = self.client.get(url, {**self.params, "export": "csv"})
        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(len(rows), 1 + 4002)
        self.assertEqual(rows[-1][0], "JV-AUDIT-00000")
        self.assertEqual(sum(Decimal(r[5]) for r in rows[1:]), Decimal("20010.00"))
        self.assertEqual(sum(Decimal(r[6]) for r in rows[1:]), Decimal("20010.00"))
        response = self.client.get(url, {**self.params, "export": "xlsx"})
        self.assertEqual(response.status_code, 200)
        sheet = _workbook(response).active
        data = [row for row in sheet.iter_rows(values_only=True)
                if str(row[0]).startswith("JV-AUDIT-")]
        self.assertEqual(len(data), 4002)
        self.assertEqual(data[-1][0], "JV-AUDIT-00000")
        self.assertNotIn("JV-AUDIT-OUT", {row[0] for row in data})

    def test_journal_screen_paginates_all_entries(self):
        response = self.client.get(reverse("journal"), self.params)
        self.assertContains(response, "Showing entries 1–200 of 2001")
        self.assertEqual(response.context["page_obj"].paginator.count, 2001)
        response = self.client.get(reverse("journal"), {**self.params, "page": "11"})
        self.assertContains(response, "JV-AUDIT-00000")
        self.assertContains(response, "Showing entries 2001–2001 of 2001")

    def test_journal_archive_round_trip_keeps_dates_but_resets_pagination(self):
        for source, target in (("journal", "journal_archive"), ("journal_archive", "journal")):
            with self.subTest(source=source):
                response = self.client.get(reverse(source), {"year": "2026", "month": "3", "page": "11"})
                self.assertContains(response,
                                    f'href="{reverse(target)}?start=2026-03-01&amp;end=2026-03-31"')
                for key in ("start", "end"):
                    self.assertContains(response, f'for="ledger-{key}"')
                    self.assertContains(response, f'id="ledger-{key}"', count=1)

    def test_journal_archive_preserves_navigation_beyond_old_500_limit(self):
        from django.utils import timezone
        from ledger.models import JournalEntryArchive
        JournalEntryArchive.objects.bulk_create([
            JournalEntryArchive(date=dt.date(2026, 3, 14), source_type="manual",
                                original_entry_id=i, original_number=f"OLD-{i:04d}",
                                original_created_at=timezone.now(), lines=[])
            for i in range(501)
        ])
        response = self.client.get(reverse("journal_archive"), {**self.params, "page": "3"})
        self.assertContains(response, "Showing archived entries 401–501 of 501")
        self.assertContains(response, "OLD-0000")
