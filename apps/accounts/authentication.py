"""Authentification par jeton JWT qui refuse aussi les comptes verrouillés.

simplejwt refuse déjà un compte désactivé (is_active=False). Ici, un compte verrouillé par l'équipe
(locked_at) est refusé de la même façon : son jeton d'accès ne sert plus à rien, immédiatement, même
s'il n'a pas encore expiré.
"""

from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed


class AccountJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if getattr(user, "locked_at", None):
            raise AuthenticationFailed("Ce compte est verrouillé.", code="user_locked")
        return user
