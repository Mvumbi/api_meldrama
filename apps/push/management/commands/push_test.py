"""Envoie une notification de test aux navigateurs abonnés d'un compte.

    .venv/bin/python3 manage.py push_test --email ton.adresse@gmail.com
"""

from django.core.management.base import BaseCommand, CommandError

from apps.push import services
from apps.push.models import PushSubscription


class Command(BaseCommand):
    help = "Envoie une notification push de test aux navigateurs abonnés d'un compte."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="Compte MelDrama connecté lors de l'abonnement")

    def handle(self, *args, **opts):
        if not services.is_configured():
            raise CommandError("Clés VAPID absentes : lance d'abord generate_vapid_keys puis redémarre l'API.")
        subs = list(PushSubscription.objects.filter(user__email__iexact=opts["email"].strip(), is_active=True))
        total = PushSubscription.objects.filter(is_active=True).count()
        self.stdout.write(f"Navigateurs abonnés au total : {total} · pour ce compte : {len(subs)}")
        if not subs:
            raise CommandError("Aucun navigateur abonné pour ce compte : active les notifications sur le site, connecté.")
        payload = {
            "title": "Test MelDrama",
            "body": "Les notifications fonctionnent. Tu seras prévenu des nouvelles séries.",
            "url": "/",
            "tag": "test",
            "icon": "/icon-192.png",
        }
        ok = sum(1 for sub in subs if services.send_one(sub, payload))
        self.stdout.write(self.style.SUCCESS(f"Envoyées : {ok}/{len(subs)}"))
