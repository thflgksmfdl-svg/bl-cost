from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ledger", "0007_monthly_exchange_rate")]

    operations = [
        migrations.AddField(
            model_name="batch",
            name="manual_resolution",
            field=models.JSONField(default=dict),
        ),
    ]
