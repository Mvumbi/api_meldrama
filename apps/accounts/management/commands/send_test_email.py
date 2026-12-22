"""Vérifie l'envoi des emails (configuration SMTP du .env).

    .venv/bin/python3 manage.py send_test_email --to ton.adresse@gmail.com

Affiche la configuration utilisée (sans jamais montrer le mot de passe) puis envoie un email de test.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

from apps.accounts.emails import send_test_email


class Command(BaseCommand):
    help = "Envoie un email de test pour vérifier la configuration SMTP."

    def add_arguments(self, parser):
        parser.add_argument("--to", required=True, help="Adresse qui recevra l'email de test")

    def handle(self, *args, **opts):
        to = opts["to"].strip()
        try:
            validate_email(to)
        except ValidationError:
            raise CommandError("Adresse email invalide.") from None
        self.stdout.write(f"Serveur   : {settings.EMAIL_BACKEND}")
        self.stdout.write(f"Hôte      : {settings.EMAIL_HOST}:{settings.EMAIL_PORT} (TLS={settings.EMAIL_USE_TLS})")
        self.stdout.write(f"Compte    : {settings.EMAIL_HOST_USER or '(vide)'}")
        self.stdout.write(f"Mot de passe : {'défini (' + str(len(settings.EMAIL_HOST_PASSWORD)) + ' caractères)' if settings.EMAIL_HOST_PASSWORD else '(vide)'}")
        self.stdout.write(f"Expéditeur : {settings.DEFAULT_FROM_EMAIL}")
        if "console" in settings.EMAIL_BACKEND:
            self.stdout.write(self.style.WARNING("EMAIL_BACKEND est en mode console : l'email s'affiche ici au lieu de partir."))
        if send_test_email(to):
            self.stdout.write(self.style.SUCCESS(f"Email de test envoyé à {to}. Vérifie la boîte de réception (et les spams)."))
        else:
            raise CommandError(
                "Échec de l'envoi. Vérifie EMAIL_HOST_USER, EMAIL_HOST_PASSWORD (mot de passe d'application Google, "
                "16 lettres sans espaces) et que la validation en deux étapes est activée sur le compte Google."
            )
