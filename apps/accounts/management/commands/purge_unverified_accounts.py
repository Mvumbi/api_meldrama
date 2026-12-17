"""Supprime les inscriptions jamais confirmées (robots, adresses mal saisies).

À planifier une fois par jour (cron) :
    python manage.py purge_unverified_accounts

Ne touche jamais : comptes confirmés, membres de l'équipe, super-administrateurs, comptes ayant
une transaction (historique de paiement conservé).
"""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "Supprime les comptes dont l'adresse email n'a jamais été confirmée après le délai prévu."

    def add_arguments(self, parser):
        parser.add_argument("--hours", type=int, default=settings.UNVERIFIED_ACCOUNT_TTL_HOURS)
        parser.add_argument("--dry-run", action="store_true", help="Affiche le nombre sans rien supprimer.")

    def handle(self, *args, hours, dry_run, **options):
        User = get_user_model()
        limit = timezone.now() - timedelta(hours=max(1, hours))
        qs = User.objects.filter(
            email_verified_at__isnull=True, date_joined__lt=limit, is_staff=False, is_superuser=False,
            staff_profile__isnull=True, transactions__isnull=True,
        ).distinct()
        count = qs.count()
        if dry_run:
            self.stdout.write(f"{count} compte(s) non confirmé(s) seraient supprimés.")
            return
        for user in qs.iterator():
            user.delete()
        self.stdout.write(f"{count} compte(s) non confirmé(s) supprimé(s).")
