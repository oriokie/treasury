"""Console lifecycle decisions must agree with the persisted control records."""
import datetime as dt
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from billing.models import BillingSettings, Invoice, Payment
from billing.services import invoices, payments
from console.models import AuditEntry
from console.tests import PLATFORM, clean_control, make_staff, staff_client
from tenants import licensing, lookup
from tenants.models import Church, ChurchDomain, Licence, LicenceSettings, Plan


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class ConsoleLifecycleTests(TestCase):
    databases = {"control"}

    def setUp(self):
        clean_control()
        self.staff = make_staff()
        self.client = staff_client(self.staff)
        self.church = Church.objects.using("control").create(
            code="valley", name="Valley Community", db_name="unused-valley")
        self.host = "valley.example.test"
        ChurchDomain.objects.using("control").create(
            church=self.church, host=self.host, is_primary=True)
        self.plan = Plan.objects.using("control").create(
            code="standard", name="Standard", annual_price=12000, staff_user_limit=5)
        today = timezone.localdate()
        self.lic = Licence.objects.using("control").create(
            church=self.church, plan=self.plan, term="annual", price=12000,
            starts_on=today - dt.timedelta(days=100), ends_on=today + dt.timedelta(days=264),
            staff_user_limit=5, modules=["budget"])
        self.base = "/console/churches/valley/"
        self.addCleanup(lookup.clear)
        self.addCleanup(licensing.clear)

    def action(self, key, **data):
        return self.client.post(f"{self.base}do/{key}/", data)

    def test_missing_database_is_not_created_by_a_console_lookup(self):
        from console.models import SupportSession
        with TemporaryDirectory() as root, mock.patch("tenants.context.use") as use:
            path = Path(root) / "missing.sqlite3"
            self.church.db_name = str(path)
            self.church.save(using="control")
            with mock.patch.object(Church, "database_settings", return_value={
                    "ENGINE": "django.db.backends.sqlite3", "NAME": str(path)}):
                self.assertContains(self.client.get(self.base), "database could not be read")
                self.action("support", mode="view", reason="Wrong totals")
                self.action("support", mode="edit", reason="Correct entry")
                use.assert_not_called()
                self.assertFalse(SupportSession.objects.using("control").exists())
                self.assertFalse(path.exists())

    def test_contact_can_hold_multiple_emails_and_invalid_edits_are_atomic(self):
        from billing.models import ChurchBilling
        self.client.get(self.base)
        self.assertFalse(ChurchBilling.objects.using("control").exists())
        self.action("contact", email="treasurer@example.test, chair@example.test")
        self.action("contact", email="invalid", name="Changed")
        self.church.refresh_from_db()
        self.assertEqual(self.church.name, "Valley Community")
        self.assertEqual(ChurchBilling.for_church(self.church).email,
                         "treasurer@example.test,chair@example.test")

    def test_module_invoice_is_emailed_only_after_audit_commit(self):
        settings = BillingSettings.get()
        settings.module_prices = {"loans": {"annual": "100"}}
        settings.save(using="control")
        with mock.patch("billing.services.notify.send_invoice", return_value=1) as send:
            with self.captureOnCommitCallbacks(using="control", execute=True):
                self.action("modules", add=["loans"], reason="Board", invoice="1")
                send.assert_not_called()
            send.assert_called_once()

    def test_invalid_close_and_open_never_change_access(self):
        for action, status in [("suspend", Church.ACTIVE), ("reactivate", Church.SUSPENDED)]:
            self.church.status = status
            self.church.save(using="control")
            self.action(action, reason="  ")
            self.church.refresh_from_db()
            self.assertEqual(self.church.status, status)
        self.assertFalse(AuditEntry.objects.using("control").exists())

    def test_close_and_reopen_change_access_and_log_the_reason(self):
        self.assertEqual(lookup.church_for_host(self.host).status, Church.ACTIVE)
        for action, status, event in [("suspend", Church.SUSPENDED, "church.suspended"),
                                      ("reactivate", Church.ACTIVE, "church.reactivated")]:
            self.action(action, reason="Board vote")
            self.assertEqual(lookup.church_for_host(self.host).status, status)
            self.assertTrue(AuditEntry.objects.using("control").filter(
                action=event, staff=self.staff, church=self.church, detail="Board vote").exists())

    def test_erased_church_cannot_be_reassigned_or_erased_again(self):
        self.church.status = Church.ARCHIVED
        self.church.db_name = "erased:valley.sqlite3"
        self.church.save(using="control")
        self.church.domains.using("control").all().delete()
        response = self.client.get(self.base)
        self.assertContains(response, "Data deleted")
        for name in ("erase", "reactivate", "domain_add", "resend_setup", "training_create"):
            self.assertNotContains(response, f'do/{name}/')
        with mock.patch("console.provision.drop_database") as drop:
            self.action("erase", reason="Second click", confirm="valley")
            drop.assert_not_called()
        self.action("domain_add", host="reused.example.test")
        self.assertFalse(self.church.domains.using("control").exists())

    def test_reject_bad_or_reserved_domain_without_losing_primary(self):
        for host in ("domain with spaces.test", "church.example.test/page", PLATFORM):
            self.action("domain_add", host=host, primary="1")
        self.assertEqual(list(self.church.domains.using("control").values_list(
            "host", "is_primary")), [(self.host, True)])

    def test_change_of_primary_and_last_address_guard(self):
        self.action("domain_add", host="SECOND.example.test", primary="1")
        self.assertEqual(self.church.domains.using("control").get(is_primary=True).host,
                         "second.example.test")
        self.action("domain_remove", host="second.example.test")
        self.action("domain_remove", host=self.host)
        self.assertEqual(self.church.domains.using("control").get(is_primary=True).host,
                         self.host)

    def test_extend_cannot_report_a_date_earlier_than_existing_access(self):
        self.action("extend", reason="Board review", until=self.lic.ends_on.isoformat())
        self.lic.refresh_from_db()
        self.assertIsNone(self.lic.extended_until)
        self.assertFalse(self.lic.changes.using("control").exists())

    def test_each_licence_change_reaches_the_console_audit_log(self):
        until = self.lic.ends_on + dt.timedelta(days=10)
        self.action("extend", reason="Board review", until=until.isoformat())
        self.lic.refresh_from_db()
        self.assertEqual(self.lic.extended_until, until)
        self.assertEqual(self.lic.changes.using("control").get().reason, "Board review")
        self.assertTrue(AuditEntry.objects.using("control").filter(
            church=self.church, staff=self.staff, detail__contains="Board review").exists())

    def test_cancel_scheduled_module_removal_and_retain_after_renewal(self):
        self.action("modules", remove=["budget"], when="renewal", reason="Review")
        self.assertContains(self.client.get(self.base), "Keep at renewal")
        self.action("modules", add=["budget"], reason="Keep")
        self.action("renew", reason="Gift")
        self.lic.refresh_from_db()
        self.assertIn("budget", self.lic.modules)
        self.assertEqual(self.lic.remove_at_renewal, [])

    def test_invalid_term_or_inactive_plan_cannot_replace_current_licence(self):
        self.action("plan", plan=self.plan.pk, term="fortnight", reason="Review")
        self.lic.refresh_from_db()
        self.assertEqual(self.lic.term, "annual")
        self.plan.active = False
        self.plan.save(using="control")
        self.action("trial", plan=self.plan.pk, reason="Review")
        self.lic.refresh_from_db()
        self.assertEqual(self.lic.term, "annual")

    def test_invalid_limits_and_prices_never_replace_plan(self):
        for key, value in (("staff_user_limit", "-1"), ("annual_price", "12.345"),
                           ("annual_price", "NaN"), ("annual_price", "1,00"),
                           ("annual_price", "-1"), ("annual_price", "1e200")):
            with self.subTest(key=key, value=value):
                self.client.post("/console/plans/", {"plan": self.plan.pk, key: value})
                self.plan.refresh_from_db()
                self.assertEqual(self.plan.staff_user_limit, 5)
                self.assertEqual(self.plan.annual_price, 12000)

    def test_invalid_platform_timings_are_refused(self):
        ls = LicenceSettings.get()
        days = ls.trial_days
        for value in ("-1", "0", "99999999"):
            self.client.post("/console/plans/", {
                "action": "licence_settings", "trial_days": value, "expiring_days": "20",
                "grace_days": "10", "readonly_until_day": "30", "archive_after_days": "30"})
            ls.refresh_from_db()
            self.assertEqual(ls.trial_days, days)

    def test_invalid_module_prices_do_not_change_billing_settings(self):
        for value in ("-20", "NaN", "0.001"):
            self.client.post("/console/billing/settings/", {"module_loans_monthly": value})
            self.assertEqual(BillingSettings.get().module_prices, {})

    def invoice(self, church=None, number="INV-1"):
        return Invoice.objects.using("control").create(
            church=church or self.church, number=number, status=Invoice.SENT,
            total=Decimal("100"), due_date=timezone.localdate(), issue_date=timezone.localdate())

    def test_reused_reference_never_claims_a_payment_on_another_invoice(self):
        other = Church.objects.using("control").create(
            code="hills", name="Hill Chapel", db_name="unused-hills")
        paid, unpaid = self.invoice(), self.invoice(other, "INV-2")
        with mock.patch("billing.services.notify.send_receipt"):
            payments.record(method="bank", amount=100, reference="FT100", invoice=paid)
            response = self.client.post(f"/console/billing/invoices/{unpaid.pk}/pay/",
                                        {"method": "bank", "amount": "100",
                                         "reference": "FT100"}, follow=True)
        self.assertContains(response, "already recorded")
        self.assertFalse(AuditEntry.objects.using("control").filter(
            action="billing.invoice_pay", church=other).exists())
        unpaid.refresh_from_db()
        self.assertEqual(unpaid.amount_paid, 0)

    def test_cash_without_reference_or_form_token_cannot_duplicate(self):
        inv = self.invoice()
        with mock.patch("billing.services.notify.send_receipt"):
            for _ in range(2):
                self.client.post(f"/console/billing/invoices/{inv.pk}/pay/",
                                 {"method": "cash", "amount": "20", "received_by": "Clerk"})
        self.assertFalse(Payment.objects.using("control").exists())

    def test_stale_payment_on_void_invoice_does_not_become_unmatched(self):
        inv = self.invoice()
        invoices.void(inv, "Duplicate", by="Clerk")
        self.client.post(f"/console/billing/invoices/{inv.pk}/pay/",
                         {"method": "bank", "amount": "50", "reference": "FT102"})
        self.assertFalse(Payment.objects.using("control").exists())

    def test_half_cents_and_nonfinite_amounts_never_touch_the_balance(self):
        inv = self.invoice()
        with mock.patch("billing.services.notify.send_receipt"):
            for action in ("pay", "credit"):
                for value in ("1.001", "NaN", "Infinity", "1,00"):
                    with self.subTest(action=action, value=value):
                        self.client.post(f"/console/billing/invoices/{inv.pk}/{action}/",
                                         {"method": "bank", "reference": "FT101",
                                          "amount": value, "reason": "Correction"})
                        inv.refresh_from_db()
                        self.assertEqual(inv.balance, Decimal("100"))

    def test_unsent_invoice_can_be_retried_without_false_confirmation(self):
        with mock.patch("billing.services.notify.send_invoice", return_value=0):
            inv = invoices.raise_renewal(self.lic)
            self.assertIsNone(inv.sent_at)
            self.assertEqual(inv.status_label, "Issued")
            url = f"/console/billing/invoices/{inv.pk}/send/"
            self.assertContains(self.client.post(url, follow=True), "Email was not sent")
        with mock.patch("billing.services.notify.send_invoice", return_value=1):
            self.client.post(url)
        inv.refresh_from_db()
        self.assertIsNotNone(inv.sent_at)
        self.assertEqual(inv.status_label, "Sent")
        sent_at = inv.sent_at
        with mock.patch("billing.services.notify.send_invoice", return_value=0):
            self.assertContains(self.client.post(url, follow=True), "Email was not sent")
        inv.refresh_from_db()
        self.assertEqual(inv.sent_at, sent_at)

    def test_zero_email_recipients_does_not_mark_receipt_sent(self):
        inv = self.invoice()
        with mock.patch("billing.services.notify.recipients", return_value=([], [])), \
                mock.patch("billing.services.pdf.receipt_pdf", return_value=b"receipt"):
            pay = payments.record(method="bank", amount=50, reference="FT103", invoice=inv)
        pay.refresh_from_db()
        self.assertTrue(pay.receipt_number)
        self.assertIsNone(pay.receipt_sent_at)

    def test_invoice_pages_reach_oldest_result_and_keep_filters_and_totals(self):
        self.church.name = "Valley & Chapel"
        self.church.save(using="control")
        day = timezone.localdate()
        Invoice.objects.using("control").bulk_create([
            Invoice(church=self.church, status=Invoice.SENT, issue_date=day, due_date=day,
                    number=f"INV-DEMO-{i}", total=Decimal("2.50")) for i in range(301)])
        Invoice.objects.using("control").create(church=self.church, status=Invoice.VOID)
        other = Church.objects.using("control").create(
            code="hill", name="Hill Parish", db_name="unused-hill")
        self.invoice(other, "INV-OTHER")
        url = "/console/billing/?status=open&q=Valley+%26+Chapel"
        first = self.client.get(url)
        self.assertContains(first, "1–50 of 301")
        self.assertContains(first, "status=open&amp;q=Valley+%26+Chapel&amp;page=2")
        last = self.client.get(url + "&page=7")
        self.assertContains(last, "301–301 of 301")
        self.assertContains(last, "INV-DEMO-0")
        self.assertNotContains(last, "INV-OTHER")
        self.assertEqual(payments.outstanding_total(self.church), Decimal("752.50"))

    def test_payment_queue_and_history_have_independent_pages_and_full_counts(self):
        now = timezone.now()
        Payment.objects.using("control").bulk_create([
            Payment(method="bank", reference=f"FT-{i:03}", received_at=now, amount=2)
            for i in range(201)])
        url = "/console/billing/payments/?page=2&queue=5"
        response = self.client.get(url)
        self.assertContains(response, "201–201 of 201")
        self.assertContains(response, "51–100 of 201")
        self.assertContains(response, "FT-000", count=1)
        self.assertContains(response, "page=2&amp;queue=4")
        self.assertContains(response, "page=3&amp;queue=5")
        self.assertContains(self.client.get("/console/billing/"), "201 payments matched no invoice")
        pay = payments.unmatched().first()
        retry = self.client.post(url, {"payment": pay.pk, "invoice": "MISSING"})
        self.assertEqual(retry["Location"], url)
        self.assertEqual(payments.unmatched().count(), 201)

    def test_reminder_log_reaches_older_entries_in_stable_order(self):
        from billing.models import ReminderLog
        ReminderLog.objects.using("control").bulk_create([
            ReminderLog(church=self.church, licence_end=self.lic.ends_on, day=1,
                        channel="email", recipient=f"test{i}@example.test") for i in range(301)])
        ReminderLog.objects.using("control").update(sent_at=timezone.now())
        response = self.client.get("/console/billing/reminders/?page=7")
        self.assertContains(response, "301–301 of 301")
        self.assertContains(response, "test0@example.test")
        self.assertNotContains(response, "test1@example.test")

    def test_usage_reports_failures_and_pending_migrations_without_exposing_errors(self):
        from console.models import ChurchUsage
        for reachable, pending, message in [
                (True, 2, "Update this church on Releases"),
                (False, 0, "Could not refresh usage. Check the church on Health."),
                (True, 0, "Figures refreshed.")]:
            usage = ChurchUsage(church=self.church, reachable=reachable,
                                pending_migrations=pending, error="private diagnostics")
            with self.subTest(reachable=reachable, pending=pending), \
                    mock.patch("console.ops.measure", return_value=usage):
                response = self.client.post(self.base + "do/usage/", follow=True)
                self.assertContains(response, message)
                self.assertNotContains(response, "private diagnostics")
                if pending or not reachable:
                    self.assertNotContains(response, "Figures refreshed.")

    def test_only_a_successful_reset_can_reopen_an_interrupted_training_copy(self):
        training = Church.objects.using("control").create(
            code="practice", name="Practice", db_name="unused-practice",
            is_training=True, parent=self.church, status=Church.SUSPENDED)
        url = "/console/churches/practice/"
        page = self.client.get(url)
        self.assertNotContains(page, 'action="do/reactivate/"')
        self.assertContains(page, 'action="do/training_reset/"')
        self.client.post(url + "do/reactivate/", {"reason": "Try again"})
        training.refresh_from_db()
        self.assertEqual(training.status, Church.SUSPENDED)
        with mock.patch("tenants.training.reset", side_effect=RuntimeError("test failure")):
            reply = self.client.post(url + "do/training_reset/", follow=True)
        self.assertContains(reply, "Reset failed")
        self.assertTrue(AuditEntry.objects.filter(church=training,
                                                 action="training.reset_failed").exists())

    def test_failed_provisioning_cannot_be_opened_as_a_routine_reactivation(self):
        from console.models import ProvisionJob
        self.church.status = Church.SUSPENDED
        self.church.save(using="control")
        job = ProvisionJob.objects.using("control").create(
            church=self.church, code=self.church.code, church_name=self.church.name,
            host=self.host, status=ProvisionJob.FAILED, requested_by="edwin")
        response = self.client.get(self.base)
        self.assertContains(response, f"/console/jobs/{job.pk}/")
        self.assertNotContains(response, 'action="do/reactivate/"')
        self.action("reactivate", reason="Retry")
        self.church.refresh_from_db()
        self.assertEqual(self.church.status, Church.SUSPENDED)

    def test_local_payment_configuration_is_not_a_provider_rejection(self):
        with mock.patch("billing.services.mpesa._post") as send:
            result = self.client.post("/console/billing/settings/register-urls/", follow=True)
            send.assert_not_called()
        self.assertContains(result, "public address and callback token")
        self.assertNotContains(result, "Safaricom refused")

    def test_interrupted_registration_offers_a_safe_retry(self):
        with mock.patch("billing.services.mpesa.register_urls",
                        side_effect=TimeoutError("internal detail")):
            result = self.client.post("/console/billing/settings/register-urls/", follow=True)
        self.assertContains(result, "could not be confirmed")
        self.assertNotContains(result, "internal detail")
        self.assertFalse(AuditEntry.objects.filter(action="billing.register_urls").exists())

    def test_archiving_training_never_promises_a_final_backup(self):
        practice = Church.objects.using("control").create(
            code="practice", name="Practice", db_name="unused-practice",
            is_training=True, parent=self.church)
        with mock.patch("console.church_actions._final_backup") as backup:
            result = self.client.post("/console/churches/practice/do/archive/",
                                      {"reason": "Workshop ended"}, follow=True)
            backup.assert_not_called()
        self.assertContains(result, "No final backup was taken")
        practice.refresh_from_db()
        self.assertEqual(practice.status, Church.ARCHIVED)

    def test_detail_retry_does_not_migrate_an_archived_database(self):
        self.church.status = Church.ARCHIVED
        self.church.update_held = True
        self.church.save(using="control")
        with mock.patch("console.ops.migrate_church") as migrate:
            page = self.client.get(self.base)
            reply = self.client.post(self.base + "do/migrate/", follow=True)
            migrate.assert_not_called()
        self.assertNotContains(page, 'action="do/migrate/"')
        self.assertContains(reply, "Archived churches cannot be updated")

    def test_invalid_registration_name_changes_neither_name_nor_contact(self):
        from billing.models import ChurchBilling
        self.action("contact", email="before@example.test")
        for name in ("  ", "X" * 201):
            with self.subTest(name=name):
                self.action("contact", email="after@example.test", name=name)
                self.church.refresh_from_db()
                self.assertEqual(self.church.name, "Valley Community")
                self.assertEqual(ChurchBilling.for_church(self.church).email, "before@example.test")
