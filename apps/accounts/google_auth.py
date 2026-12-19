"""Vérification des jetons d'identité Google (« Continuer avec Google »).

Le site et l'application reçoivent de Google un jeton d'identité (JWT signé par Google) et nous
l'envoient. Seul ce module décide s'il est valable :

- signature vérifiée avec les certificats publics de Google (mis en cache) ;
- émetteur = Google ; destinataire = un de NOS identifiants client (GOOGLE_CLIENT_IDS) ;
- jeton non expiré (marge d'horloge de quelques secondes) ;
- adresse email présente et confirmée par Google.

Aucun secret n'est nécessaire : les identifiants client sont publics.
"""

import json
import logging
import urllib.request

from django.conf import settings
from django.core.cache import cache
from google.auth import exceptions as google_exceptions
from google.auth import jwt as google_jwt

logger = logging.getLogger("apps.accounts")

CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"
CERTS_CACHE_KEY = "accounts:google:certs"
CERTS_CACHE_SECONDS = 3600
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
MAX_TOKEN_LENGTH = 4096


class GoogleTokenError(Exception):
    """Jeton refusé (le message détaillé reste dans les journaux, jamais renvoyé au client)."""


def client_ids():
    return [cid for cid in getattr(settings, "GOOGLE_CLIENT_IDS", []) if cid]


def enabled():
    return bool(client_ids())


def _fetch_certs():
    request = urllib.request.Request(CERTS_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=6) as response:  # noqa: S310 (adresse fixe, https)
        certs = json.loads(response.read().decode("utf-8"))
    if not isinstance(certs, dict) or not certs:
        raise GoogleTokenError("certificats Google illisibles")
    return certs


def _certs(refresh=False):
    certs = None if refresh else cache.get(CERTS_CACHE_KEY)
    if not certs:
        try:
            certs = _fetch_certs()
        except GoogleTokenError:
            raise
        except Exception as exc:  # réseau, JSON…
            raise GoogleTokenError(f"certificats Google injoignables : {exc.__class__.__name__}") from exc
        cache.set(CERTS_CACHE_KEY, certs, CERTS_CACHE_SECONDS)
    return certs


def _decode(token, certs):
    return google_jwt.decode(token, certs=certs, audience=client_ids(), clock_skew_in_seconds=10)


def verify_id_token(token):
    """Retourne les informations du compte Google : {sub, email, name}. Lève GoogleTokenError sinon."""
    if not enabled():
        raise GoogleTokenError("connexion Google non configurée")
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH or token.count(".") != 2:
        raise GoogleTokenError("format de jeton invalide")

    try:
        try:
            claims = _decode(token, _certs())
        except ValueError as exc:
            # Google change régulièrement de clés : on recharge une fois si la clé est inconnue.
            if "certificate for key id" not in str(exc).lower():
                raise
            claims = _decode(token, _certs(refresh=True))
    except (ValueError, google_exceptions.GoogleAuthError) as exc:
        raise GoogleTokenError(f"jeton refusé : {exc}") from exc

    if claims.get("iss") not in ISSUERS:
        raise GoogleTokenError("émetteur inattendu")
    sub = str(claims.get("sub") or "")
    email = str(claims.get("email") or "").strip().lower()
    if not sub or not email:
        raise GoogleTokenError("identifiant ou email manquant")
    if claims.get("email_verified") not in (True, "true"):
        raise GoogleTokenError("email non confirmé par Google")
    name = str(claims.get("name") or "").strip()[:150]
    return {"sub": sub, "email": email, "name": name}
