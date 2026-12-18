"""Connexion par email : refuse un compte bloqué ou verrouillé, et compte les échecs (site, app, admin Django)."""

from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.signals import user_login_failed
from django.dispatch import receiver
from django.utils import timezone

from . import lockout


class LockoutModelBackend(ModelBackend):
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
        lockout.register_failure(email, reason="connexion")
