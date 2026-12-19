"""Offering summary: custom remittance periods and Excel with signing block."""
import datetime as dt
import io
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import RemittanceDeadline
from core.roles import TREASURER
from departments.models import Department
from envelopes.models import Envelope


class EnvelopeSummaryPeriodTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("es_tr", password="x")
        self.u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.u)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.lcb = Department.objects.create(
            name="Local Church Budget", fund_type="LOCAL")
        # Sabbaths: 14 Nov 2026, 21 Nov, 28 Nov, 5 Dec, 12 Dec
        self._env(dt.date(2026, 11, 14), "A", tithe=100)
        self._env(dt.date(2026, 12, 5), "B", tithe=200, lcb=50)
        self._env(dt.date(2026, 12, 12), "C", tithe=300)

    def _env(self, date, receipt, tithe=0, lcb=0):
        e = Envelope.objects.create(
            date=date, receipt_no=receipt, contributor_name="Giver",
            channel="CASH", total=Decimal(tithe + lcb), recorded_by=self.u)
        if tithe:
            e.lines.create(department=self.tithe, amount=Decimal(tithe))
        if lcb:
            e.lines.create(department=self.lcb, amount=Decimal(lcb))
        return e

    def test_custom_range_spans_two_months(self):
        r = self.client.get(reverse("report_envelope_summary"), {
            "start": "2026-11-12", "end": "2026-12-12"}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "12 Nov 2026")
        self.assertContains(r, "12 Dec 2026")
        # All five covering Sabbaths appear as column headers
        for day in ("14 Nov", "21 Nov", "28 Nov", "05 Dec", "12 Dec"):
            self.assertContains(r, day)

    def test_pending_period_picker(self):
        d = RemittanceDeadline.objects.create(
            year=2026, period_month=11, deadline=dt.date(2026, 12, 15),
            label="November remittance", remitted=False)
        RemittanceDeadline.objects.create(
            year=2026, period_month=10, deadline=dt.date(2026, 11, 15),
            remitted=True)
        r = self.client.get(reverse("report_envelope_summary"),
                            {"pending": str(d.id)}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "November remittance")
        self.assertContains(r, "Pending remittance")
        # Remitted October must not appear in the picker
        self.assertNotContains(r, "October 2026")

    def test_xlsx_export_includes_signing_block(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.church_name = "Kahawa SDA"
        cfg.field_name = "Central Kenya"
        cfg.sig_treasurer = "Jane Treasurer"
        cfg.sig_pastor = "Pastor Paul"
        cfg.sig_elder = "Elder Eve"
        cfg.save()

        r = self.client.get(reverse("report_envelope_summary"), {
            "start": "2026-11-12", "end": "2026-12-12", "export": "xlsx"}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheet", r["Content-Type"])
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        ws = wb.active
        text = " ".join(
            str(cell) for row in ws.iter_rows(values_only=True)
            for cell in row if cell is not None)
        self.assertIn("Kahawa SDA", text)
        self.assertIn("Collection / Offering Summary", text)
        self.assertIn("Head Treasurer", text)
        self.assertIn("Jane Treasurer", text)
        self.assertIn("Pastor", text)
        self.assertIn("First Church Elder", text)
        self.assertIn("GRAND TOTAL", text)
        self.assertIn("Tithe", text)
