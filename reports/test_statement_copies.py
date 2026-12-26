"""A dated statement is reproducible without the live ledger."""
import datetime as dt
from decimal import Decimal
from unittest.mock import patch

from django.test import RequestFactory, TestCase
from django.urls import reverse

from core.reporting import registry
from core.utils import parse_period
from giving.models import Transaction
from reports.models import ReportSnapshot
from reports.registry_test_utils import RegistryCase
from reports.services import statement_copies as copies


class DatedStatementTests(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        self.url = reverse("engine_report", args=["income_statement_v2"])
        self.query = {"start": "2026-01-01", "end": "2026-12-31"}

    def test_december_bookmark_and_last_year_do_not_depend_on_current_month(self):
        req = RequestFactory().get("/", {"end": "2026-12-31"})
        self.assertEqual(parse_period(req), (dt.date(2026, 12, 1), dt.date(2026, 12, 31)))
        page = self.client.get(self.url, {"period": "previous_year"})
        year = dt.date.today().year - 1
        self.assertEqual(page.context["querystring"], f"start={year}-01-01&end={year}-12-31")
        self.assertContains(page, 'name="consolidated" value="0"')
        self.assertContains(page, "Save dated copy")

    def save(self, url, page):
        response = self.client.post(url + "?" + page.context["querystring"],
                                    {"reviewed": page.context["statement_review"]})
        self.assertEqual(response.status_code, 302)
        return response.url

    def test_review_then_save_all_supported_statements_and_print_without_recalculation(self):
        for key in sorted(copies.STATEMENTS):
            with self.subTest(key=key):
                url = reverse("engine_report", args=[key])
                page = self.client.get(url, self.query)
                self.assertContains(page, "Save dated copy")
                target = self.save(url, page)
                snap = ReportSnapshot.objects.filter(report_key=key).get()
                self.assertTrue(snap.finalised)
                self.assertEqual(snap.period_end, dt.date(2026, 12, 31))
                self.assertEqual(target, reverse("snapshot_statement", args=[snap.pk]))
                with patch.object(registry.get(key), "render", side_effect=AssertionError):
                    saved = self.client.get(target)
                self.assertContains(saved, "Print saved copy")
                self.assertNotContains(saved, "Save dated copy")
                self.assertNotContains(saved, "export=csv")
                self.assertEqual(len(saved.context["sections"]), len(page.context["sections"]))
                self.assertContains(self.client.get(reverse("snapshot_history")), target)

    def test_later_correction_neither_silently_changes_review_nor_overwrites_copy(self):
        first = self.client.get(self.url, self.query)
        saved = self.save(self.url, first)
        baseline = self.client.get(saved)
        self.assertContains(baseline, "550.00")
        Transaction.objects.create(date=dt.date(2026, 12, 31), direction="CREDIT",
                                   confirmed=True, department=self.lcb, channel="BANK",
                                   allocation_status="MANUAL", amount=Decimal("901.27"))
        self.assertContains(self.client.get(self.url, self.query), "1,451.27")
        self.assertEqual(self.save(self.url, first), self.url + "?" + first.context["querystring"])
        self.assertEqual(ReportSnapshot.objects.count(), 1)
        self.assertContains(self.client.get(saved), "550.00")
        self.assertNotContains(self.client.get(saved), "1,451.27")
        self.u.groups.clear()
        self.assertNotEqual(self.client.get(saved).status_code, 200)

    def test_early_copy_stays_marked_provisional_after_the_year_ends(self):
        query = {"start": "2090-01-01", "end": "2090-12-31"}
        page = self.client.get(self.url, query)
        self.assertContains(page, "Provisional.")
        self.assertContains(page, "after reconciliation")
        saved = self.save(self.url, page)
        with patch("reports.views.engine.timezone") as clock:
            clock.localdate.return_value = dt.date(2091, 1, 1)
            self.assertContains(self.client.get(saved), "saved before the period ended")
            self.assertNotContains(self.client.get(self.url, query), "Provisional.")

    def test_scope_authorisation_and_integrity(self):
        page = self.client.get(self.url, self.query)
        saved = self.save(self.url, page)
        pk = ReportSnapshot.objects.get().pk
        compare = reverse("snapshot_compare", args=[pk, pk])
        self.assertEqual(self.client.get(compare).status_code, 200)
        with patch.object(registry.get("income_statement_v2"), "allows", return_value=False):
            self.assertEqual(self.client.get(saved).status_code, 404)
            self.assertEqual(self.client.get(compare).status_code, 404)
            self.assertNotContains(self.client.get(reverse("snapshot_history")), "income_statement_v2")
            self.assertEqual(self.client.post(self.url, {}).status_code, 403)
        self.assertEqual(self.client.post(reverse("engine_report", args=["audit_log_v2"])).status_code, 403)
        ReportSnapshot.objects.update(payload={"statement": {"key": "income_statement_v2"}})
        self.assertEqual(self.client.get(compare).status_code, 404)
        self.assertEqual(self.client.get(saved).status_code, 404)

    def test_first_close_2026_and_january_2027_do_not_move_december(self):
        from core.models import PeriodLock, YearEndClose
        from reports.services.balances import department_summary
        from statements.models import BankReconciliation

        dec, jan = dt.date(2026, 12, 31), dt.date(2027, 1, 1)
        BankReconciliation.objects.create(statement_date=dec, created_by=self.u,
                                           bank_balance=Decimal("1500.02"),
                                           book_balance=Decimal("1500.02"))
        with patch("core.views.timezone.localdate", return_value=dec):
            res = self.client.post(reverse("controls"), {"action": "close_year", "close_year": 2026})
            self.assertEqual(res.status_code, 302)
        close = YearEndClose.objects.get(year=2026)
        self.assertEqual(PeriodLock.objects.filter(year=2026).count(), 12)
        before = {key: copies.capture(self.render(key, **self.query))["sections"]
                  for key in copies.STATEMENTS}
        Transaction.objects.create(date=jan, amount=Decimal("99.01"), department=self.lcb,
                                   direction="CREDIT", confirmed=True, channel="BANK",
                                   allocation_status="MANUAL")
        BankReconciliation.objects.create(statement_date=jan, created_by=self.u,
                                           bank_balance=Decimal("1599.03"),
                                           book_balance=Decimal("1599.03"))
        january = department_summary(jan, jan, consolidated=False)
        self.assertEqual(sum(row["opening"] for row in january), close.total_carried)
        self.assertEqual(sum(row["closing"] for row in january),
                         close.total_carried + Decimal("99.01"))
        for key, expected in before.items():
            with self.subTest(key=key):
                self.assertEqual(copies.capture(self.render(key, **self.query))["sections"], expected)
