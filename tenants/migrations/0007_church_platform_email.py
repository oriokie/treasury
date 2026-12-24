from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenants", "0006_licence_price_negotiated")]
    operations = [
        migrations.AddField(
            model_name="church", name="platform_email",
            field=models.BooleanField(default=False)),
    ]
