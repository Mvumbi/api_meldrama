"""Client de l'API Marchand GeniusPay — utilisé pour le paiement par carte bancaire.

Appelé uniquement depuis le serveur : les clés ne quittent jamais Django. Chaque appel est
journalisé (ProviderCall) sans les clés, avec l'email et le téléphone masqués.
Le client saisit sa carte sur la page sécurisée GeniusPay : MelDrama ne voit jamais de numéro de carte.
"""

import copy
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request

from django.conf import settings

logger = logging.getLogger("apps.payments")


class GeniusPayError(Exception):
    def __init__(self, message, status=None, payload=None, code=""):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}
        self.code = code


PROVIDER = "geniuspay"


def is_configured():
    return bool(settings.GENIUSPAY_API_KEY and settings.GENIUSPAY_API_SECRET)


def key_environment():
    """'sandbox' ou 'live' selon la clé configurée."""
    return "live" if settings.GENIUSPAY_API_KEY.startswith("pk_live") else "sandbox"


def _mask(value):
    value = str(value or "")
    return f"{value[:5]}•••{value[-2:]}" if len(value) > 7 else "•••"


def _sanitize(body):
    """Copie du corps de requête sans données sensibles en clair."""
    if not isinstance(body, dict):
        return {}
    clean = copy.deepcopy(body)
    customer = clean.get("customer")
    if isinstance(customer, dict):
        if customer.get("phone"):
            customer["phone"] = _mask(customer["phone"])
        if customer.get("email"):
            name, _, domain = str(customer["email"]).partition("@")
            customer["email"] = f"{name[:2]}•••@{domain}"
    return clean


def _log_call(transaction, method, path, status, ok, started, body, response, error=""):
    from .models import ProviderCall

    try:
        ProviderCall.objects.create(
            transaction=transaction,
            method=method,
            endpoint=f"geniuspay{path}"[:200],
            status_code=status,
            success=ok,
            duration_ms=int((time.monotonic() - started) * 1000),
            request_body=_sanitize(body),
            response_body=response if isinstance(response, dict) else {},
            error=str(error)[:255],
        )
    except Exception:  # la trace ne doit jamais casser un paiement
        logger.exception("Impossible d'enregistrer l'appel GeniusPay")


def keys_problem():
    """Clé mal copiée (ex. « pk_live_x… » recopiée masquée depuis le tableau de bord GeniusPay) : on le dit
    clairement au lieu d'un faux « GeniusPay injoignable ». Ne renvoie jamais la valeur de la clé."""
    for name in ("GENIUSPAY_API_KEY", "GENIUSPAY_API_SECRET", "GENIUSPAY_WEBHOOK_SECRET"):
        value = str(getattr(settings, name, "") or "")
        if value and (not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)):
            return f"{name} contient un caractère invalide (clé mal copiée ?)"
    return ""


def _request(method, path, body=None, *, transaction=None, idempotency_key=None):
    if not is_configured():
        raise GeniusPayError("GeniusPay n'est pas configuré (clés API manquantes).", code="NOT_CONFIGURED")
    problem = keys_problem()
    if problem:
        logger.error("GeniusPay : %s", problem)
        _log_call(transaction, method, path, None, False, time.monotonic(), body, {}, problem)
        raise GeniusPayError(problem, code="BAD_KEY")
    url = f"{settings.GENIUSPAY_BASE_URL.rstrip('/')}{path}"
    if not url.startswith("https://"):
        raise GeniusPayError("L'adresse GeniusPay doit être en https.", code="INSECURE_URL")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-API-Key", settings.GENIUSPAY_API_KEY)
    req.add_header("X-API-Secret", settings.GENIUSPAY_API_SECRET)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "MelDrama/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if idempotency_key:
        req.add_header("Idempotency-Key", idempotency_key)

    started = time.monotonic()
    status = None
    try:
        with urllib.request.urlopen(req, timeout=settings.GENIUSPAY_TIMEOUT) as resp:
            status = resp.status
            payload = json.loads(resp.read(1_000_000).decode() or "{}")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            payload = json.loads(exc.read(200_000).decode() or "{}")
        except ValueError:
            payload = {}
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        message = error.get("message") or payload.get("message") or "Erreur GeniusPay."
        _log_call(transaction, method, path, status, False, started, body, payload, message)
        logger.warning("GeniusPay %s %s -> HTTP %s", method, path, status)
        raise GeniusPayError(message, status=status, payload=payload, code=error.get("code", "")) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        _log_call(transaction, method, path, status, False, started, body, {}, exc)
        logger.warning("GeniusPay %s %s injoignable : %s", method, path, exc)
        raise GeniusPayError("GeniusPay est momentanément injoignable.", code="NETWORK") from None

    ok = bool(payload.get("success", False))
    _log_call(transaction, method, path, status, ok, started, body, payload, "" if ok else "success=false")
    if not ok:
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        raise GeniusPayError(error.get("message") or "Réponse GeniusPay invalide.", status=status, payload=payload)
    return payload.get("data") or {}


def create_payment(body, *, transaction=None, idempotency_key=None):
    return _request("POST", "/payments", body, transaction=transaction, idempotency_key=idempotency_key)


def get_payment(reference, *, transaction=None):
    return _request("GET", f"/payments/{urllib.request.quote(str(reference), safe='')}", transaction=transaction)


def verify_signature(raw_body: bytes, timestamp: str, signature: str) -> bool:
    """Signature = HMAC-SHA256(timestamp + "." + corps brut, secret whsec_…), fenêtre de 5 minutes."""
    secret = settings.GENIUSPAY_WEBHOOK_SECRET
    if not secret or not timestamp or not signature:
        return False
    try:
        if abs(time.time() - int(timestamp)) > settings.GENIUSPAY_WEBHOOK_TOLERANCE:
            return False
    except ValueError:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())
