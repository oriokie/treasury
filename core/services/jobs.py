"""Background jobs (B6).

The page queues a job; ``manage.py run_jobs``, run by cron every minute,
picks it up. Two kinds:

* **Statement import.** The uploaded file is already stored on the
  ``StatementImport`` row, so the job only names it. The importer's own
  de-duplication makes a re-run safe.
* **Campaign SMS.** Who gets what is worked out *when the send is queued*
  (the same ``campaign_sms.preview`` the confirmation screen showed) and
  frozen into the job, so a send that spans several worker runs carries on
  from the exact next message rather than recomputing the list. Progress is
  written after every message, and a job is never restarted automatically,
  because an SMS that has gone cannot be recalled and must not go twice.
  Messages are paced to ``SiteConfig.sms_rate_per_minute``.
"""
import datetime as dt
import time

from django.utils import timezone

from core.models import BackgroundJob, SiteConfig, WorkerHeartbeat

Job = BackgroundJob
STALE_AFTER = dt.timedelta(minutes=10)
WORKER_LATE_AFTER = dt.timedelta(minutes=3)
CRON_LINE = "* * * * *  cd /path/to/treasury && .venv/bin/python manage.py run_jobs"


def enabled(cfg=None):
    return bool((cfg or SiteConfig.get()).background_jobs_enabled)


def worker_status():
    """{"ok": bool, "seen_at": datetime|None} — is cron running the worker?"""
    hb = WorkerHeartbeat.objects.filter(pk="run_jobs").first()
    seen = hb.seen_at if hb else None
    return {"ok": bool(seen and timezone.now() - seen <= WORKER_LATE_AFTER),
            "seen_at": seen, "cron_line": CRON_LINE}


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------

def enqueue_import(imp, *, user=None, force_sabbath=False):
    from django.urls import reverse
    # Keep the chosen Sabbath itself (as an ISO date), not just "one was chosen".
    sabbath = force_sabbath.isoformat() if hasattr(force_sabbath, "isoformat") else None
    return Job.objects.create(
        kind=Job.Kind.STATEMENT_IMPORT, title=f"Import {imp.filename}",
        params={"import_id": imp.pk, "force_sabbath": sabbath},
        total=1, created_by=user,
        return_url=reverse("statement_detail", args=[imp.pk]))


def enqueue_campaign_sms(campaign, group, template, *, user=None):
    from django.urls import reverse
    from giving.services import campaign_sms
    plan = campaign_sms.preview(campaign, group, template)
    recipients = [[r["phone"], r["message"]] for r in plan["recipients"]]
    return Job.objects.create(
        kind=Job.Kind.CAMPAIGN_SMS,
        title=f"{campaign.name}: SMS to {campaign_sms.group_label(group)}",
        params={"campaign_id": campaign.pk, "group": (group or "").strip(),
                "template": (template or "").strip(), "recipients": recipients,
                "skipped": plan["skipped_count"], "next": 0, "record_id": None},
        total=len(recipients), created_by=user,
        return_url=reverse("campaign_detail", args=[campaign.pk]))


def cancel(job):
    """Stop a job. A send already under way stops before its next message.
    An import can only be cancelled while queued: once running it cannot be
    stopped part-way, so it is left to finish and report what it did.
    Returns True if the job was cancelled."""
    statuses = ([Job.Status.QUEUED] if job.kind == Job.Kind.STATEMENT_IMPORT
                else list(Job.OPEN))
    changed = Job.objects.filter(pk=job.pk, status__in=statuses).update(
        status=Job.Status.CANCELLED, finished_at=timezone.now(),
        result=(job.result + "\nCancelled.").strip()) == 1
    if changed:
        _interrupt_campaign(job.pk)
    return changed


def _interrupt_campaign(job_id):
    """Keep the campaign history consistent with a stopped queue job.

    A paused (QUEUED) campaign may already have sent messages and have a
    RUNNING record. Cancelling it means no worker will return to close that
    record. Re-read the saved parameters rather than using a stale job.
    """
    p = Job.objects.filter(pk=job_id, kind=Job.Kind.CAMPAIGN_SMS).values_list(
        "params", flat=True).first()
    if p and p.get("record_id"):
        from giving.models import CampaignMessage
        CampaignMessage.objects.filter(pk=p["record_id"],
                                       state=CampaignMessage.State.RUNNING).update(
            state=CampaignMessage.State.INTERRUPTED)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def _claim(job_id):
    """QUEUED → RUNNING for exactly one worker."""
    now = timezone.now()
    return Job.objects.filter(pk=job_id, status=Job.Status.QUEUED).update(
        status=Job.Status.RUNNING, started_at=now, touched_at=now) == 1


def _mark_stale():
    """A RUNNING job nobody has touched for a while: the worker died. Never
    restarted on its own; the treasurer sees where it stopped."""
    cutoff = timezone.now() - STALE_AFTER
    for job in Job.objects.filter(status=Job.Status.RUNNING, touched_at__lt=cutoff):
        # The original query is only a scan. A worker may have updated the
        # heartbeat or finished meanwhile, or a treasurer may have cancelled.
        changed = Job.objects.filter(pk=job.pk, status=Job.Status.RUNNING,
                                     touched_at__lt=cutoff).update(
            status=Job.Status.FAILED, finished_at=timezone.now(),
            result=(job.result + f"\nStopped part-way after {job.done} of {job.total}. "
                    "It was not restarted automatically. Confirm what completed "
                    "before trying the remainder.").strip())
        if changed:
            _interrupt_campaign(job.pk)


def run_pending(budget_seconds=50, sleep=time.sleep):
    """One worker pass: heartbeat, tidy stale jobs, then run queued jobs
    oldest first until the time budget is used. Returns jobs touched."""
    WorkerHeartbeat.objects.update_or_create(pk="run_jobs",
                                             defaults={"seen_at": timezone.now()})
    _mark_stale()
    deadline = time.monotonic() + budget_seconds
    touched = 0
    for job_id in Job.objects.filter(status=Job.Status.QUEUED).order_by(
            "created_at").values_list("pk", flat=True):
        if time.monotonic() >= deadline:
            break
        if not _claim(job_id):
            continue
        touched += 1
        run_job(Job.objects.get(pk=job_id), deadline=deadline, sleep=sleep)
    # last, because sending a large backup can outlast the time budget; the
    # next minute's worker carries on with the queue meanwhile
    from core.services import offsite
    offsite.tick()
    return touched


def run_job(job, deadline=None, sleep=time.sleep):
    """Run one claimed job. A campaign send that runs out of time goes back
    to QUEUED at its next message, for the next pass to continue."""
    try:
        if job.kind == Job.Kind.STATEMENT_IMPORT:
            _run_import(job)
        elif job.kind == Job.Kind.CAMPAIGN_SMS:
            _run_sms(job, deadline, sleep)
        else:
            raise ValueError(f"Unknown job kind {job.kind}")
    except Exception as exc:  # noqa: BLE001 — the worker must carry on
        if _finish(job, f"{type(exc).__name__}: {exc}"[:2000], Job.Status.FAILED):
            _interrupt_campaign(job.pk)


def _finish(job, result, status=Job.Status.DONE, **extra):
    return Job.objects.filter(pk=job.pk, status=Job.Status.RUNNING).update(
        status=status, finished_at=timezone.now(), touched_at=timezone.now(),
        result=result, **extra) == 1


def _sabbath_param(value):
    """The stored Sabbath back as a date. Jobs queued before the date was
    kept stored only ``true``/``false``; those carry no date to restore."""
    if isinstance(value, str) and value:
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _run_import(job):
    from statements.models import StatementImport
    from statements.services.importer import run_import
    imp = StatementImport.objects.get(pk=job.params["import_id"])
    imp.file.open("rb")
    try:
        content = imp.file.read()
    finally:
        imp.file.close()
    run_import(imp, content, imp.filename, bank_account=imp.bank_account,
               force_sabbath=_sabbath_param(job.params.get("force_sabbath")))
    imp.refresh_from_db()
    if imp.status == StatementImport.Status.FAILED:
        _finish(job, f"Import failed: {imp.error_detail}", Job.Status.FAILED, failed=1)
    else:
        _finish(job, f"Imported {imp.imported}, queued {imp.queued_for_review} for "
                     f"review, skipped {imp.duplicates_skipped} duplicate(s).", done=1)


def _run_sms(job, deadline, sleep):
    from core.services.sms import send_sms
    from giving.models import Campaign, CampaignMessage
    cfg = SiteConfig.get()
    p = dict(job.params)
    recipients = p.get("recipients") or []
    if p.get("record_id") is None:
        campaign = Campaign.objects.get(pk=p["campaign_id"])
        record = CampaignMessage.objects.create(
            campaign=campaign, group=p.get("group", ""), body=p.get("template", ""),
            sent_by=job.created_by, skipped_count=p.get("skipped", 0),
            intended_count=len(recipients), state=CampaignMessage.State.RUNNING)
        p["record_id"] = record.pk
        if not Job.objects.filter(pk=job.pk, status=Job.Status.RUNNING).update(params=p):
            # Cancelled (or marked failed) before attaching the new record.
            CampaignMessage.objects.filter(pk=record.pk).update(
                state=CampaignMessage.State.INTERRUPTED)
            return
    gap = 60.0 / max(1, cfg.sms_rate_per_minute or 60)
    i = p.get("next", 0)
    sent, failed = job.done, job.failed
    while i < len(recipients):
        # The pace carries across worker passes: ``not_before`` is when the
        # next message may go. A pass waits for it only if that fits in its
        # time budget; otherwise the job goes back to the queue, so even one
        # message a minute (longer than a pass) still makes progress.
        wait = 0.0
        if p.get("not_before"):
            due = dt.datetime.fromisoformat(p["not_before"])
            wait = max(0.0, (due - timezone.now()).total_seconds())
        if deadline is not None and time.monotonic() + wait >= deadline:
            p["next"] = i
            Job.objects.filter(pk=job.pk, status=Job.Status.RUNNING).update(
                status=Job.Status.QUEUED, params=p, touched_at=timezone.now())
            return
        from core.modules import messaging_on
        if not messaging_on():
            # Messaging was switched off (Settings -> Modules): pause where it
            # is, so the rest are sent when it is back instead of all failing
            p["next"] = i
            Job.objects.filter(pk=job.pk, status=Job.Status.RUNNING).update(
                status=Job.Status.QUEUED, params=p, touched_at=timezone.now())
            return
        if wait:
            sleep(wait)
        # Refresh the heartbeat at the point we are about to send; stop for
        # *any* terminal state, not just CANCELLED. A worker paused long
        # enough to be declared dead must not resume sending behind the UI.
        if not Job.objects.filter(pk=job.pk, status=Job.Status.RUNNING).update(
                touched_at=timezone.now()):
            break
        phone, message = recipients[i]
        log = send_sms(phone, message, cfg=cfg)
        if getattr(log, "status", "") == "SENT":
            sent += 1
        else:
            failed += 1
        i += 1
        p["next"] = i
        p["not_before"] = (timezone.now() + dt.timedelta(seconds=gap)).isoformat()
        Job.objects.filter(pk=job.pk).update(done=sent, failed=failed, params=p,
                                             touched_at=timezone.now())
        CampaignMessage.objects.filter(pk=p["record_id"]).update(
            sent_count=sent, failed_count=failed)
    complete = i >= len(recipients)
    finished = _finish(job, f"{sent} sent, {failed} failed"
                       + (f", {p.get('skipped')} had no phone number" if p.get("skipped") else "")
                       + ("." if complete else f". Stopped after {i} of {len(recipients)}."))
    CampaignMessage.objects.filter(pk=p["record_id"]).update(
        state=(CampaignMessage.State.DONE if complete and finished
               else CampaignMessage.State.INTERRUPTED))
