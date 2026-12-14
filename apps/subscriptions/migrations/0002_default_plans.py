from django.db import migrations


def create_default_plans(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    Plan.objects.get_or_create(
        code="weekly",
        defaults={"name": "Hebdomadaire", "price": 500, "currency": "XAF", "duration_days": 7, "order": 1},
    )
    Plan.objects.get_or_create(
        code="monthly",
        defaults={"name": "Mensuel", "price": 1500, "currency": "XAF", "duration_days": 30, "order": 2},
    )


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0001_initial")]

    operations = [migrations.RunPython(create_default_plans, migrations.RunPython.noop)]
