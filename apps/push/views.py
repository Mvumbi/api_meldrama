"""API des notifications push : clé publique, abonnement, désabonnement (/api/push/...)."""

from urllib.parse import urlparse

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from django.conf import settings

from apps.backoffice.views import OptionalJWTAuthentication

from . import services
from .models import PushSubscription

# Services push officiels des navigateurs : on refuse toute autre adresse (sinon le serveur pourrait
# être utilisé pour envoyer des requêtes vers n'importe quel site).
ALLOWED_PUSH_HOSTS = (
    "fcm.googleapis.com",          # Chrome, Edge (Android et ordinateur), Opera, Samsung Internet
    "updates.push.services.mozilla.com",  # Firefox
    ".push.apple.com",             # Safari (macOS, iPhone avec le site ajouté à l'écran d'accueil)
    ".notify.windows.com",         # anciennes versions d'Edge
)


def _endpoint_ok(endpoint: str) -> bool:
    try:
        url = urlparse(endpoint)
    except ValueError:
        return False
    host = (url.hostname or "").lower()
    if url.scheme != "https" or not host:
        return False
    return any(host == h or (h.startswith(".") and host.endswith(h)) for h in ALLOWED_PUSH_HOSTS)


def _clean(value, max_len):
    value = str(value or "").strip()
    return value if 0 < len(value) <= max_len and all(c.isalnum() or c in "-_=" for c in value) else ""


class PushBaseView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = [OptionalJWTAuthentication]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "push"


class PublicKeyView(PushBaseView):
    """Clé publique VAPID (nécessaire au navigateur pour s'abonner). Vide si les push sont désactivés."""

    def get(self, request):
        return Response({"enabled": services.is_configured(), "public_key": settings.VAPID_PUBLIC_KEY or ""})


class SubscribeView(PushBaseView):
    def post(self, request):
        if not services.is_configured():
            return Response({"detail": "Les notifications ne sont pas encore disponibles."}, status=503)
        data = request.data if isinstance(request.data, dict) else {}
        endpoint = str(data.get("endpoint") or "").strip()
        keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
        p256dh, auth = _clean(keys.get("p256dh"), 200), _clean(keys.get("auth"), 100)
        if len(endpoint) > 600 or not _endpoint_ok(endpoint) or not p256dh or not auth:
            return Response({"detail": "Abonnement invalide."}, status=status.HTTP_400_BAD_REQUEST)
        user = request.user if request.user and request.user.is_authenticated else None
        defaults = {
            "p256dh": p256dh,
            "auth": auth,
            "is_active": True,
            "failures": 0,
            "user_agent": str(request.META.get("HTTP_USER_AGENT", ""))[:255],
        }
        if user:
            defaults["user"] = user
        _, created = PushSubscription.objects.update_or_create(endpoint=endpoint, defaults=defaults)
        return Response({"subscribed": True}, status=201 if created else 200)


class UnsubscribeView(PushBaseView):
    def post(self, request):
        endpoint = str((request.data or {}).get("endpoint") or "").strip()[:600]
        if endpoint:
            PushSubscription.objects.filter(endpoint=endpoint).update(is_active=False)
        return Response({"subscribed": False})
