"""Shared fixture and assertions for the registry-report equivalence tests.

Not a test module itself (no ``test_`` prefix): the batch test modules mix
:class:`RegistryCase` into their ``TestCase`` classes.
"""
import datetime as dt
import io
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import RequestFactory
from django.urls import reverse

from core.reporting import registry
from core.roles import TREASURER


def make_treasurer(name="reg_tr"):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
    return u


class RegistryCase:
    """Mixin: render a registry report, find its sections, download its Excel
    and read headers / totals back with openpyxl."""

    # ---- fixture --------------------------------------------------------
    def seed(self):
        """A small, varied ledger: trust + local funds, a sub-account,
        member and loose credits across two months, an expense, envelopes."""
        from cashbook.models import Expense
        from departments.models import Department
        from envelopes.models import Envelope
        from giving.models import Transaction
        from members.models import Member
        self.u = make_treasurer()
        self.client.force_login(self.u)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.lcb = Department.objects.create(name="Local Church Budget",
                                             fund_type="LOCAL")
        self.sub = Department.objects.create(name="LCB Hall", fund_type="LOCAL",
                                             parent=self.lcb)
        self.m1 = Member.objects.create(name="Ann Giver", phone="0700000001",
                                        group="YOUTH")
        self.m2 = Member.objects.create(name="Ben Giver", phone="0700000002",
                                        group="AMM")
        for d, dept, amt, member, channel in [
                (dt.date(2026, 3, 7), self.tithe, "1000", self.m1, "CASH"),
                (dt.date(2026, 3, 14), self.lcb, "400", self.m2, "CASH"),
                (dt.date(2026, 3, 21), self.sub, "150", self.m1, "BANK"),
                (dt.date(2026, 4, 4), self.tithe, "700", None, "CASH")]:
            Transaction.objects.create(
                date=d, amount=Decimal(amt), direction="CREDIT", confirmed=True,
                channel=channel, allocation_status="MANUAL", department=dept,
                member=member, payer_name="Loose giver" if not member else "")
        Expense.objects.create(date=dt.date(2026, 3, 20), department=self.lcb,
                               description="Hall", amount=Decimal("250"),
                               category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.u, claimant="Caretaker")
        for date, receipt, tithe, lcb in [(dt.date(2026, 3, 7), "E1", 100, 0),
                                          (dt.date(2026, 3, 7), "E2", 200, 50)]:
            e = Envelope.objects.create(
                date=date, receipt_no=receipt, contributor_name="Giver " + receipt,
                channel="CASH", total=Decimal(tithe + lcb), recorded_by=self.u)
            if tithe:
                e.lines.create(department=self.tithe, amount=Decimal(tithe))
            if lcb:
                e.lines.create(department=self.lcb, amount=Decimal(lcb))

    # ---- rendering ------------------------------------------------------
    def render(self, key, **query):
        req = RequestFactory().get("/", query)
        req.user = self.u
        return registry.get(key).render(req)

    @staticmethod
    def section(rendered, key):
        for s in rendered.sections:
            if s.key == key:
                return s
        raise AssertionError(f"no section {key!r} in "
                             f"{[s.key for s in rendered.sections]}")

    @staticmethod
    def kv(section):
        """A keyvalue section as {label: value}."""
        return {r.cells["label"]: r.cells["value"] for r in section.rows}

    def assertPageRenders(self, key, **query):
        url = reverse("engine_report", args=[key])
        r = self.client.get(url, query)
        self.assertEqual(r.status_code, 200, f"{key} page did not render")
        return r

    # ---- Excel ----------------------------------------------------------
    def workbook(self, key, **query):
        import openpyxl
        url = reverse("engine_report", args=[key])
        r = self.client.get(url, {**query, "export": "xlsx"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r["Content-Type"])
        return openpyxl.load_workbook(io.BytesIO(r.content))

    @staticmethod
    def find_row(ws, *values):
        """The first row (as a list of values) containing all ``values`` in
        order as consecutive cells."""
        values = list(values)
        for row in ws.iter_rows(values_only=True):
            row = list(row)
            for i in range(len(row) - len(values) + 1):
                if row[i:i + len(values)] == values:
                    return row
        return None

    def assertHeader(self, ws, *labels):
        self.assertIsNotNone(self.find_row(ws, *labels),
                             f"header {labels} not on sheet {ws.title}")

    def assertTotal(self, ws, label, value):
        """A row starting with ``label`` whose last number equals ``value``,
        styled bold."""
        for row in ws.iter_rows():
            texts = [c for c in row if c.value not in (None, "")]
            if texts and str(texts[0].value) == label:
                nums = [c.value for c in row
                        if isinstance(c.value, (int, float, Decimal))]
                self.assertTrue(nums, f"{label} row has no figures")
                self.assertAlmostEqual(float(nums[-1]), float(value), places=2)
                self.assertTrue(texts[0].font.bold, f"{label} row is not bold")
                return
        raise AssertionError(f"no {label!r} row on sheet {ws.title}")

    def assertSheets(self, wb, *names):
        for name in names:
            self.assertIn(name, wb.sheetnames)
