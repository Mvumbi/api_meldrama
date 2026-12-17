"""Revérifie les paiements en attente (Monerails, MaishaPay) et clôt ceux qui ont expiré.

Rattrape aussi les paiements carte confirmés en retard par MaishaPay (jusqu'à 3 jours).

À lancer régulièrement (cron toutes les 5 minutes) : c'est le filet de sécurité si un webhook se perd.

    python manage.py sync_payments
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.payments.models import Transaction
from apps.payments.services import expire_stale, recheck_late_card_payments, refresh_from_provider


class Command(BaseCommand):
    help = "Revérifie les paiements en attente, expire les pages dépassées et rattrape les cartes confirmées en retard."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=200, help="Nombre maximum de transactions revérifiées.")

    def handle(self, *args, **options):
        now = timezone.now()
        pending = Transaction.objects.filter(
            status__in=Transaction.OPEN_STATUSES,
            created_at__lte=now - timedelta(minutes=1),
            created_at__gte=now - timedelta(days=1),
        ).exclude(reference="").order_by("created_at")[: options["limit"]]
        changed = 0
        for tx in pending:
            before = tx.status
            tx = refresh_from_provider(tx, min_interval_seconds=60, source="sync")
            changed += tx.status != before
        expired = expire_stale()
        recovered = recheck_late_card_payments()
        self.stdout.write(self.style.SUCCESS(
            f"{len(pending)} transaction(s) revérifiée(s), {changed} mise(s) à jour, {expired} expirée(s), "
            f"{recovered} paiement(s) carte confirmé(s) en retard."
        ))
