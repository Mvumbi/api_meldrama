"""Recharge depuis l'API Chariow les montants des ventes réussies : payé par le client, frais et net reversé.

Utile après une mise à jour du calcul des frais, ou pour vérifier le tableau de bord.

    python manage.py chariow_sync_amounts
"""

from django.core.management.base import BaseCommand

from apps.payments.services import sync_chariow_amounts


class Command(BaseCommand):
    help = "Recharge depuis Chariow les montants (payé, frais, net) des ventes Chariow réussies."

    def handle(self, *args, **options):
        count = sync_chariow_amounts()
        self.stdout.write(self.style.SUCCESS(f"{count} vente(s) Chariow mise(s) à jour."))
