"""Operator-facing measures must describe what we know, including gaps."""
import datetime as dt
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.db import connections
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing.models import Invoice, Payment
from billing.services import reports
from console import ops, overview, offsite_copy
from console.models import ChurchUsage, MigrationRun, PlatformSettings, ProvisionJob
from console.test_offsite_copy import ControlCase, FakeS3, Kind, S3_DETAILS
from console.tests import PLATFORM, clean_control, make_staff, staff_client
from tenants.models import Church, Licence


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class VisibilityTests(ControlCase):

    def setUp(self):
        clean_control()
        self.console = staff_client(make_staff())
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(mock.patch.object(ops, "BACKUP_ROOT", self.root))
        self.ps = PlatformSettings.get()
        self.ps.last_jobs_run = self.ps.last_billing_daily = timezone.now()
        self.ps.save(using="control")

    def church(self, code="harbour", **kw):
        return Church.objects.using("control").create(
            code=code, name=f"{code.title()} Community Church",
            db_name=str(self.root / f"{code}.sqlite3"), **kw)

    def test_local_month_boundaries_and_future_activity(self):
        today = dt.date(2026, 6, 15)
        church = self.church()
        inv = Invoice.objects.using("control").create(
            number="TEST-01", church=church, total=100, amount_paid=100,
            status=Invoice.PAID, issue_date=today)
        Invoice.objects.using("control").create(
            number="TEST-02", church=church, total=1000,
            status=Invoice.SENT, issue_date=today + dt.timedelta(days=1))
        for stamp, amount in [(dt.datetime(2026, 6, 1, 0, 30), 75),
                              (dt.datetime(2026, 6, 16, 12), 25)]:
            Payment.objects.using("control").create(
                church=church, invoice=inv, method="bank", amount=amount,
                received_at=timezone.make_aware(stamp))
        ctx = overview.context(today)
        self.assertEqual(ctx["income"], 75)
        self.assertEqual(ctx["income_year"], 75)
        self.assertEqual(ctx["ways"][0]["amount"], 75)
        self.assertEqual(ctx["money"]["billed"], 100)
        self.assertEqual(ctx["owed"], 0)
        self.assertEqual(reports.income_by_month(today=today)[-2]["received"], 0)

    def test_unmeasured_incomplete_and_stale_counts_do_not_look_current(self):
        self.church("sunrise")
        church = self.church()
        response = self.console.get("/console/")
        self.assertNotContains(response, "Everything is running")
        self.assertContains(response, "not checked")
        ChurchUsage.objects.using("control").create(
            church=church, reachable=True, pending_migrations=2, transactions_month=7,
            measured_at=timezone.now() - dt.timedelta(days=40))
        ctx = overview.context()
        self.assertEqual(ctx["gifts"], 0)
        self.assertEqual(ctx["work"]["rows"], [])
        self.assertIn("Updates", [s["name"] for s in ctx["down"]])
        self.assertContains(self.console.get("/console/"), "Check usage")

    def test_archived_church_is_absent_from_current_operational_lists(self):
        church = self.church(status=Church.ARCHIVED, update_held=True)
        Licence.objects.using("control").create(
            church=church, term="annual", starts_on=timezone.localdate(),
            ends_on=timezone.localdate()+dt.timedelta(days=8), price=1000)
        self.assertFalse(overview.context()["todo"])
        self.assertFalse(reports.ending())
        self.assertEqual(reports.per_plan_and_module(), ([], []))

    def test_old_provisioning_failure_cannot_disappear_behind_ten_new_jobs(self):
        for i in range(11):
            ProvisionJob.objects.using("control").create(
                code=f"job{i}", church_name=f"River {i}", host=f"job{i}.example.test",
                status=ProvisionJob.PENDING if i else ProvisionJob.FAILED,
                treasurer_name="Mary", treasurer_email="mary@example.test")
        self.assertContains(self.console.get("/console/"), "Setting up River 0 failed")

    def test_missing_sqlite_file_is_reported_and_never_created(self):
        church = self.church()
        with self.settings(TREASURY_MULTI_CHURCH=True):
            # A read-only check must not let SQLite create the missing file.
            with mock.patch.object(ops, "_newest_backup", return_value=timezone.now()):
                checks = {c["name"]: c for c in ops.health()}
            self.assertFalse(checks["Harbour Community Church (harbour)"]["ok"])
            self.assertIn("unreachable", checks["Harbour Community Church (harbour)"]["detail"])
            self.assertFalse(Path(church.db_name).exists())

    def test_measurement_failure_keeps_old_timestamp_and_does_not_create_a_database(self):
        church = self.church()
        old = timezone.now() - dt.timedelta(days=35)
        ChurchUsage.objects.using("control").create(
            church=church, measured_at=old, transactions_month=100)
        with self.assertLogs("console.ops", level="ERROR"):
            result = ops.measure(church)
        self.assertFalse(result.reachable)
        self.assertEqual(result.measured_at, old)
        self.assertFalse(Path(church.db_name).exists())
        self.assertEqual(overview.context()["gifts"], 0)

    def test_first_failed_or_deferred_count_is_not_a_zero_measurement(self):
        church = self.church()
        with self.assertLogs("console.ops", level="ERROR"):
            ops.measure(church)
        another = self.church("ridge")
        row = ChurchUsage.objects.using("control").create(
            church=another, pending_migrations=1, measured_at=timezone.now())
        ctx = overview.context()
        self.assertEqual((ctx["measured_count"], ctx["month_count"]), (0, 0))
        self.assertEqual(ctx["work"]["rows"], [])
        self.assertContains(self.console.get("/console/"), "Not counted yet")
        row.pending_migrations = 0
        row.save(using="control")
        self.assertEqual(overview.context()["measured_count"], 1)
        self.assertContains(self.console.get("/console/releases/"), "Usage from")

    def test_interrupted_measurement_does_not_overwrite_a_previous_count(self):
        church = self.church()
        old = timezone.now() - dt.timedelta(days=2)
        ChurchUsage.objects.using("control").create(
            church=church, measured_at=old, office_users=2, members=10)
        with (mock.patch.object(ops, "_require_existing_database"),
              mock.patch("tenants.context.use"),
              mock.patch.object(ops, "pending_migrations", return_value=0),
              mock.patch("tenants.licensing.staff_users") as staff,
              mock.patch("tenants.licensing.member_count", side_effect=OSError("test only")),
              self.assertLogs("console.ops", level="ERROR")):
            staff.return_value.count.return_value = 5
            result = ops.measure(church)
        self.assertFalse(result.reachable)
        self.assertTrue(result.has_snapshot)
        self.assertEqual((result.office_users, result.members, result.measured_at), (2, 10, old))

    def test_church_pages_disclose_missing_historical_and_zero_counts(self):
        church = self.church()
        row = ChurchUsage.objects.using("control").create(
            church=church, reachable=False, measured_at=timezone.now())
        with (mock.patch("console.people.office_users", return_value=[]),
              mock.patch("console.support.church_grant", return_value=None)):
            url = "/console/churches/harbour/"
            self.assertContains(self.console.get("/console/churches/"), "Not measured")
            page = self.console.get(url)
            self.assertContains(page, "Could not be measured")
            self.assertNotContains(page, "Gifts this month")
            row.reachable, row.pending_migrations = True, 1
            row.save(using="control")
            self.assertContains(self.console.get(url), "Update this church")
            row.pending_migrations = 0
            row.measured_at = timezone.now() - dt.timedelta(days=40)
            row.transactions_month = 45
            row.save(using="control")
            page = self.console.get(url)
            self.assertContains(page, "Last measured")
            self.assertContains(page, "Gifts in ")
            self.assertNotContains(page, "Gifts this month")
            row.measured_at, row.transactions_month = timezone.now(), 0
            row.save(using="control")
            self.assertContains(self.console.get(url), "Gifts this month</dt><dd>0")
            self.assertNotContains(self.console.get("/console/churches/"), "Not measured")

    def test_empty_database_is_not_healthy(self):
        church = self.church()
        Path(church.db_name).touch()
        checks = {c["name"]: c for c in ops.health()}
        check = checks["Harbour Community Church (harbour)"]
        self.assertFalse(check["ok"])
        self.assertIn("schema", check["detail"])
        self.assertEqual(check["url"], "/console/releases/")

    def test_empty_files_are_not_proof_of_a_backup(self):
        file = self.root / "control" / "treasury-control-20261225.sql.enc"
        file.parent.mkdir()
        file.touch()
        checks = {c["name"]: c for c in ops.health()}
        self.assertFalse(checks["Backup of the list of churches"]["ok"])
        church = self.church()
        (self.root / church.code).mkdir()
        (self.root / church.code / "treasury-backup-20261225.sqlite3.enc").touch()
        self.assertIsNone(ops._newest_backup(church))

    def test_unreadable_backup_directory_does_not_stop_the_health_page(self):
        control = self.root / "control"
        control.mkdir()
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            page = self.console.get("/console/health/")
        self.assertContains(page, "Cannot inspect backups")
        self.assertContains(page, "Monthly test restore")

    def test_manual_health_check_reports_mail_delivery_and_does_not_suppress_retries(self):
        url = "/console/health/"
        with mock.patch("django.core.mail.send_mail") as send:
            self.assertContains(self.console.post(url, follow=True), "No alert address")
            send.assert_not_called()
            self.ps.alert_email = "duty@example.test"
            self.ps.save(using="control")
            send.return_value = 0
            response = self.console.post(url, follow=True)
            self.assertContains(response, "could not be sent")
            self.assertIsNone(PlatformSettings.get().last_health_alert)
            send.return_value = 1
            response = self.console.post(url, follow=True)
            self.assertContains(response, "Alert sent")
            self.assertIsNotNone(PlatformSettings.get().last_health_alert)
            send.side_effect = OSError("test only")
            with self.assertLogs("console.ops", level="ERROR"):
                response = self.console.post(url, follow=True)
            self.assertContains(response, "could not be sent")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_console_email_fallback_does_not_report_a_sent_alert(self):
        self.ps.alert_email = "duty@example.test"
        self.ps.save(using="control")
        with mock.patch("django.core.mail.send_mail") as send:
            response = self.console.post("/console/health/", follow=True)
        self.assertContains(response, "Outgoing email is not configured")
        send.assert_not_called()
        self.assertIsNone(PlatformSettings.get().last_health_alert)

    def test_archived_church_cannot_be_migrated_from_a_stale_list(self):
        church = self.church(status=Church.ARCHIVED)
        with mock.patch.object(ops, "migrate_church") as migrate:
            response = self.console.post("/console/releases/",
                                         {"action": "migrate", "code": church.code}, follow=True)
        self.assertContains(response, "Archived churches cannot be updated")
        migrate.assert_not_called()

    def test_releases_do_not_read_two_queries_per_church(self):
        for i in range(7):
            church = self.church(f"church{i}")
            MigrationRun.objects.using("control").create(
                church=church, version="1.0", ok=True)
            MigrationRun.objects.using("control").create(
                church=church, version="1.1", ok=False)
        with CaptureQueriesContext(connections["control"]) as queries:
            rows = ops.release_status()
            self.assertTrue(all(r["last"].version == "1.1" and
                                r["last_ok"].version == "1.0" for r in rows))
        self.assertLessEqual(len(queries), 4)

    def test_change_of_backup_destination_cannot_reuse_previous_success(self):
        with mock.patch.dict(offsite_copy.DESTINATIONS, {Kind.S3: FakeS3}):
            offsite_copy.save(self.ps, Kind.S3, S3_DETAILS)
            self.ps.last_offsite_copy = timezone.now()
            self.ps.last_offsite_ok = True
            self.ps.last_offsite_detail = "3 sent"
            self.ps.save(using="control")
            offsite_copy.save(self.ps, Kind.S3, {**S3_DETAILS, "secret_key": "changed"})
            self.assertTrue(offsite_copy.health(PlatformSettings.get())[0])
            offsite_copy.save(self.ps, Kind.S3, {**S3_DETAILS, "bucket": "new-bucket"})
        self.assertFalse(offsite_copy.health(PlatformSettings.get())[0])


class GiftCountTests(TestCase):
    def test_monthly_gifts_count_receipt_lines_not_debits_reversals_or_future_rows(self):
        from giving.models import Transaction
        today = timezone.localdate()
        for values in ({}, {"direction": "DEBIT"}, {"is_reversed": True},
                       {"is_reversal": True}, {"excluded_from_income": True},
                       {"confirmed": False}, {"is_banking": True},
                       {"date": today + dt.timedelta(days=1)}):
            Transaction.objects.create(**{"date": today, "amount": Decimal("25.00"),
                                          "channel": "BANK", **values})
        self.assertEqual(ops.monthly_gifts(today), 1)
