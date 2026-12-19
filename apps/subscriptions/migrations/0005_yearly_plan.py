"""Offre Annuelle : 50 $ pour 365 jours d'accès Premium."""

from decimal import ROUND_HALF_UP, Decimal

from django.db import migrations, models


def create_yearly(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    PricingSettings = apps.get_model("subscriptions", "PricingSettings")
    pricing = PricingSettings.objects.filter(pk=1).first()
    rate = pricing.usd_rate if pricing else Decimal("610")
    step = Decimal(pricing.rounding_step if pricing else 50)
    price_usd = Decimal("50.00")
    # Même calcul que pricing.local_amount (montant en F CFA arrondi au pas choisi).
    amount = int((price_usd * rate / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step)
    Plan.objects.get_or_create(
        code="yearly",
        defaults={"name": "Annuel", "price_usd": price_usd, "price": max(200, amount), "currency": "XOF",
                  "duration_days": 365, "order": 3, "is_active": True},
    )


def remove_yearly(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    Plan.objects.filter(code="yearly", subscriptions__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0004_cdf_rate")]

    operations = [
        migrations.AlterField(
            model_name="plan", name="code",
            field=models.CharField(choices=[("weekly", "Hebdomadaire"), ("monthly", "Mensuel"), ("yearly", "Annuel")],
                                   max_length=20, unique=True, verbose_name="code"),
        ),
        migrations.RunPython(create_yearly, remove_yearly),
    ]
