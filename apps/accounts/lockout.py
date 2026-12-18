"""Protection contre la force brute sur les formulaires sensibles.

Connexion (site, application, admin Django) et changement de mot de passe — compteur lié au compte, en base :
- 5 échecs (LOGIN_MAX_FAILURES) → compte bloqué 30 minutes (LOGIN_LOCK_MINUTES) ;
- si les échecs reprennent après ce blocage (dans les 24 h) → compte VERROUILLÉ : même le bon mot de passe
  est refusé jusqu'au déblocage par un admin (Django ou tableau de bord) ou par le titulaire lui-même avec
  le code reçu par email (« Mot de passe oublié »), ce qui empêche un inconnu de bloquer durablement un compte.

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
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger("apps.accounts")

TEMP = "temp"
HARD = "hard"
STREAK_RESET = timedelta(hours=24)  # un blocage plus vieux que ça ne compte plus pour le verrouillage


def _window():
    return settings.LOGIN_LOCK_MINUTES * 60


def _key(prefix, email):
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    return f"lock:{prefix}:{digest}"


def _user(email):
    from .models import User

    return User.objects.filter(email__iexact=(email or "").strip()).first() if email else None


# ------------------------------------------------------------------ connexion / mot de passe


def status(email):
    """(TEMP|HARD|None, secondes restantes) pour une adresse."""
    if not email:
        return None, 0
    user = _user(email)
    if user is not None:
        if user.locked_at:
            return HARD, 0
        remaining = user.lock_seconds_remaining
        return (TEMP, remaining) if remaining else (None, 0)
    if cache.get(_key("hard", email)):
        return HARD, 0
    until = cache.get(_key("until", email))
    remaining = max(0, int((until or 0) - time.time()))
    return (TEMP, remaining) if remaining else (None, 0)


def seconds_remaining(email):
    """Compatibilité : secondes de blocage temporaire restantes (0 si libre ou verrouillé)."""
    kind, seconds = status(email)
    return seconds if kind == TEMP else 0


def register_failure(email, reason="connexion"):
    """Compte un échec. Renvoie (TEMP, secondes) ou (HARD, 0) si un blocage commence, sinon (None, 0)."""
    if not email:
        return None, 0
    user = _user(email)
    if user is None:
        return _register_unknown(email)
    from .models import User

    newly_hard = False
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        now = timezone.now()
        if user.locked_at:
            return HARD, 0
        if user.login_locked_until and user.login_locked_until > now:
            return TEMP, user.lock_seconds_remaining
        if user.lockout_count and user.login_locked_until and now - user.login_locked_until > STREAK_RESET:
            user.lockout_count = 0
        user.failed_login_attempts += 1
        result = (None, 0)
        if user.failed_login_attempts >= settings.LOGIN_MAX_FAILURES:
            user.failed_login_attempts = 0
            user.lockout_count += 1
            if user.lockout_count >= 2:
                user.locked_at = now
                user.login_locked_until = None
                user.lock_reason = f"Échecs répétés ({reason}) après un premier blocage"[:200]
                newly_hard = True
                result = (HARD, 0)
            else:
                user.login_locked_until = now + timedelta(seconds=_window())
                result = (TEMP, _window())
        user.save(update_fields=["failed_login_attempts", "login_locked_until", "lockout_count", "locked_at", "lock_reason"])
    if result[0]:
        logger.warning("Compte %s %s après des échecs de %s", user.pk, "verrouillé" if newly_hard else "bloqué 30 min", reason)
    if newly_hard:
        from .emails import send_account_locked_notice

        transaction.on_commit(lambda: send_account_locked_notice(user))
    return result


def _register_unknown(email):
    if cache.get(_key("hard", email)):
        return HARD, 0
    until = cache.get(_key("until", email)) or 0
    if until > time.time():
        return TEMP, int(until - time.time())
    fails = (cache.get(_key("fails", email)) or 0) + 1
    streak_timeout = int(STREAK_RESET.total_seconds())
    if fails >= settings.LOGIN_MAX_FAILURES:
        cache.delete(_key("fails", email))
        streak = (cache.get(_key("streak", email)) or 0) + 1
        cache.set(_key("streak", email), streak, timeout=streak_timeout)
        if streak >= 2:
            cache.set(_key("hard", email), 1, timeout=streak_timeout)
            return HARD, 0
        cache.set(_key("until", email), time.time() + _window(), timeout=_window())
        return TEMP, _window()
    cache.set(_key("fails", email), fails, timeout=streak_timeout)
    return None, 0


def reset(email):
    """Connexion réussie : compteurs remis à zéro (un compte verrouillé ne peut pas arriver ici)."""
    if not email:
        return
    from .models import User

    User.objects.filter(email__iexact=email.strip(), locked_at__isnull=True).exclude(
        failed_login_attempts=0, lockout_count=0, login_locked_until__isnull=True,
    ).update(failed_login_attempts=0, lockout_count=0, login_locked_until=None)
    cache.delete_many([_key(p, email) for p in ("fails", "until", "streak", "hard")])


def unlock(user):
    """Déblocage complet (admin, ou titulaire avec le code reçu par email)."""
    from .models import User

    User.objects.filter(pk=user.pk).update(
        failed_login_attempts=0, lockout_count=0, login_locked_until=None, locked_at=None, lock_reason="",
    )
    cache.delete_many([_key(p, user.email) for p in ("fails", "until", "streak", "hard")])
    for field in ("failed_login_attempts", "lockout_count"):
        setattr(user, field, 0)
    user.login_locked_until = user.locked_at = None
    user.lock_reason = ""


def lock(user, reason="Verrouillé par un administrateur"):
    from .models import User

    User.objects.filter(pk=user.pk).update(locked_at=timezone.now(), login_locked_until=None, lock_reason=reason[:200])


# ------------------------------------------------------------------ codes reçus par email


def code_blocked(scope, email):
    """Secondes de blocage restantes pour ce formulaire à code et cette adresse."""
    until = cache.get(_key(f"code-{scope}-until", email or "")) or 0
    return max(0, int(until - time.time()))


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
