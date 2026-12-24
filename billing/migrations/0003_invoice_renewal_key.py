"""One live renewal invoice per licence term, kept by the database."""
from django.db import migrations, models


def fill(apps, schema_editor):
    Invoice = apps.get_model("billing", "Invoice")
    db = schema_editor.connection.alias
    seen = set()
    for inv in (Invoice.objects.using(db).filter(kind="renewal", licence__isnull=False,
                                                 period_start__isnull=False)
                .exclude(status="void").order_by("pk")):
        key = f"{inv.licence_id}:{inv.period_start.isoformat()}"
        if key in seen:
            continue        # an earlier duplicate keeps the key; staff can void the other
        seen.add(key)
        inv.renewal_key = key
        inv.save(update_fields=["renewal_key"])


class Migration(migrations.Migration):
    dependencies = [("billing", "0002_payment_dedupe_key")]
    operations = [
        migrations.AddField(
            model_name="invoice", name="renewal_key",
            field=models.CharField(blank=True, editable=False, max_length=40, null=True,
                                   unique=True)),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
