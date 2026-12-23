import json

import core.fields
import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


def carry_webdav_over(apps, schema_editor):
    """The one destination Settings had before (a WebDAV address) becomes the
    chosen destination here, still switched on if it was. The recovery key is
    made the first time the settings are read."""
    old = apps.get_model("core", "SiteConfig").objects.first()
    if old is None or not old.offsite_backup_url:
        return
    on = bool(old.offsite_backup_enabled)
    apps.get_model("core", "OffsiteBackup").objects.create(
        pk=1, kind="WEBDAV", enabled=on, enabled_at=timezone.now() if on else None,
        config=json.dumps({"WEBDAV": {"url": old.offsite_backup_url,
                                      "username": old.offsite_backup_user,
                                      "password": old.offsite_backup_password}}))


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0080_module_states"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="OffsiteBackup",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("GDRIVE", "Google Drive"),
                            ("B2", "Backblaze B2"),
                            ("S3", "Amazon S3"),
                            ("SFTP", "Another server (SFTP)"),
                            ("WEBDAV", "Nextcloud or WebDAV"),
                        ],
                        default="",
                        max_length=8,
                    ),
                ),
                ("config", core.fields.EncryptedTextField(blank=True, default="")),
                ("tested_at", models.DateTimeField(blank=True, null=True)),
                ("enabled", models.BooleanField(default=False)),
                ("enabled_at", models.DateTimeField(blank=True, null=True)),
                (
                    "hour",
                    models.PositiveSmallIntegerField(
                        default=2,
                        validators=[django.core.validators.MaxValueValidator(23)],
                    ),
                ),
                (
                    "keep",
                    models.PositiveSmallIntegerField(
                        default=30,
                        validators=[
                            django.core.validators.MinValueValidator(3),
                            django.core.validators.MaxValueValidator(365),
                        ],
                    ),
                ),
                ("include_files", models.BooleanField(default=True)),
                (
                    "recovery_key",
                    core.fields.EncryptedCharField(
                        blank=True, default="", max_length=255
                    ),
                ),
                ("key_saved_at", models.DateTimeField(blank=True, null=True)),
                (
                    "installation",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OffsiteRun",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("QUEUED", "Waiting to start"),
                            ("RUNNING", "Running"),
                            ("DONE", "Sent"),
                            ("FAILED", "Failed"),
                        ],
                        db_index=True,
                        default="QUEUED",
                        max_length=8,
                    ),
                ),
                (
                    "trigger",
                    models.CharField(
                        choices=[("NIGHTLY", "Nightly"), ("MANUAL", "By hand")],
                        max_length=8,
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("GDRIVE", "Google Drive"),
                            ("B2", "Backblaze B2"),
                            ("S3", "Amazon S3"),
                            ("SFTP", "Another server (SFTP)"),
                            ("WEBDAV", "Nextcloud or WebDAV"),
                        ],
                        max_length=8,
                    ),
                ),
                ("place", models.CharField(blank=True, default="", max_length=300)),
                ("filename", models.CharField(blank=True, default="", max_length=200)),
                ("remote_id", models.CharField(blank=True, default="", max_length=700)),
                ("size", models.BigIntegerField(default=0)),
                ("sha256", models.CharField(blank=True, default="", max_length=64)),
                ("detail", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("touched_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "checked_at",
                    models.DateTimeField(
                        blank=True,
                        help_text="When this copy was downloaded again and opened.",
                        null=True,
                    ),
                ),
                ("removed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "-pk"],
            },
        ),
        migrations.RunPython(carry_webdav_over, migrations.RunPython.noop),
    ]
