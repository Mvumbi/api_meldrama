"""Protections contre les abus : limites de fréquence et identification fiable de l'appelant."""

from django.conf import settings
from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle, UserRateThrottle


def client_ip(request):
    """Adresse IP du client. X-Forwarded-For n'est lu que derrière un proxy déclaré (NUM_PROXIES)."""
    proxies = settings.REST_FRAMEWORK.get("NUM_PROXIES")
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if proxies and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-min(proxies, len(parts))]
    return request.META.get("REMOTE_ADDR") or None


class CheckoutBurstThrottle(UserRateThrottle):
    """Création de paiement : quelques essais par minute et par compte."""

    scope = "payment_burst"


class CheckoutHourlyThrottle(UserRateThrottle):
    scope = "payment_hourly"


class CheckoutIPThrottle(SimpleRateThrottle):
    """Même limite par adresse IP : bloque un attaquant qui multiplie les comptes."""

    scope = "payment_ip"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": client_ip(request) or "unknown"}


class PaymentStatusThrottle(UserRateThrottle):
    """Suivi d'un paiement par l'app (une vérification toutes les quelques secondes suffit)."""

    scope = "payment_status"


class CountriesThrottle(AnonRateThrottle):
    scope = "payment_countries"


class WebhookThrottle(SimpleRateThrottle):
    """Notifications des prestataires (Chariow, retour MaishaPay) : limite par IP contre les tentatives de saturation."""

    scope = "payment_webhook"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": client_ip(request) or "unknown"}
