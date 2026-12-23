"""Off-server backups: where a church's nightly copy goes, and each copy sent.
See core/services/offsite.py and docs/OFFSITE_BACKUPS.md."""
import json

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from core.fields import EncryptedCharField, EncryptedTextField, is_unreadable


class OffsiteBackup(models.Model):
    """One row (pk=1): the chosen destination and the nightly schedule."""

    class Kind(models.TextChoices):
        GDRIVE = "GDRIVE", "Google Drive"
        B2 = "B2", "Backblaze B2"
        S3 = "S3", "Amazon S3"
        SFTP = "SFTP", "Another server (SFTP)"
        WEBDAV = "WEBDAV", "Nextcloud or WebDAV"

    kind = models.CharField(max_length=8, choices=Kind.choices, blank=True, default="")
    # {kind: {field: value}} as JSON, so trying another destination does not
    # lose the details of the first
    config = EncryptedTextField(blank=True, default="")
    tested_at = models.DateTimeField(null=True, blank=True)
    enabled = models.BooleanField(default=False)
    enabled_at = models.DateTimeField(null=True, blank=True)
    hour = models.PositiveSmallIntegerField(default=2, validators=[MaxValueValidator(23)])
    keep = models.PositiveSmallIntegerField(
        default=30, validators=[MinValueValidator(3), MaxValueValidator(365)])
    include_files = models.BooleanField(default=True)
    recovery_key = EncryptedCharField(max_length=255, blank=True, default="")
    key_saved_at = models.DateTimeField(null=True, blank=True)
    # which installation this was switched on for; a copy of the database run
    # somewhere else (a training site, a clone) must not write over or tidy
    # away the live system's backups
    installation = models.CharField(max_length=64, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")

    def __str__(self):
        return self.get_kind_display() or "Not set up"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        if not obj.recovery_key:
            from core.services.backup_crypto import new_recovery_key
            # conditional, so two first visits cannot each show a different key
            cls.objects.filter(pk=1, recovery_key="").update(recovery_key=new_recovery_key())
            obj.refresh_from_db()
        return obj

    @property
    def unreadable(self):
        return is_unreadable(self.config) or is_unreadable(self.recovery_key)

    def _all(self):
        if not self.config or is_unreadable(self.config):
            return {}
        return json.loads(self.config)

    def options(self, kind=None):
        """The saved details of one destination (the chosen one by default)."""
        return dict(self._all().get(kind or self.kind) or {})

    def set_options(self, kind, values):
        every = self._all()
        every[kind] = values
        self.config = json.dumps(every)


class OffsiteRun(models.Model):
    """One off-server copy: queued, sent, checked, later tidied away."""

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Waiting to start"
        RUNNING = "RUNNING", "Running"
        DONE = "DONE", "Sent"
        FAILED = "FAILED", "Failed"

    class Trigger(models.TextChoices):
        NIGHTLY = "NIGHTLY", "Nightly"
        MANUAL = "MANUAL", "By hand"

    OPEN = (Status.QUEUED, Status.RUNNING)

    status = models.CharField(max_length=8, choices=Status.choices,
                              default=Status.QUEUED, db_index=True)
    trigger = models.CharField(max_length=8, choices=Trigger.choices)
    kind = models.CharField(max_length=8, choices=OffsiteBackup.Kind.choices)
    place = models.CharField(max_length=300, blank=True, default="")
    filename = models.CharField(max_length=200, blank=True, default="")
    remote_id = models.CharField(max_length=700, blank=True, default="")
    size = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    detail = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    touched_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When this copy was downloaded again and opened.")
    removed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return self.filename or f"{self.get_trigger_display()} copy"

    @property
    def is_open(self):
        return self.status in self.OPEN
