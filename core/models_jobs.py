"""Background jobs (B6): large statement imports and campaign SMS sends,
queued by the web page and run by ``manage.py run_jobs`` from cron.

Off unless ``SiteConfig.background_jobs_enabled`` is on. With it off, both
features run inside the request exactly as before.
"""
from django.db import models
from django.utils import timezone


class BackgroundJob(models.Model):
    class Kind(models.TextChoices):
        STATEMENT_IMPORT = "STATEMENT_IMPORT", "Statement import"
        CAMPAIGN_SMS = "CAMPAIGN_SMS", "Campaign SMS"

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Waiting to start"
        RUNNING = "RUNNING", "Running"
        DONE = "DONE", "Finished"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled"

    OPEN = (Status.QUEUED, Status.RUNNING)

    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    status = models.CharField(max_length=10, choices=Status.choices,
                              default=Status.QUEUED, db_index=True)
    title = models.CharField(max_length=200)
    params = models.JSONField(default=dict, blank=True)
    total = models.PositiveIntegerField(default=0)
    done = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    result = models.TextField(blank=True, default="")
    return_url = models.CharField(max_length=300, blank=True, default="")
    created_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    touched_at = models.DateTimeField(null=True, blank=True,
        help_text="Last sign of life from the worker while running.")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.title}"

    @property
    def pct(self):
        if not self.total:
            return 100 if self.status == self.Status.DONE else 0
        return min(100, round((self.done + self.failed) * 100 / self.total))

    @property
    def is_open(self):
        return self.status in self.OPEN

    @property
    def can_cancel(self):
        """A send can stop between messages; an import already running
        cannot be stopped part-way, so only a queued import can be cancelled."""
        if self.kind == self.Kind.STATEMENT_IMPORT:
            return self.status == self.Status.QUEUED
        return self.is_open


class WorkerHeartbeat(models.Model):
    """When the background worker last ran. One row, written every run, so a
    page can say plainly when the worker is not running."""
    name = models.CharField(max_length=40, primary_key=True, default="run_jobs")
    seen_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"{self.name} at {self.seen_at:%Y-%m-%d %H:%M}"
