from django.db import migrations, models
from django.db.models import Count


def tag_old_duplicates(apps, schema_editor):
    """Avant la contrainte : si d'anciennes transactions partagent la même référence prestataire,
    les plus anciennes sont marquées « -doublonN » (rien n'est supprimé, l'historique reste lisible)."""
    Transaction = apps.get_model("payments", "Transaction")
    dupes = (Transaction.objects.exclude(reference="").values("gateway", "reference")
             .annotate(n=Count("id")).filter(n__gt=1))
    for row in dupes:
        txs = list(Transaction.objects.filter(gateway=row["gateway"], reference=row["reference"]).order_by("-id"))
        for i, tx in enumerate(txs[1:], start=1):
            tx.reference = f"{row['reference'][:52]}-doublon{i}"
            tx.save(update_fields=["reference"])


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0006_reeserva_operators"),
    ]

    operations = [
        migrations.RunPython(tag_old_duplicates, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="transaction",
            constraint=models.UniqueConstraint(
                condition=models.Q(("reference", ""), _negated=True),
                fields=("gateway", "reference"),
                name="unique_provider_payment",
            ),
        ),
    ]
