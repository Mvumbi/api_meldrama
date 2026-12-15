"""Revérifie les paiements en attente auprès de Monerails et clôt ceux qui ont expiré.

À lancer régulièrement (cron toutes les 5 minutes) : c'est le filet de sécurité si un webhook se perd.

    python manage.py sync_payments
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.payments.models import Transaction
from apps.payments.services import expire_stale, refresh_from_provider


class Command(BaseCommand):
    help = "Revérifie les transactions en attente auprès de Monerails et expire celles dont la page a expiré."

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
        self.stdout.write(self.style.SUCCESS(
            f"{len(pending)} transaction(s) revérifiée(s), {changed} mise(s) à jour, {expired} expirée(s)."
        ))
