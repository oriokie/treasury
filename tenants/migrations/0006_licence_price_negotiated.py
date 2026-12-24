from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenants", "0005_church_held_reason_church_update_held")]
    operations = [
        migrations.AddField(
            model_name="licence", name="price_negotiated",
            field=models.BooleanField(default=False)),
    ]
