"""Connexion par email : refuse un compte verrouillé ou bloqué, et compte les échecs (site, app, admin Django)."""

from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.signals import user_login_failed
from django.dispatch import receiver
from django.utils import timezone

from . import lockout


class LockoutModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        email = str(username or kwargs.get("email") or "").strip().lower()
        if email and request is not None:
            # Cette IP est bloquée pour ce compte (ou le compte entier) : aucun essai de mot de passe.
            kind, _ = lockout.status(email, lockout.request_ip(request))
            if kind:
                return None
        return super().authenticate(request, username=username, password=password, **kwargs)

    def user_can_authenticate(self, user):
        if not super().user_can_authenticate(user):
            return False
        if getattr(user, "locked_at", None):
            return False
        until = getattr(user, "login_locked_until", None)
        return not (until and until > timezone.now())


@receiver(user_login_failed, dispatch_uid="meldrama-login-failed")
def count_login_failure(sender, credentials, request=None, **kwargs):
    email = str(credentials.get("email") or credentials.get("username") or "").strip().lower()
    if email:
        lockout.register_failure(email, reason="connexion", ip=lockout.request_ip(request))
