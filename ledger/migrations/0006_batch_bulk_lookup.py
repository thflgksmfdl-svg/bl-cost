from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ledger", "0005_manual_order_lookup")]

    operations = [
        migrations.AddField(
            model_name="batch",
            name="bulk_lookup",
            field=models.BooleanField(default=False),
        ),
    ]
