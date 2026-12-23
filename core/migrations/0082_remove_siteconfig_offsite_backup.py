from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0081_offsite_backups"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="historicalsiteconfig",
            name="offsite_backup_enabled",
        ),
        migrations.RemoveField(
            model_name="historicalsiteconfig",
            name="offsite_backup_password",
        ),
        migrations.RemoveField(
            model_name="historicalsiteconfig",
            name="offsite_backup_url",
        ),
        migrations.RemoveField(
            model_name="historicalsiteconfig",
            name="offsite_backup_user",
        ),
        migrations.RemoveField(
            model_name="siteconfig",
            name="offsite_backup_enabled",
        ),
        migrations.RemoveField(
            model_name="siteconfig",
            name="offsite_backup_password",
        ),
        migrations.RemoveField(
            model_name="siteconfig",
            name="offsite_backup_url",
        ),
        migrations.RemoveField(
            model_name="siteconfig",
            name="offsite_backup_user",
        ),
    ]
