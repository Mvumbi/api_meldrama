"""Notifications Bunny Stream : https://api.meldrama.com/api/bunny/webhook/

Bunny prévient à chaque changement d'état d'une vidéo (envoi, encodage, prête, échec).
Seules les notifications signées avec la clé en lecture seule de NOTRE bibliothèque sont traitées.
"""

import json
import logging

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from . import bunny
from .models import Episode
from .video_status import apply_video_data

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 16 * 1024


class BunnyWebhookThrottle(AnonRateThrottle):
    scope = "bunny_webhook"


class BunnyWebhookView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [BunnyWebhookThrottle]

    def post(self, request):
        if int(request.META.get("CONTENT_LENGTH") or 0) > MAX_BODY_BYTES:
            return Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        raw = request.body
        if not bunny.verify_webhook(raw, request.headers.get("X-BunnyStream-Signature", "")):
            logger.warning("Webhook Bunny refusé : signature invalide")
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            payload = json.loads(raw.decode())
            guid = str(payload.get("VideoGuid") or "")[:64]
            state = int(payload.get("Status"))
            library = str(payload.get("VideoLibraryId") or "")
        except (ValueError, TypeError, AttributeError, UnicodeDecodeError):
            return Response({"detail": "Invalid payload"}, status=status.HTTP_400_BAD_REQUEST)

        if library != bunny.library_id() or not guid:
            return Response({"ok": True, "ignored": True})

        episodes = list(Episode.objects.filter(bunny_video_id=guid))
        if not episodes:
            # Vidéo remplacée ou supprimée entre-temps : rien à faire.
            return Response({"ok": True, "ignored": True})

        data = {"status": state}
        if state in (bunny.FINISHED, bunny.RESOLUTION_FINISHED, bunny.FAILED):
            # La notification ne contient pas la durée ni la miniature : on les demande à Bunny.
            try:
                details = bunny.get_video(guid)
            except bunny.BunnyError:
                details = None
            if details:
                details["status"] = state
                data = details
        for episode in episodes:
            apply_video_data(episode, data)
        logger.info("Webhook Bunny : vidéo %s → statut %s", guid, state)
        return Response({"ok": True})
