"""Crée les clés VAPID des notifications push et les ajoute au fichier .env (une seule fois).

    .venv/bin/python3 manage.py generate_vapid_keys

La clé privée est écrite directement dans le .env et n'est jamais affichée.
"""

import base64
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Command(BaseCommand):
    help = "Génère les clés VAPID (notifications push) et les ajoute au .env."

    def add_arguments(self, parser):
        parser.add_argument("--env", default=str(Path(settings.BASE_DIR) / ".env"), help="Chemin du fichier .env")

    def handle(self, *args, **opts):
        env_path = Path(opts["env"])
        if not env_path.exists():
            raise CommandError(f"Fichier introuvable : {env_path}")
        content = env_path.read_text(encoding="utf-8")
        if "VAPID_PRIVATE_KEY=" in content:
            raise CommandError("Des clés VAPID existent déjà dans le .env : rien n'a été modifié.")
        key = ec.generate_private_key(ec.SECP256R1())
        private = _b64(key.private_numbers().private_value.to_bytes(32, "big"))
        public = _b64(key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        ))
        with env_path.open("a", encoding="utf-8") as fh:
            if not content.endswith("\n"):
                fh.write("\n")
            fh.write("\n# Notifications push (Web Push / VAPID)\n")
            fh.write(f"VAPID_PUBLIC_KEY={public}\n")
            fh.write(f"VAPID_PRIVATE_KEY={private}\n")
        self.stdout.write(self.style.SUCCESS("Clés VAPID ajoutées au .env (la clé privée n'est pas affichée)."))
        self.stdout.write("Redémarre l'API pour les activer : systemctl restart meldrama-api")
