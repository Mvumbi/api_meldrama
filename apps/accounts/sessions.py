"""Limite d'appareils connectés en même temps : un abonnement ne se partage pas entre des dizaines de personnes.

Chaque appareil connecté garde un jeton de renouvellement (refresh) actif. À chaque connexion, seuls les
MAX_ACTIVE_SESSIONS plus récents sont gardés : les plus anciens appareils sont déconnectés (leur jeton est
révoqué ; leur accès en cours expire au plus tard en 30 minutes).
"""

from django.conf import settings
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken


def active_sessions(user):
    return (
        OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now(), blacklistedtoken__isnull=True)
        .order_by("-created_at", "-id")
    )


def enforce_session_limit(user):
    """Révoque les sessions en trop (les plus anciennes). Renvoie le nombre d'appareils déconnectés."""
    limit = int(getattr(settings, "MAX_ACTIVE_SESSIONS", 0) or 0)
    if limit <= 0 or user is None or not user.pk:
        return 0
    stale = list(active_sessions(user).values_list("pk", flat=True)[limit:])
    for pk in stale:
        BlacklistedToken.objects.get_or_create(token_id=pk)
    return len(stale)


def revoke_all_sessions(user):
    """Révoque tous les jetons de renouvellement de l'utilisateur (déconnexion de tous les appareils).

    Les jetons d'accès déjà délivrés sont refusés dès l'appel suivant si le compte est verrouillé ou
    désactivé (voir authentication.py) ; sinon ils expirent d'eux-mêmes en 30 minutes au plus."""
    for token in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=token)
