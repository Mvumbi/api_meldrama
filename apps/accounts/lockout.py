"""Blocage d'un compte après trop d'échecs de connexion (protection contre la force brute).

Le compteur est lié à l'adresse email, en plus de la limite par adresse IP
(throttle « auth ») : un attaquant qui change d'IP reste bloqué sur le compte visé.

En production, configurer un cache partagé (Redis) pour que le blocage
s'applique à tous les processus du serveur.
"""

import hashlib
import time

from django.conf import settings
from django.core.cache import cache


def _key(prefix, email):
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    return f"login:{prefix}:{digest}"


def seconds_remaining(email):
    """Secondes avant déblocage, 0 si le compte n'est pas bloqué."""
    if not email:
        return 0
    until = cache.get(_key("locked", email))
    if not until:
        return 0
    return max(0, int(until - time.time()))


def register_failure(email):
    """Compte un échec. Retourne la durée du blocage si le seuil est atteint, sinon 0."""
    if not email:
        return 0
    window = settings.LOGIN_LOCK_MINUTES * 60
    fail_key = _key("fails", email)
    failures = (cache.get(fail_key) or 0) + 1
    cache.set(fail_key, failures, timeout=window)
    if failures >= settings.LOGIN_MAX_FAILURES:
        cache.set(_key("locked", email), time.time() + window, timeout=window)
        cache.delete(fail_key)
        return window
    return 0


def reset(email):
    cache.delete_many([_key("fails", email), _key("locked", email)])
