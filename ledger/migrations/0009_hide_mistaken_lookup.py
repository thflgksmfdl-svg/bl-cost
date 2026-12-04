from django.db import migrations, models


def mistaken_lookup(apps, schema_editor):
    return apps.get_model("ledger", "Batch").objects.using(schema_editor.connection.alias).filter(
        pk="a92a47d9-2ccb-462f-8035-6370c7c22330", bl="202611301415",
    )


def hide_mistaken_lookup(apps, schema_editor):
    mistaken_lookup(apps, schema_editor).filter(
        state="error", error__startswith="정확히 일치하는 주문을 찾지 못했습니다.",
        collected_at__isnull=True, orders=[], sheet_result={}, sheet_plan={},
    ).update(hidden_from_history=True)


def restore_mistaken_lookup(apps, schema_editor):
    mistaken_lookup(apps, schema_editor).update(hidden_from_history=False)


class Migration(migrations.Migration):
    dependencies = [("ledger", "0008_batch_manual_resolution")]

    operations = [
        migrations.AddField(
            model_name="batch",
            name="hidden_from_history",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(hide_mistaken_lookup, restore_mistaken_lookup),
    ]
