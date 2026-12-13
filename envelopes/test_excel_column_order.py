"""Envelope Excel columns lead with Tithe, Combined Offering, Camp Meeting,
Development, Local Church Budget — rearrange only, posting unchanged."""
import datetime as dt
import io
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.roles import TREASURER
from departments.models import Department
from envelopes.models import Envelope
from giving.models import SplitComponent, SplitFund

SAB = dt.date(2026, 6, 6)


class EnvelopeExcelColumnOrderTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("ecol_tr", password="x")
        self.u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.u)

        self.youth = Department.objects.create(name="Youth", fund_type="LOCAL")
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.camp = Department.objects.create(name="Camp Meeting", fund_type="TRUST")
        self.dev = Department.objects.create(
            name="Development", fund_type="LOCAL", category="DEVELOPMENT")
        self.lcb = Department.objects.create(
            name="Local Church Budget", fund_type="LOCAL")
        self.trust_half = Department.objects.create(
            name="Combined Offering (Trust 50%)", fund_type="TRUST",
            category="OFFERING", selectable=False)
        self.local_half = Department.objects.create(
            name="Combined Offering (Local 50%)", fund_type="LOCAL",
            category="OFFERING", selectable=False)
        sf = SplitFund.objects.create(name="Combined Offering")
        SplitComponent.objects.create(
            split_fund=sf, department=self.trust_half, percent=50)
        SplitComponent.objects.create(
            split_fund=sf, department=self.local_half, percent=50)

        e = Envelope.objects.create(
            date=SAB, receipt_no="ORD-1", contributor_name="Member",
            channel="CASH", total=Decimal("600"), recorded_by=self.u)
        for dept, amt in (
            (self.youth, 50), (self.tithe, 100), (self.camp, 80),
            (self.dev, 70), (self.lcb, 60),
            (self.trust_half, 120), (self.local_half, 120),
        ):
            e.lines.create(department=dept, amount=Decimal(amt))

    def test_preferred_funds_lead_the_excel_columns(self):
        r = self.client.get(
            reverse("envelope_sabbath_excel") + f"?date={SAB.isoformat()}")
        self.assertEqual(r.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        header = next(
            row for row in wb.active.iter_rows(min_row=1, max_row=5, values_only=True)
            if row and row[0] == "No")
        # Drop meta columns; keep fund columns before Total
        funds = [h for h in header if h and h not in
                 ("No", "Contributor", "Receipt", "Channel", "Total")]
        preferred = ["Tithe", "Combined Offering", "Camp Meeting",
                     "Development", "Local Church Budget"]
        self.assertEqual(funds[:5], preferred)
        self.assertIn("Youth", funds)
        self.assertGreater(funds.index("Youth"), funds.index("Local Church Budget"))
