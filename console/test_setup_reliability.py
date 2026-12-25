"""Operational regressions for starting a church and handing it over."""
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, override_settings
from django.utils import timezone

from console import church_actions, onboarding, provision, signup
from console.models import AuditEntry, PlatformSettings, ProvisionJob, SetupStep, Signup
from console.tests import PLATFORM, PlatformCase
from tenants import context
from tenants.models import Church


class SetupReliabilityTests(PlatformCase):
    def job(self, **kw):
        data = dict(code="hill", church_name="Hill SDA", host="hill.example.test",
                    licence="trial", plan=self.plan, treasurer_name="Alex",
                    treasurer_email="alex@hill.example", requested_by=self.staff.username)
        return ProvisionJob.objects.using("control").create(**{**data, **kw})

    def check(self, **kw):
        data = dict(step="church", church_name="Hill SDA", code="hill")
        return self.console.post("/console/churches/new/check/", {**data, **kw}).json()["errors"]

    def test_reject_bad_dns_labels_urls_and_the_platforms_own_host(self):
        for host in ("https://hill.example.test/", "hill.example.test/path",
                     "a..example.test", "hill-.example.test", PLATFORM.upper()):
            with self.subTest(host=host):
                self.assertIn("host", self.check(host=host))
        self.assertIn("code", self.check(code="hill-"))
        self.assertEqual(self.check(host="Hill.EXAMPLE.TEST."), {})

    def test_another_job_cannot_reserve_the_same_host_under_a_different_code(self):
        self.job()
        self.assertTrue(self.check(code="valley", host="HILL.example.test"))

    def test_wizard_shows_monthly_plan_terms_instead_of_no_price(self):
        self.plan.monthly_price, self.plan.annual_price = 1800, 0
        self.plan.save(using="control")
        self.assertContains(self.console.get("/console/churches/new/"), "KES 1,800 a month")

    def test_retry_cannot_remove_an_unrelated_suspended_church(self):
        church, _ = self.new_church()
        church.status = Church.SUSPENDED
        church.save(using="control")
        failed = self.job(code=church.code, status=ProvisionJob.FAILED)
        with mock.patch.object(provision, "drop_database") as drop:
            with self.assertRaises(church_actions.ActionError):
                church_actions.reset_failed_job(failed, self.staff)
            drop.assert_not_called()
        self.assertTrue(Church.objects.using("control").filter(pk=church.pk).exists())
        self.assertTrue(Path(church.db_name).is_file())

    def test_dropped_trial_plan_does_not_become_an_open_licence(self):
        job = self.job(plan=None)
        with self.assertLogs("console.provision", level="ERROR"):
            self._run_now(job)
        job.refresh_from_db(using="control")
        self.assertEqual(job.status, ProvisionJob.FAILED)
        self.assertFalse(job.church_id)
        self.assertIn("plan", job.error)

    def test_signup_cannot_approve_an_inactive_plan(self):
        self.plan.active = False
        self.plan.save(using="control")
        candidate = Signup.objects.using("control").create(
            code="hill", church_name="Hill SDA", contact_name="Alex",
            email="alex@hill.example", plan=self.plan, accepted_at=timezone.now(), status=Signup.PENDING)
        with self.assertRaises(signup.SignupError):
            signup.approve(candidate, self.staff)
        self.assertFalse(candidate.jobs.using("control").exists())

    def test_first_setup_link_never_switches_to_a_different_treasurer(self):
        church, job = self.new_church()
        with context.use(church):
            first = User.objects.get(email=job.treasurer_email)
            first.last_login = timezone.now()
            first.save(update_fields=["last_login"])
            second = User.objects.create_user("second", email="second@example.test")
            second.groups.set(list(first.groups.all()))
        with self.assertRaises(provision.ProvisionError):
            provision.fresh_link(church)
        response = self.console.post(f"/console/jobs/{job.pk}/email/link/", follow=True)
        self.assertNotContains(response, "Sign-in link for second")

    def test_closed_church_cannot_be_reinvited_from_the_job_page(self):
        church, job = self.new_church()
        church.status = Church.SUSPENDED
        church.save(using="control")
        mail.outbox = []
        for action in ("link", "send"):
            response = self.console.post(f"/console/jobs/{job.pk}/email/{action}/", follow=True)
            self.assertNotContains(response, "Sign-in link for ")
        self.assertEqual(mail.outbox, [])
        self.assertNotContains(self.console.get(f"/console/jobs/{job.pk}/"), "is open")

    def test_a_failed_send_is_not_audited_as_resent(self):
        _, job = self.new_church()
        with mock.patch.object(provision, "send_setup_email", return_value=False):
            self.console.post(f"/console/jobs/{job.pk}/email/send/")
        self.assertFalse(AuditEntry.objects.using("control").filter(
            action="church.setup_resent").exists())

    def test_an_interrupted_handoff_resumes_without_repeating_completed_work(self):
        with mock.patch.object(onboarding, "after_setup"):
            _, job = self.new_church()
        mail.outbox = []
        onboarding.tick()
        onboarding.tick()
        self.assertEqual(job.steps.using("control").count(), 6)
        self.assertEqual(len(mail.outbox), 1)
        self.backup.assert_called_once()

    def test_pending_signup_is_not_told_that_setup_has_started(self):
        ps = PlatformSettings.get()
        ps.auto_approve = True
        ps.provision_backend = ps.BACKEND_MANUAL
        ps.save(using="control")
        candidate = Signup.objects.using("control").create(
            code="hill", church_name="Hill SDA", contact_name="Alex",
            email="alex@hill.example", plan=self.plan, accepted_at=timezone.now(), status=Signup.EMAIL)
        with self.assertLogs("console.signup", level="ERROR"):
            result = Client(HTTP_HOST=PLATFORM).get(
                f"/signup/confirm/{signup.confirm_token(candidate)}/")
        self.assertNotContains(result, "is being set up")
        self.assertContains(result, "review")

    def test_retry_rechecks_if_manual_database_now_belongs_to_another_church(self):
        church, _ = self.new_church()
        ps = PlatformSettings.get()
        ps.provision_backend = ps.BACKEND_MANUAL
        job = self.job(db_name=church.db_name, db_checked=True)
        with self.assertRaisesMessage(provision.ProvisionError, "is the database of"):
            provision.create_database(ps, job, lambda _: None)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_unconfigured_email_does_not_print_credentials_or_claim_delivery(self):
        with mock.patch("tenants.letter.Letter.send") as send:
            _, job = self.new_church()
            step = job.steps.using("control").get(key=SetupStep.EMAIL)
            self.assertEqual(step.state, SetupStep.FAILED)
            self.assertFalse(signup.send_confirmation(mock.Mock(), "https://example.test"))
            send.assert_not_called()

    def test_zero_accepted_messages_is_a_failed_send(self):
        with mock.patch("tenants.letter.Letter.send", return_value=0):
            _, job = self.new_church()
            step = job.steps.using("control").get(key=SetupStep.EMAIL)
            self.assertEqual(step.state, SetupStep.FAILED)
            candidate = Signup(pk=1, email="alex@hill.test")
            self.assertFalse(signup.send_confirmation(candidate, "https://example.test"))

    def test_failed_queue_insert_leaves_a_signup_reviewable(self):
        candidate = Signup.objects.using("control").create(
            code="hill", church_name="Hill SDA", contact_name="Alex",
            email="alex@hill.example", plan=self.plan, accepted_at=timezone.now(), status=Signup.PENDING)
        with mock.patch.object(ProvisionJob, "save", side_effect=RuntimeError("queue failed")):
            with self.assertRaisesMessage(RuntimeError, "queue failed"):
                signup.approve(candidate, self.staff)
        candidate.refresh_from_db(using="control")
        self.assertEqual(candidate.status, Signup.PENDING)
        self.assertFalse(candidate.jobs.using("control").exists())

    def test_names_and_site_urls_fit_the_new_church_settings_without_truncation(self):
        from console.forms import SignupForm
        name = "A" * 121
        self.assertIn("church_name", self.check(church_name=name))
        form = SignupForm({"church_name": name}, settings=PlatformSettings.get())
        self.assertIn("church_name", form.errors)
        # https:// plus 192 host characters exactly fills SiteConfig.site_base_url.
        host = ".".join(["a" * 61] * 3 + ["church"])
        self.assertEqual(self.check(church_name=name[:120], host=host), {})
        self.assertIn("host", self.check(host="b" + host))
