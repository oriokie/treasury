"""Controls duplicates load on demand and use corrected offering logic (#6)."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase, Client
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.contrib.auth.models import User, Group

from departments.models import Department
from giving.models import Transaction
from members.models import Member
from core.views import _duplicate_offerings


class ControlsDuplicatesTests(TestCase):
    def setUp(self):
        u = User.objects.create_user("ct", password="x", is_superuser=True)
        u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.c = Client(); self.c.force_login(u)
        self.d = Department.objects.create(name="Tithe", fund_type="TRUST", category="TRUST")

    def _credit(self, channel, amount, name, day, ref="", core=None):
        return Transaction.objects.create(
            date=dt.date(2026, 6, day), channel=channel, direction="CREDIT",
            amount=Decimal(str(amount)), department=self.d, payer_name=name,
            reference=ref, allocation_status="MANUAL", confirmed=True, core_ref=core)

    def test_controls_page_does_not_run_scans(self):
        self._credit("BANK", 1000, "A B", 3, core="X1")
        with CaptureQueriesContext(connection) as ctx:
            r = self.c.get("/controls/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Run check", r.content.decode())
        self.assertLess(len(ctx.captured_queries), 60)

    def test_bank_plus_envelope_same_month_flagged(self):
        self._credit("BANK", 1000, "John Doe", 3, core="BK1")
        self._credit("ENVELOPE", 1000, "John Doe", 10)
        dups = _duplicate_offerings()
        self.assertTrue(any("bank + envelope" in d["by"] for d in dups))

    def test_shared_paybill_reference_not_flagged(self):
        # two distinct bank gifts sharing reference 'tithe' but unique receipts
        self._credit("BANK", 500, "Mary W", 4, ref="tithe", core="BK2")
        self._credit("BANK", 500, "Mary W", 5, ref="tithe", core="BK3")
        dups = _duplicate_offerings()
        self.assertFalse(any((d.get("payer") or "").upper() == "MARY W".upper()
                             and "bank + envelope" in d["by"] for d in dups))

    def test_on_demand_endpoints(self):
        self.assertEqual(self.c.get("/controls/check/expenses/").status_code, 200)
        self.assertEqual(self.c.get("/controls/check/offerings/").status_code, 200)

    def test_expense_scan_limits_period_and_excludes_rejections_and_different_payees(self):
        from cashbook.models import Expense
        args = dict(date=dt.date(2025, 5, 4), department=self.d, amount=1200,
                    description="Hall", recorded_by=User.objects.get(username="ct"), status="PAID")
        Expense.objects.create(**args, payee="Shop", voucher_no="Shop-1")
        Expense.objects.create(**args, payee="Shop  ", voucher_no="Shop-2")
        Expense.objects.create(**args, payee="Cafe", voucher_no="Cafe-1")
        Expense.objects.create(**dict(args, status="REJECTED"), payee="Shop", voucher_no="Shop-3")
        url = "/controls/check/expenses/"
        page = self.c.get(url, {"year": 2025})
        self.assertContains(page, "Shop-1")
        self.assertContains(page, "Shop-2")
        self.assertNotContains(page, "Shop-3")
        self.assertNotContains(page, "Cafe-1")
        self.assertNotContains(self.c.get(url, {"year": 2026}), "Shop-1")
        self.assertEqual(self.c.get(url, {"year": "bad"}).status_code, 400)

    def test_offerings_keep_cross_year_pairs(self):
        for when, channel in [(dt.date(2025, 12, 30), "BANK"), (dt.date(2026, 1, 2), "ENVELOPE")]:
            Transaction.objects.create(date=when, channel=channel, amount=87,
                                       department=self.d, payer_name="Year end", confirmed=True)
        for year in (2025, 2026):
            self.assertContains(self.c.get("/controls/check/offerings/", {"year": year}), "YEAR END")
        self.assertNotContains(self.c.get("/controls/check/offerings/", {"year": 2024}), "YEAR END")

    def test_only_the_selected_month_has_a_lock_action_and_keeps_its_note(self):
        from core.models import PeriodLock
        Transaction.objects.create(date=dt.date(2025, 2, 10), direction="DEBIT",
                                   channel="BANK", amount=83, allocation_status="REVIEW")
        page = self.c.get("/controls/", {"year": 2025, "checklist_month": 2, "close_year": 2024})
        self.assertContains(page, 'value="lock"', count=1)
        self.assertContains(page, "Lock February 2025")
        self.assertContains(page, "1 bank debit(s)")
        payload = {"year": 2025, "month": 2, "close_year": 2024}
        response = self.c.post("/controls/", dict(payload, action="lock", note="Reviewed"), follow=True)
        self.assertEqual(response.context["close_year"], 2024)
        self.assertEqual(response.context["checklist_month"], 2)
        self.assertContains(response, "Reviewed")
        self.assertContains(response, "1 of 12 locked")
        self.assertEqual(self.c.post("/controls/", dict(payload, action="oops")).status_code, 400)
        self.assertTrue(PeriodLock.objects.filter(year=2025, month=2).exists())
