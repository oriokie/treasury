"""One payment per transaction, enforced by the database on every engine.

The old rule was a unique constraint with a condition, which MySQL ignores,
and it let the paybill and prompt callbacks for one M-Pesa code both be
kept. ``dedupe_key`` is a plain unique column: ``mpesa:<code>`` for either
M-Pesa method, ``<method>:<reference>`` otherwise, empty (NULL) with no
reference."""
from django.db import migrations, models


def fill(apps, schema_editor):
    Payment = apps.get_model("billing", "Payment")
    db = schema_editor.connection.alias
    seen = set()
    for pay in Payment.objects.using(db).order_by("pk"):
        ref = (pay.reference or "").strip()
        if not ref:
            continue
        if pay.method in ("mpesa_c2b", "mpesa_stk"):
            key = f"mpesa:{ref.upper()}"[:80]
        else:
            key = f"{pay.method}:{ref}"[:80]
        if key in seen:
            continue        # an earlier duplicate keeps the key; staff can see both
        seen.add(key)
        pay.dedupe_key = key
        pay.save(update_fields=["dedupe_key"])


class Migration(migrations.Migration):
    dependencies = [("billing", "0001_initial")]
    operations = [
        migrations.RemoveConstraint(model_name="payment",
                                    name="billing_payment_unique_reference"),
        migrations.AddField(
            model_name="payment", name="dedupe_key",
            field=models.CharField(blank=True, editable=False, max_length=80, null=True,
                                   unique=True)),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
