"""Bunny Stream : création des vidéos, envoi signé (TUS), liens de lecture signés et webhook.

Les clés restent sur le serveur. Le navigateur reçoit seulement :
- une signature d'envoi valable quelques heures pour UNE vidéo précise ;
- des liens de lecture signés qui expirent.

Variables d'environnement (.env) :
    BUNNY_STREAM_LIBRARY_ID     identifiant numérique de la bibliothèque
    BUNNY_STREAM_API_KEY        clé API de la bibliothèque (secret)
    BUNNY_STREAM_READONLY_KEY   clé en lecture seule : vérifie la signature des webhooks (secret)
    BUNNY_STREAM_CDN_HOSTNAME   ex. vz-xxxxxxxx-xxx.b-cdn.net
    BUNNY_STREAM_TOKEN_KEY      clé « Token Authentication » de la Pull Zone (secret)
"""

import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)

API_BASE = "https://video.bunnycdn.com"
TUS_ENDPOINT = f"{API_BASE}/tusupload"

# Statuts envoyés par Bunny (webhook et API)
QUEUED, PROCESSING, ENCODING, FINISHED, RESOLUTION_FINISHED, FAILED, UPLOAD_STARTED, UPLOAD_FINISHED = range(8)


class BunnyError(Exception):
    """Erreur de communication avec Bunny. Le message est sans secret et peut être affiché."""


# ---------------------------------------------------------------- configuration
def library_id() -> str:
    return str(settings.BUNNY_STREAM_LIBRARY_ID or "").strip()


def cdn_hostname() -> str:
    host = str(settings.BUNNY_STREAM_CDN_HOSTNAME or "").strip()
    return host.removeprefix("https://").removeprefix("http://").strip("/")


def is_configured() -> bool:
    return bool(library_id() and settings.BUNNY_STREAM_API_KEY and cdn_hostname())


def _require_config():
    if not is_configured():
        raise BunnyError("Bunny Stream n'est pas configuré sur le serveur.")


# ---------------------------------------------------------------- API HTTP
def _request(method: str, path: str, body: dict | None = None):
    _require_config()
    url = f"{API_BASE}/library/{library_id()}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("AccessKey", settings.BUNNY_STREAM_API_KEY)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=settings.BUNNY_TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        logger.warning("Bunny %s %s → HTTP %s", method, path, exc.code)
        if exc.code in (401, 403):
            raise BunnyError("Bunny refuse la clé API : vérifiez BUNNY_STREAM_API_KEY et l'ID de bibliothèque.") from None
        raise BunnyError(f"Bunny a répondu avec une erreur ({exc.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Bunny %s %s injoignable : %s", method, path, exc.__class__.__name__)
        raise BunnyError("Bunny est injoignable pour le moment, réessayez.") from None
    if not raw:
        return {}
    try:
        return json.loads(raw.decode())
    except ValueError:
        raise BunnyError("Réponse illisible de Bunny.") from None


def create_video(title: str) -> str:
    """Crée la fiche vidéo chez Bunny et renvoie son identifiant (guid)."""
    data = _request("POST", "/videos", {"title": title[:200]})
    guid = (data or {}).get("guid")
    if not guid:
        raise BunnyError("Bunny n'a pas renvoyé d'identifiant de vidéo.")
    return str(guid)


def get_video(guid: str) -> dict | None:
    """Détails d'une vidéo (statut, durée, miniature…) ou None si elle n'existe plus."""
    return _request("GET", f"/videos/{urllib.parse.quote(guid, safe='')}")


def reencode_video(guid: str) -> dict:
    """Relance l'encodage d'une vidéo depuis son fichier original (applique le filigrane actuel de la bibliothèque).

    Nécessite que Bunny ait gardé le fichier original (réglage « Keep original files » de la bibliothèque).
    """
    data = _request("POST", f"/videos/{urllib.parse.quote(guid, safe='')}/reencode")
    if data is None:
        raise BunnyError("Vidéo introuvable chez Bunny.")
    return data


def delete_video(guid: str) -> bool:
    """Supprime une vidéo chez Bunny. Ne lève jamais d'erreur : renvoie False si échec."""
    if not guid:
        return True
    try:
        _request("DELETE", f"/videos/{urllib.parse.quote(guid, safe='')}")
        return True
    except BunnyError:
        logger.warning("Suppression Bunny impossible pour la vidéo %s", guid)
        return False


def upload_credentials(guid: str) -> dict:
    """Autorisation d'envoi TUS pour UNE vidéo, à donner au navigateur (sans la clé API)."""
    _require_config()
    expires = int(time.time()) + settings.BUNNY_UPLOAD_TTL
    raw = f"{library_id()}{settings.BUNNY_STREAM_API_KEY}{expires}{guid}"
    return {
        "endpoint": TUS_ENDPOINT,
        "library_id": library_id(),
        "video_id": guid,
        "signature": hashlib.sha256(raw.encode()).hexdigest(),
        "expires": expires,
    }


# ---------------------------------------------------------------- liens signés (CDN)
def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def sign_url(path: str, expires: int, directory: str = "") -> str:
    """Signe une adresse du CDN (algorithme officiel Bunny, HMAC-SHA256, préfixe HS256-).

    - directory="" : jeton dans l'adresse (?token=…), valable pour ce seul fichier ;
    - directory="/guid/" : jeton dans le chemin (/bcdn_token=…), valable pour tout le dossier.
      Indispensable pour le HLS : le lecteur charge ensuite les segments du même dossier.
    Sans clé de signature configurée, l'adresse est renvoyée telle quelle.
    """
    host = cdn_hostname()
    path = "/" + path.lstrip("/")
    key = str(settings.BUNNY_STREAM_TOKEN_KEY or "")
    if not key:
        return f"https://{host}{path}"
    params = {"token_path": directory} if directory else {}
    signing_data = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    url_data = "&".join(f"{k}={urllib.parse.quote(v, safe='')}" for k, v in sorted(params.items()))
    message = (directory or path) + str(expires) + signing_data
    token = "HS256-" + _b64url(hmac.new(key.encode(), message.encode(), hashlib.sha256).digest())
    tail = f"&{url_data}" if url_data else ""
    if directory:
        return f"https://{host}/bcdn_token={token}{tail}&expires={expires}{path}"
    return f"https://{host}{path}?token={token}{tail}&expires={expires}"


def playlist_url(guid: str) -> str:
    """Adresse HLS signée, valable BUNNY_PLAY_TTL secondes pour la playlist et ses segments."""
    expires = int(time.time()) + settings.BUNNY_PLAY_TTL
    return sign_url(f"/{guid}/playlist.m3u8", expires, directory=f"/{guid}/")


def thumbnail_url(guid: str, filename: str = "") -> str:
    """Miniature signée. L'expiration est arrondie au jour : l'adresse reste identique
    toute la journée, ce qui laisse les navigateurs et le cache la réutiliser."""
    day = 86400
    expires = (int(time.time()) // day + 2) * day
    name = (filename or "thumbnail.jpg").strip("/")
    return sign_url(f"/{guid}/{name}", expires)


# ---------------------------------------------------------------- webhook
def verify_webhook(raw_body: bytes, signature: str) -> bool:
    """Signature X-BunnyStream-Signature : HMAC-SHA256 (hexadécimal) du corps brut,
    avec la clé en lecture seule de la bibliothèque."""
    key = str(settings.BUNNY_STREAM_READONLY_KEY or "")
    if not key or not signature:
        return False
    expected = hmac.new(key.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())
