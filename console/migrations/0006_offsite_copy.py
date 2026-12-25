import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0005_case_from_signin"),
    ]

    operations = [
        migrations.AddField(
            model_name="platformsettings", name="offsite_kind",
            field=models.CharField(blank=True, max_length=8)),
        migrations.AddField(
            model_name="platformsettings", name="offsite_config",
            field=models.TextField(blank=True)),
        migrations.AddField(
            model_name="platformsettings", name="offsite_keep_days",
            field=models.PositiveSmallIntegerField(default=30)),
        migrations.AddField(
            model_name="platformsettings", name="offsite_tested_at",
            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(
            model_name="platformsettings", name="last_offsite_copy",
            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(
            model_name="platformsettings", name="last_offsite_ok",
            field=models.BooleanField(blank=True, null=True)),
        migrations.AddField(
            model_name="platformsettings", name="last_offsite_detail",
            field=models.TextField(blank=True)),
        migrations.CreateModel(
            name="OffsiteCopy",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=255)),
                ("source", models.CharField(max_length=40)),
                ("kind", models.CharField(max_length=8)),
                ("place", models.CharField(default="", max_length=64)),
                ("remote_id", models.CharField(max_length=500)),
                ("size", models.BigIntegerField(default=0)),
                ("sent_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "ordering": ["-sent_at"],
                "constraints": [models.UniqueConstraint(
                    fields=("place", "name"), name="offsite_copy_once_per_place")],
            },
        ),
    ]
