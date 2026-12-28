"""Protection contre la force brute, sans permettre à un inconnu de bloquer le compte de quelqu'un d'autre.

Connexion (site, application, admin Django) et changement de mot de passe :
- Blocage CIBLÉ : 5 échecs (LOGIN_MAX_FAILURES) depuis une même adresse IP sur un même compte → cette IP
  ne peut plus essayer ce compte pendant 30 minutes (LOGIN_LOCK_MINUTES). Le vrai titulaire, depuis son
  propre réseau, peut toujours se connecter : un attaquant ne bloque que lui-même.
- Attaque DISTRIBUÉE (beaucoup d'IP différentes sur le même compte) : au-delà de LOGIN_GLOBAL_MAX_FAILURES
  échecs en LOGIN_GLOBAL_WINDOW_MINUTES, le compte entier est bloqué 30 minutes (blocage temporaire, levé
  tout seul, ou tout de suite par « Mot de passe oublié »).
- Le VERROUILLAGE complet (même le bon mot de passe refusé) n'est plus jamais automatique : seul un
  administrateur peut verrouiller un compte, et cela ferme immédiatement toutes ses sessions.

Codes reçus par email (confirmation de l'adresse, mot de passe oublié) : 5 codes faux → 30 minutes de blocage
pour cette adresse et ce formulaire (cache partagé).

Adresse inconnue : même comportement et mêmes réponses (cache), pour ne pas révéler quelles adresses existent.
S'ajoute la limite par adresse IP (throttle « auth »).
"""

import hashlib
import logging
import time
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger("apps.accounts")

TEMP = "temp"
HARD = "hard"
GENERATION_TIMEOUT = 30 * 24 * 3600  # le numéro de génération survit aux blocages


def _window():
    return settings.LOGIN_LOCK_MINUTES * 60


def _global_window():
    return max(60, settings.LOGIN_GLOBAL_WINDOW_MINUTES * 60)


def _key(prefix, email):
    digest = hashlib.sha256((email or "").strip().lower().encode()).hexdigest()
    return f"lock:{prefix}:{digest}"


def _generation(email):
    """Incrémenté par unlock() : invalide d'un coup tous les blocages par IP de cette adresse."""
    return cache.get(_key("gen", email)) or 0


def _ip_key(prefix, email, ip):
    raw = f"{(email or '').strip().lower()}|{ip or 'unknown'}|{_generation(email)}"
    return f"lock:{prefix}:{hashlib.sha256(raw.encode()).hexdigest()}"


def request_ip(request):
    """Adresse IP du client (X-Forwarded-For n'est lu que derrière un proxy déclaré, NUM_PROXIES)."""
    if request is None:
        return "unknown"
    meta = getattr(request, "META", {}) or {}
    proxies = settings.REST_FRAMEWORK.get("NUM_PROXIES")
    forwarded = meta.get("HTTP_X_FORWARDED_FOR", "")
    if proxies and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-min(proxies, len(parts))]
    return meta.get("REMOTE_ADDR") or "unknown"


def _user(email):
    from .models import User

    return User.objects.filter(email__iexact=(email or "").strip()).first() if email else None


def _remaining(until):
    return max(0, int((until or 0) - time.time()))


# ------------------------------------------------------------------ connexion / mot de passe


def status(email, ip=None):
    """(TEMP|HARD|None, secondes restantes) pour une adresse, vue depuis cette IP."""
    if not email:
        return None, 0
    user = _user(email)
    if user is not None and user.locked_at:
        return HARD, 0
    remaining = _remaining(cache.get(_ip_key("until", email, ip)))
    if remaining:
        return TEMP, remaining
    if user is not None:
        remaining = user.lock_seconds_remaining
    else:
        remaining = _remaining(cache.get(_key("until", email)))
    return (TEMP, remaining) if remaining else (None, 0)


def seconds_remaining(email, ip=None):
    """Compatibilité : secondes de blocage temporaire restantes (0 si libre ou verrouillé)."""
    kind, seconds = status(email, ip)
    return seconds if kind == TEMP else 0


def register_failure(email, reason="connexion", ip=None):
    """Compte un échec. Renvoie (TEMP, secondes) si un blocage s'applique désormais à cette IP, (HARD, 0)
    si le compte est verrouillé par un administrateur, sinon (None, 0)."""
    if not email:
        return None, 0
    kind, remaining = status(email, ip)
    if kind:
        return kind, remaining  # déjà bloqué : rien de plus n'est compté

    user = _user(email)
    if user is not None:
        from .models import User

        User.objects.filter(pk=user.pk).update(failed_login_attempts=F("failed_login_attempts") + 1)

    result = (None, 0)
    # 1) Blocage ciblé : cette IP sur ce compte.
    fails_key = _ip_key("fails", email, ip)
    fails = (cache.get(fails_key) or 0) + 1
    if fails >= settings.LOGIN_MAX_FAILURES:
        cache.delete(fails_key)
        cache.set(_ip_key("until", email, ip), time.time() + _window(), timeout=_window())
        result = (TEMP, _window())
    else:
        cache.set(fails_key, fails, timeout=_window())

    # 2) Attaque distribuée : échecs de toutes les IP confondues sur ce compte.
    global_key = _key("gfails", email)
    total = (cache.get(global_key) or 0) + 1
    if total >= settings.LOGIN_GLOBAL_MAX_FAILURES:
        cache.delete(global_key)
        until = timezone.now() + timedelta(seconds=_window())
        if user is not None:
            from .models import User

            User.objects.filter(pk=user.pk).update(
                login_locked_until=until, lockout_count=F("lockout_count") + 1, failed_login_attempts=0,
            )
            logger.warning("Compte %s bloqué 30 min : trop d'échecs (%s) depuis plusieurs adresses", user.pk, reason)
        else:
            cache.set(_key("until", email), time.time() + _window(), timeout=_window())
        result = (TEMP, _window())
    else:
        cache.set(global_key, total, timeout=_global_window())

    if result[0] and user is not None:
        logger.warning("Compte %s : blocage temporaire après des échecs de %s", user.pk, reason)
    return result


def reset(email, ip=None):
    """Connexion réussie : compteurs de cette IP et du compte remis à zéro (un compte verrouillé n'arrive pas ici)."""
    if not email:
        return
    from .models import User

    User.objects.filter(email__iexact=email.strip(), locked_at__isnull=True).exclude(
        failed_login_attempts=0, lockout_count=0, login_locked_until__isnull=True,
    ).update(failed_login_attempts=0, lockout_count=0, login_locked_until=None)
    cache.delete_many([_ip_key("fails", email, ip), _ip_key("until", email, ip), _key("gfails", email), _key("until", email)])


def unlock(user):
    """Déblocage complet (admin, ou titulaire avec le code reçu par email) : verrou, blocages et compteurs."""
    from .models import User

    User.objects.filter(pk=user.pk).update(
        failed_login_attempts=0, lockout_count=0, login_locked_until=None, locked_at=None, lock_reason="",
    )
    cache.delete_many([_key(p, user.email) for p in ("gfails", "until")])
    # Tous les blocages par IP de cette adresse deviennent caducs.
    cache.set(_key("gen", user.email), _generation(user.email) + 1, timeout=GENERATION_TIMEOUT)
    for field in ("failed_login_attempts", "lockout_count"):
        setattr(user, field, 0)
    user.login_locked_until = user.locked_at = None
    user.lock_reason = ""


def lock(user, reason="Verrouillé par un administrateur"):
    """Verrouillage par l'équipe : même le bon mot de passe est refusé, et toutes les sessions sont fermées."""
    from .models import User
    from .sessions import revoke_all_sessions

    User.objects.filter(pk=user.pk).update(locked_at=timezone.now(), login_locked_until=None, lock_reason=reason[:200])
    revoke_all_sessions(user)


# ------------------------------------------------------------------ codes reçus par email


def code_blocked(scope, email):
    """Secondes de blocage restantes pour ce formulaire à code et cette adresse."""
    return _remaining(cache.get(_key(f"code-{scope}-until", email or "")))


def code_failure(scope, email):
    """Code faux : renvoie la durée du blocage s'il commence, sinon 0."""
    if not email:
        return 0
    key = _key(f"code-{scope}", email)
    fails = (cache.get(key) or 0) + 1
    if fails >= settings.LOGIN_MAX_FAILURES:
        cache.delete(key)
        cache.set(_key(f"code-{scope}-until", email), time.time() + _window(), timeout=_window())
        return _window()
    cache.set(key, fails, timeout=_window())
    return 0


def code_success(scope, email):
    cache.delete_many([_key(f"code-{scope}", email), _key(f"code-{scope}-until", email)])
