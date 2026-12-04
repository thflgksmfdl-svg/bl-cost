from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ledger", "0006_batch_bulk_lookup")]

    operations = [
        migrations.CreateModel(
            name="MonthlyExchangeRate",
            fields=[
                ("month", models.CharField(max_length=7, primary_key=True, serialize=False)),
                ("rate", models.DecimalField(max_digits=13, decimal_places=6)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"db_table": "blcost_monthly_exchange_rate"},
        ),
    ]
