"""Background statement imports and campaign SMS sends (B6)."""
import datetime as dt
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import BackgroundJob, SiteConfig, SmsLog, WorkerHeartbeat
from core.services import jobs
from departments.models import Department
from giving.models import Campaign, CampaignMessage
from members.models import Member


def _sent(*a, **k):
    return SmsLog(to="x", message="m", status=SmsLog.Status.SENT)


class Fixture(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("tr_jobs", password="x", is_superuser=True)
        self.tr.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.c = Client()
        self.c.force_login(self.tr)
        fund = Department.objects.create(name="Camp", fund_type="LOCAL", category="MINISTRY")
        self.campaign = Campaign.objects.create(name="Camp Meeting", department=fund,
                                                triggers="camp")
        for i in range(5):
            Member.objects.create(name=f"Person {i} Test", phone=f"07110000{i:02d}")

    def _enable(self, rate=60):
        cfg = SiteConfig.get()
        cfg.background_jobs_enabled = True
        cfg.sms_rate_per_minute = rate
        cfg.save()


class OffByDefaultTests(Fixture):
    def test_setting_is_off(self):
        self.assertFalse(SiteConfig.get().background_jobs_enabled)
        self.assertFalse(jobs.enabled())


class CampaignSmsJobTests(Fixture):
    def _queue(self):
        from giving.services import campaign_sms
        group = campaign_sms.ALL_GROUPS
        with mock.patch("giving.services.campaign_sms.audience",
                        return_value=list(Member.objects.order_by("name"))):
            return jobs.enqueue_campaign_sms(self.campaign, group, "Hello {name}", user=self.tr)

    def test_queue_freezes_recipients_and_sends_nothing(self):
        job = self._queue()
        self.assertEqual(job.total, 5)
        self.assertEqual(len(job.params["recipients"]), 5)
        self.assertFalse(SmsLog.objects.exists())
        self.assertFalse(CampaignMessage.objects.exists())

    def test_worker_sends_paced_and_records(self):
        self._enable(rate=30)
        job = self._queue()
        sleeps = []
        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send:
            jobs.run_pending(budget_seconds=600, sleep=sleeps.append)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.DONE)
        self.assertEqual((job.done, job.failed), (5, 0))
        self.assertEqual(send.call_count, 5)
        self.assertEqual(len(sleeps), 4)                 # 30 a minute
        for s in sleeps:
            self.assertAlmostEqual(s, 2.0, delta=0.5)
        rec = CampaignMessage.objects.get()
        self.assertEqual((rec.sent_count, rec.state), (5, CampaignMessage.State.DONE))
        self.assertTrue(WorkerHeartbeat.objects.filter(pk="run_jobs").exists())

    def test_runs_out_of_time_and_continues_from_the_next_message(self):
        job = self._queue()
        clock = iter([0, 0, 0, 0, 100, 100, 100, 100, 100, 100, 100, 100])
        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send, \
                mock.patch("core.services.jobs.time.monotonic", lambda: next(clock, 1000)):
            jobs.run_pending(budget_seconds=50, sleep=lambda s: None)
        job.refresh_from_db()
        first = send.call_count
        self.assertEqual(job.status, BackgroundJob.Status.QUEUED)
        self.assertEqual(job.params["next"], first)
        self.assertLess(first, 5)
        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send2:
            jobs.run_pending(budget_seconds=600, sleep=lambda s: None)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.DONE)
        self.assertEqual(first + send2.call_count, 5)    # nobody twice
        self.assertEqual(CampaignMessage.objects.count(), 1)

    def test_a_dead_worker_is_never_restarted(self):
        job = self._queue()
        BackgroundJob.objects.filter(pk=job.pk).update(
            status=BackgroundJob.Status.RUNNING, done=2,
            touched_at=timezone.now() - dt.timedelta(minutes=30))
        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send:
            jobs.run_pending(budget_seconds=600, sleep=lambda s: None)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.FAILED)
        self.assertIn("not restarted", job.result)
        send.assert_not_called()

    def test_cancel_stops_it(self):
        job = self._queue()
        jobs.cancel(job)
        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send:
            call_command("run_jobs", "--seconds", "5")
        send.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.CANCELLED)

    def test_cancelling_paused_campaign_also_closes_its_history(self):
        self._enable(rate=1)
        job = self._queue()
        with mock.patch("core.services.sms.send_sms", side_effect=_sent):
            jobs.run_pending(budget_seconds=50, sleep=lambda s: None)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.QUEUED)
        self.assertTrue(jobs.cancel(job))
        record = CampaignMessage.objects.get()
        self.assertEqual(record.state, CampaignMessage.State.INTERRUPTED)
        self.assertEqual(record.sent_count, 1)

    def test_uncaught_send_error_closes_its_history(self):
        job = self._queue()
        with mock.patch("core.services.sms.send_sms", side_effect=RuntimeError("broken")):
            jobs.run_pending(budget_seconds=600, sleep=lambda s: None)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.FAILED)
        self.assertEqual(CampaignMessage.objects.get().state,
                         CampaignMessage.State.INTERRUPTED)

    def test_worker_that_has_been_marked_failed_stops_before_next_send(self):
        self._enable(rate=30)
        job = self._queue()

        def stalled(_):
            BackgroundJob.objects.filter(pk=job.pk).update(
                touched_at=timezone.now() - dt.timedelta(minutes=30))
            jobs._mark_stale()

        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send:
            jobs.run_pending(budget_seconds=600, sleep=stalled)
        job.refresh_from_db()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(job.status, BackgroundJob.Status.FAILED)
        self.assertEqual(CampaignMessage.objects.get().state,
                         CampaignMessage.State.INTERRUPTED)

    def test_stale_scan_does_not_overwrite_a_renewed_heartbeat(self):
        from django.db.models import QuerySet
        job = self._queue()
        BackgroundJob.objects.filter(pk=job.pk).update(
            status=BackgroundJob.Status.RUNNING,
            touched_at=timezone.now() - dt.timedelta(minutes=30))
        original = QuerySet.__iter__

        def renew(qs):
            for row in original(qs):
                if isinstance(row, BackgroundJob) and row.pk == job.pk:
                    BackgroundJob.objects.filter(pk=job.pk).update(touched_at=timezone.now())
                yield row

        # Interleave a live worker's heartbeat between the stale scan and
        # the status transition. No sleep or threads required.
        with mock.patch.object(QuerySet, "__iter__", renew):
            jobs._mark_stale()
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.RUNNING)

    def test_one_a_minute_still_progresses_across_passes(self):
        # A gap (60s) longer than a pass (50s) must not stall the job forever.
        self._enable(rate=1)
        job = self._queue()
        now = [timezone.now()]
        clock = [0.0]

        def sleep(s):
            clock[0] += s
            now[0] += dt.timedelta(seconds=s)

        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send, \
                mock.patch("core.services.jobs.time.monotonic", lambda: clock[0]), \
                mock.patch("core.services.jobs.timezone.now", lambda: now[0]):
            for _ in range(5):
                jobs.run_pending(budget_seconds=50, sleep=sleep)
                self.assertLessEqual(send.call_count, 5)
                now[0] += dt.timedelta(seconds=60)       # cron's next minute
                clock[0] += 60
        job.refresh_from_db()
        self.assertEqual(send.call_count, 5)
        self.assertEqual(job.status, BackgroundJob.Status.DONE)

    def test_pace_is_kept_across_passes(self):
        # The next pass must not send sooner than the rate allows.
        self._enable(rate=1)
        job = self._queue()
        with mock.patch("core.services.sms.send_sms", side_effect=_sent) as send:
            jobs.run_pending(budget_seconds=50, sleep=lambda s: None)
            jobs.run_pending(budget_seconds=50, sleep=lambda s: None)
        self.assertEqual(send.call_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.QUEUED)
        self.assertEqual(job.params["next"], 1)

    def test_confirm_send_queues_when_enabled(self):
        self._enable()
        from giving.services import campaign_sms
        with mock.patch("giving.services.campaign_sms.audience",
                        return_value=list(Member.objects.all())):
            r = self.c.post(reverse("campaign_group_sms", args=[self.campaign.pk]), {
                "group": campaign_sms.ALL_GROUPS, "message": "Hi {name}", "confirm": "yes"})
        job = BackgroundJob.objects.get()
        self.assertRedirects(r, reverse("job_detail", args=[job.pk]),
                             fetch_redirect_response=False)
        self.assertFalse(SmsLog.objects.exists())


class PagesTests(Fixture):
    def test_job_page_says_when_the_worker_is_not_running(self):
        job = jobs.enqueue_campaign_sms(self.campaign, "", "Hi")
        r = self.c.get(reverse("job_detail", args=[job.pk]))
        self.assertContains(r, 'id="workerDown"')
        self.assertContains(r, "manage.py run_jobs")
        WorkerHeartbeat.objects.create(pk="run_jobs", seen_at=timezone.now())
        r = self.c.get(reverse("job_detail", args=[job.pk]))
        self.assertNotContains(r, 'id="workerDown"')
        d = self.c.get(reverse("job_status", args=[job.pk])).json()
        self.assertEqual(d["status"], "QUEUED")
        self.assertTrue(d["worker_ok"])
        self.assertEqual(self.c.get(reverse("job_list")).status_code, 200)


class ImportJobTests(Fixture):
    def test_upload_queues_and_the_worker_imports(self):
        self._enable()
        f = SimpleUploadedFile("s.csv", b"not,a,real,statement\n", content_type="text/csv")
        with mock.patch("statements.views.run_import") as inline:
            r = self.c.post(reverse("statement_upload"), {"file": f})
        inline.assert_not_called()
        job = BackgroundJob.objects.get(kind=BackgroundJob.Kind.STATEMENT_IMPORT)
        self.assertRedirects(r, reverse("job_detail", args=[job.pk]),
                             fetch_redirect_response=False)

        def fake_import(imp, content, name, **kw):
            self.assertEqual(content, b"not,a,real,statement\n")
            imp.status, imp.imported = imp.Status.DONE, 3
            imp.save()
        with mock.patch("statements.services.importer.run_import", side_effect=fake_import):
            jobs.run_pending(budget_seconds=60)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.DONE)
        self.assertIn("Imported 3", job.result)


class ImportJobParameterTests(Fixture):
    def _imp(self):
        from statements.models import StatementImport
        return StatementImport.objects.create(
            uploaded_by=self.tr, filename="s.csv", file=SimpleUploadedFile("s.csv", b"a,b\n"))

    def test_chosen_sabbath_reaches_the_importer(self):
        imp = self._imp()
        job = jobs.enqueue_import(imp, force_sabbath=dt.date(2026, 3, 7))
        self.assertEqual(job.params["force_sabbath"], "2026-03-07")
        with mock.patch("statements.services.importer.run_import") as run:
            jobs._claim(job.pk)
            jobs.run_job(BackgroundJob.objects.get(pk=job.pk))
        self.assertEqual(run.call_args.kwargs["force_sabbath"], dt.date(2026, 3, 7))

    def test_no_sabbath_and_old_true_flag_pass_none(self):
        imp = self._imp()
        for stored in (None, True, False):
            job = jobs.enqueue_import(imp)
            BackgroundJob.objects.filter(pk=job.pk).update(
                params={"import_id": imp.pk, "force_sabbath": stored})
            with mock.patch("statements.services.importer.run_import") as run:
                jobs._claim(job.pk)
                jobs.run_job(BackgroundJob.objects.get(pk=job.pk))
            self.assertIsNone(run.call_args.kwargs["force_sabbath"])

    def test_a_running_import_cannot_be_cancelled(self):
        job = jobs.enqueue_import(self._imp())
        jobs._claim(job.pk)
        job.refresh_from_db()
        self.assertFalse(job.can_cancel)
        self.assertFalse(jobs.cancel(job))
        r = self.c.post(reverse("job_action", args=[job.pk]), {"action": "cancel"})
        self.assertEqual(r.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.RUNNING)
        page = self.c.get(reverse("job_detail", args=[job.pk]))
        self.assertNotContains(page, 'value="cancel"')

    def test_a_queued_import_can_be_cancelled(self):
        job = jobs.enqueue_import(self._imp())
        self.assertTrue(job.can_cancel)
        self.assertTrue(jobs.cancel(job))
        job.refresh_from_db()
        self.assertEqual(job.status, BackgroundJob.Status.CANCELLED)
