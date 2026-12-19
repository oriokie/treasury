"""Registry versions of the Collections Summary and the Envelope Offering
Summary: they render, export, read their figures from registered metrics, and
agree with the legacy pages' services for the same dates."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import RequestFactory, TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.metrics import metrics
from core.reporting import registry
from core.roles import TREASURER
from departments.models import Department
from envelopes.models import Envelope
from giving.models import Transaction
from reports.services import envelope_reports, monthly


def _treasurer(name="rcr_tr"):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
    return u


class _Data(TestCase):
    def setUp(self):
        self.u = _treasurer()
        self.client.force_login(self.u)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.lcb = Department.objects.create(name="Local Church Budget",
                                             fund_type="LOCAL")
        # credits for the collections summary
        for d, dept, amt in [(dt.date(2026, 3, 7), self.tithe, "1000"),
                             (dt.date(2026, 3, 14), self.lcb, "400"),
                             (dt.date(2026, 4, 4), self.tithe, "700")]:
            Transaction.objects.create(
                date=d, amount=Decimal(amt), direction="CREDIT", confirmed=True,
                channel="CASH", allocation_status="MANUAL", department=dept)
        Expense.objects.create(date=dt.date(2026, 3, 20), department=self.lcb,
                               description="Hall", amount=Decimal("250"),
                               category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.u)
        # envelopes for the offering summary — Sabbaths in Nov/Dec 2026
        self._env(dt.date(2026, 11, 14), "A", tithe=100)
        self._env(dt.date(2026, 11, 28), "B", tithe=200, lcb=50)
        self._env(dt.date(2026, 12, 5), "C", tithe=300)

    def _env(self, date, receipt, tithe=0, lcb=0):
        e = Envelope.objects.create(
            date=date, receipt_no=receipt, contributor_name="Giver",
            channel="CASH", total=Decimal(tithe + lcb), recorded_by=self.u)
        if tithe:
            e.lines.create(department=self.tithe, amount=Decimal(tithe))
        if lcb:
            e.lines.create(department=self.lcb, amount=Decimal(lcb))
        return e

    def _render(self, key, **query):
        req = RequestFactory().get("/", query)
        req.user = self.u
        return registry.get(key).render(req)


class RegistrationTests(TestCase):
    def test_both_reports_are_registered(self):
        self.assertIsNotNone(registry.get("collections_summary_v2"))
        self.assertIsNotNone(registry.get("envelope_summary_v2"))

    def test_envelope_metric_is_registered_and_documented(self):
        self.assertTrue(metrics.has("envelope_offering_summary"))
        self.assertEqual(
            [p for p in metrics.validate_authoritative()
             if p[0] == "envelope_offering_summary"], [])

    def test_legacy_pages_still_exist(self):
        reverse("report_collections_summary")
        reverse("report_envelope_summary")


class CollectionsSummaryRegistryTests(_Data):
    def test_figures_match_the_legacy_service(self):
        rendered = self._render("collections_summary_v2",
                                start="2026-01-01", end="2026-12-31")
        sec = rendered.sections[0]
        legacy = monthly.collections_summary(2026)
        self.assertEqual([r.cells["collections"] for r in sec.rows],
                         [r["collections"] for r in legacy["rows"]])
        self.assertEqual(sec.total.cells["collections"], legacy["tot_collections"])
        self.assertEqual(sec.total.cells["trust"], legacy["tot_trust"])
        self.assertEqual(sec.total.cells["expenditure"], legacy["tot_expenditure"])
        self.assertEqual(sec.total.cells["net"], legacy["tot_net"])
        self.assertEqual(sec.total.cells["collections"], Decimal("2100"))
        self.assertEqual(sec.total.cells["expenditure"], Decimal("250"))

    def test_reads_through_the_registry(self):
        rendered = self._render("collections_summary_v2",
                                start="2026-03-01", end="2026-04-30")
        self.assertIn("collections_summary_monthly",
                      rendered.context.metrics_used())

    def test_month_drills_down_to_collections_detail(self):
        rendered = self._render("collections_summary_v2",
                                start="2026-03-01", end="2026-03-31")
        row = rendered.sections[0].rows[0]
        self.assertIn(reverse("report_collections_detail"), row.url)
        self.assertIn("start=2026-03-01", row.url)
        self.assertIn("end=2026-03-31", row.url)

    def test_defaults_to_year_to_date(self):
        rendered = self._render("collections_summary_v2")
        today = dt.date.today()
        self.assertEqual(rendered.context.start, dt.date(today.year, 1, 1))
        self.assertEqual(rendered.context.end, today)

    def test_page_and_exports(self):
        url = reverse("engine_report", args=["collections_summary_v2"])
        r = self.client.get(url, {"start": "2026-01-01", "end": "2026-12-31"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Collections by month")
        for fmt in ("csv", "xlsx"):
            r = self.client.get(url, {"start": "2026-01-01",
                                      "end": "2026-12-31", "export": fmt})
            self.assertEqual(r.status_code, 200, fmt)


class EnvelopeSummaryRegistryTests(_Data):
    def test_whole_month_matches_the_legacy_monthly_summary(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        legacy = envelope_reports.monthly_summary(2026, 11)
        trust, local, totals = rendered.sections
        # same Sabbath columns as the legacy page (fund + Saturdays + total)
        self.assertEqual(len(trust.columns), len(legacy["saturdays"]) + 2)
        self.assertEqual(trust.total.cells["total"], legacy["trust_total"])
        self.assertEqual(local.total.cells["total"], legacy["local_total"])
        self.assertEqual(trust.total.cells["total"], Decimal("300"))
        self.assertEqual(local.total.cells["total"], Decimal("50"))
        self.assertEqual(totals.rows[-1].cells["value"], Decimal("350"))

    def test_custom_range_matches_the_legacy_period_summary(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-12", end="2026-12-12")
        legacy = envelope_reports.period_summary(dt.date(2026, 11, 12),
                                                 dt.date(2026, 12, 12))
        trust = rendered.sections[0]
        self.assertEqual(len(trust.columns), len(legacy["saturdays"]) + 2)
        self.assertEqual(trust.total.cells["total"], legacy["trust_total"])
        self.assertEqual(trust.total.cells["total"], Decimal("600"))

    def test_reads_through_the_registry(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        self.assertIn("envelope_offering_summary",
                      rendered.context.metrics_used())

    def test_fund_drills_down_to_its_ledger(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        row = rendered.sections[0].rows[0]
        self.assertTrue(row.url.startswith(
            reverse("report_fund", args=[self.tithe.id]) + "?"))
        # November 2026's Sabbaths are 7–28 Nov: the ledger opens on the week
        # up to the first one through the last one
        self.assertIn("start=2026-11-01", row.url)
        self.assertIn("end=2026-11-28", row.url)

    def test_defaults_to_this_whole_month(self):
        rendered = self._render("envelope_summary_v2")
        today = dt.date.today()
        self.assertEqual(rendered.context.start, today.replace(day=1))
        self.assertEqual(rendered.context.end.month, today.month)
        self.assertEqual((rendered.context.end + dt.timedelta(days=1)).day, 1)

    def test_page_and_exports(self):
        url = reverse("engine_report", args=["envelope_summary_v2"])
        r = self.client.get(url, {"start": "2026-11-01", "end": "2026-11-30"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Trust funds")
        self.assertContains(r, "Local funds")
        for fmt in ("csv", "xlsx"):
            r = self.client.get(url, {"start": "2026-11-01",
                                      "end": "2026-11-30", "export": fmt})
            self.assertEqual(r.status_code, 200, fmt)


class PermissionTests(TestCase):
    def test_user_without_report_access_is_refused(self):
        u = User.objects.create_user("rcr_plain", password="x")
        self.client.force_login(u)
        for key in ("collections_summary_v2", "envelope_summary_v2"):
            r = self.client.get(reverse("engine_report", args=[key]))
            self.assertIn(r.status_code, (302, 403), key)
