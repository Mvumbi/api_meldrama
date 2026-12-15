"""Client de l'API Monerails (encaissement Mobile Money par page de paiement hébergée).

Documentation : https://docs.monerails.com/api-reference/
Appelé uniquement depuis le serveur : la clé secrète ne quitte jamais Django. Chaque appel est
journalisé (ProviderCall) sans la clé.

- Base : https://api.monerails.com/v1 ; le mode (test ou live) vient de la clé (mr_test_ / mr_live_).
- Montants en unités mineures : francs entiers pour XAF/XOF, centimes (multiples de 100) pour CDF.
- Webhooks signés : en-tête Monerail-Signature « t=<horodatage>,v1=<hex> », HMAC-SHA256 de
  « <t>.<corps brut> » avec le secret complet (préfixe whsec_ compris), tolérance de 5 minutes.
"""

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger("apps.payments")

# Devises que MelDrama sait facturer (taux dans le tableau de bord) et que Monerails encaisse.
SUPPORTED_CURRENCIES = {"XAF", "XOF", "CDF"}
# Devises dont l'unité mineure est le centime (montant × 100, multiple de 100).
CENTIME_CURRENCIES = {"CDF"}
SIGNATURE_TOLERANCE = 300  # secondes


class MonerailsError(Exception):
    def __init__(self, message, status=None, code="", payload=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = payload or {}


def is_configured():
    return bool(settings.MONERAILS_API_KEY)


def key_mode():
    """'live' ou 'test' selon la clé configurée."""
    return "live" if str(settings.MONERAILS_API_KEY).startswith("mr_live_") else "test"


def keys_problem():
    """Clé mal copiée (caractère invisible, « … » d'une clé masquée) : motif clair, jamais la valeur."""
    for name in ("MONERAILS_API_KEY", "MONERAILS_WEBHOOK_SECRET"):
        value = str(getattr(settings, name, "") or "")
        if value and (not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)):
            return f"{name} contient un caractère invalide (clé mal copiée ?)"
    key = str(settings.MONERAILS_API_KEY or "")
    if key and not key.startswith(("mr_test_", "mr_live_")):
        return "MONERAILS_API_KEY doit commencer par mr_test_ ou mr_live_"
    return ""


def to_minor(amount, currency):
    return int(amount) * 100 if currency in CENTIME_CURRENCIES else int(amount)


def from_minor(value, currency):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value // 100 if currency in CENTIME_CURRENCIES else value


def _log_call(transaction, method, path, status, ok, started, body, response, error=""):
    from .models import ProviderCall

    try:
        ProviderCall.objects.create(
            transaction=transaction,
            method=method,
            endpoint=path[:200],
            status_code=status,
            success=ok,
            duration_ms=int((time.monotonic() - started) * 1000),
            request_body=body if isinstance(body, dict) else {},
            response_body=response if isinstance(response, dict) else {},
            error=str(error)[:255],
        )
    except Exception:  # la trace ne doit jamais casser un paiement
        logger.exception("Impossible d'enregistrer l'appel Monerails")


def _request(method, path, body=None, *, transaction=None, idempotency_key=None):
    if not is_configured():
        raise MonerailsError("Monerails n'est pas configuré (clé API manquante).", code="NOT_CONFIGURED")
    started = time.monotonic()
    problem = keys_problem()
    if problem:
        logger.error("Monerails : %s", problem)
        _log_call(transaction, method, path, None, False, started, body, {}, problem)
        raise MonerailsError(problem, code="BAD_KEY")

    url = f"{settings.MONERAILS_BASE_URL.rstrip('/')}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {settings.MONERAILS_API_KEY}")
    req.add_header("Accept", "application/json")
    req.add_header("Accept-Language", "fr")
    req.add_header("User-Agent", "MelDrama/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if idempotency_key:
        req.add_header("Idempotency-Key", str(idempotency_key)[:255])

    try:
        with urllib.request.urlopen(req, timeout=settings.MONERAILS_TIMEOUT) as resp:
            status = resp.status
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read() or b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _log_call(transaction, method, path, None, False, started, body, {}, exc.__class__.__name__)
        raise MonerailsError("Monerails est momentanément injoignable.", code="NETWORK") from None

    try:
        payload = json.loads(raw.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        payload = {}
    ok = 200 <= status < 300
    error = payload.get("error") if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else {}
    _log_call(
        transaction, method, path, status, ok, started, body, payload,
        "" if ok else f"{error.get('code', '')} {error.get('message', '')}".strip(),
    )
    if not ok:
        raise MonerailsError(
            str(error.get("message") or f"Erreur Monerails ({status})")[:255],
            status=status, code=str(error.get("code") or ""), payload=payload,
        )
    return payload if isinstance(payload, dict) else {}


def create_checkout_session(body, *, transaction=None, idempotency_key=None):
    return _request("POST", "/checkout/sessions", body, transaction=transaction, idempotency_key=idempotency_key)


def get_checkout_session(session_id, *, transaction=None):
    return _request("GET", f"/checkout/sessions/{urllib.parse.quote(str(session_id), safe='')}", transaction=transaction)


def get_collection(collection_id, *, transaction=None):
    return _request("GET", f"/collections/{urllib.parse.quote(str(collection_id), safe='')}", transaction=transaction)


def verify_signature(raw_body: bytes, header: str, now=None) -> bool:
    """Vérifie l'en-tête Monerail-Signature (« t=…,v1=…[,v1=…] » pendant une rotation de secret)."""
    secret = str(settings.MONERAILS_WEBHOOK_SECRET or "")
    if not secret or not header:
        return False
    timestamp, signatures = "", []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1" and value:
            signatures.append(value.strip().lower())
    if not timestamp.isdigit() or not signatures:
        return False
    if abs((now or time.time()) - int(timestamp)) > SIGNATURE_TOLERANCE:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)
