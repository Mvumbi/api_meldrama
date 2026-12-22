"""Client de l'API Reeserva — encaissement Mobile Money par push USSD (https://reeserva.com/en/docs).

Appelé uniquement depuis le serveur : la clé ne quitte jamais Django. Chaque appel est journalisé
(ProviderCall) sans la clé et avec le numéro masqué. Le client valide le paiement sur son téléphone
(code secret saisi dans le menu USSD de son opérateur) : MelDrama ne voit jamais ce code.

Parcours : POST /payments/collect → push USSD sur le téléphone → Reeserva envoie payment.collected
ou payment.failed (webhook signé) → on redemande toujours l'état réel avec GET /payments/{id}.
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

PROVIDER = "reeserva"

# Pays et opérateurs couverts par Reeserva en collecte (documentation « Supported routes »), limités aux
# devises dont MelDrama a un taux dans le tableau de bord (F CFA XAF/XOF et franc congolais CDF).
COVERAGE = {
    "CG": ("XAF", ("mtn", "airtel")),
    "CD": ("CDF", ("mpesa", "airtel", "orange", "afrimoney")),
    "CM": ("XAF", ("mtn", "orange")),
    "GA": ("XAF", ("airtel", "moov")),
    "TD": ("XAF", ("airtel", "moov")),
    "CI": ("XOF", ("orange", "mtn", "wave", "moov")),
    "SN": ("XOF", ("orange", "wave", "free")),
    "BJ": ("XOF", ("mtn", "moov")),
    "TG": ("XOF", ("tmoney", "moov")),
    "BF": ("XOF", ("orange", "moov")),
    "ML": ("XOF", ("orange", "moov", "wave")),
    "NE": ("XOF", ("airtel",)),
}
# Codes internes MelDrama différents du code opérateur Reeserva.
OPERATOR_ALIASES = {"togocel": "tmoney", "telecel": "vodafone"}

MIN_AMOUNT = 100
MAX_AMOUNT = 500_000

# Statuts d'un paiement Reeserva (PaymentEntityDto.status)
STATUS_PENDING = "PENDING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_REVERSED = "REVERSED"


class ReeservaError(Exception):
    def __init__(self, message, status=None, payload=None, code=""):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}
        self.code = code


def is_configured():
    return bool(settings.REESERVA_API_KEY)


def key_mode():
    """'live' ou 'test' selon la clé configurée (rsk_live_… / rsk_test_…)."""
    return "live" if settings.REESERVA_API_KEY.startswith("rsk_live_") else "test"


def operator_code(operator):
    """Code opérateur attendu par Reeserva (minuscules) pour un opérateur MelDrama."""
    code = (operator.code or "").strip().lower()
    return OPERATOR_ALIASES.get(code, code)


def supports(country_code, operator=None):
    route = COVERAGE.get((country_code or "").upper())
    if route is None:
        return False
    return operator is None or operator_code(operator) in route[1]


def keys_problem():
    """Clé mal copiée (espace, caractère invisible…) : on le dit clairement. Ne renvoie jamais la valeur."""
    for name in ("REESERVA_API_KEY", "REESERVA_WEBHOOK_SECRET"):
        value = str(getattr(settings, name, "") or "")
        if value and (not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)):
            return f"{name} contient un caractère invalide (clé mal copiée ?)"
    key = str(settings.REESERVA_API_KEY or "")
    if key and not key.startswith(("rsk_live_", "rsk_test_")):
        return "REESERVA_API_KEY doit commencer par rsk_live_ ou rsk_test_"
    return ""


def _mask(value):
    value = str(value or "")
    return f"{value[:6]}•••{value[-2:]}" if len(value) > 8 else "•••"


def _sanitize(body):
    if not isinstance(body, dict):
        return {}
    clean = copy.deepcopy(body)
    for field in ("phone_number", "payerPhone", "phone"):
        if clean.get(field):
            clean[field] = _mask(clean[field])
    return clean


def _sanitize_response(payload):
    if not isinstance(payload, dict):
        return {}
    clean = copy.deepcopy(payload)
    data = clean.get("data")
    if isinstance(data, dict) and isinstance(data.get("metadata"), dict):
        meta = data["metadata"]
        for field in ("payerPhone", "phone", "phone_number"):
            if meta.get(field):
                meta[field] = _mask(meta[field])
    return clean


def _log_call(transaction, method, path, status, ok, started, body, response, error=""):
    from .models import ProviderCall

    try:
        ProviderCall.objects.create(
            transaction=transaction,
            method=method,
            endpoint=f"reeserva{path}"[:200],
            status_code=status,
            success=ok,
            duration_ms=int((time.monotonic() - started) * 1000),
            request_body=_sanitize(body),
            response_body=_sanitize_response(response),
            error=str(error)[:255],
        )
    except Exception:  # la trace ne doit jamais casser un paiement
        logger.exception("Impossible d'enregistrer l'appel Reeserva")


def _request(method, path, body=None, *, transaction=None, idempotency_key=None):
    if not is_configured():
        raise ReeservaError("Reeserva n'est pas configuré (clé API manquante).", code="NOT_CONFIGURED")
    problem = keys_problem()
    if problem:
        logger.error("Reeserva : %s", problem)
        _log_call(transaction, method, path, None, False, time.monotonic(), body, {}, problem)
        raise ReeservaError(problem, code="BAD_KEY")
    url = f"{settings.REESERVA_BASE_URL.rstrip('/')}{path}"
    if not url.startswith("https://"):
        raise ReeservaError("L'adresse Reeserva doit être en https.", code="INSECURE_URL")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Api-Key", settings.REESERVA_API_KEY)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "MelDrama/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if idempotency_key:
        req.add_header("Idempotency-Key", idempotency_key)

    started = time.monotonic()
    status = None
    try:
        with urllib.request.urlopen(req, timeout=settings.REESERVA_TIMEOUT) as resp:
            status = resp.status
            payload = json.loads(resp.read(1_000_000).decode() or "{}")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            payload = json.loads(exc.read(200_000).decode() or "{}")
        except ValueError:
            payload = {}
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        message = error.get("message") or payload.get("message") or "Erreur Reeserva."
        if isinstance(message, list):
            message = " ; ".join(str(m) for m in message)
        _log_call(transaction, method, path, status, False, started, body, payload, message)
        logger.warning("Reeserva %s %s -> HTTP %s (%s)", method, path, status, error.get("code", ""))
        raise ReeservaError(str(message), status=status, payload=payload,
                            code=str(error.get("code") or payload.get("code") or "")) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        _log_call(transaction, method, path, status, False, started, body, {}, exc)
        logger.warning("Reeserva %s %s injoignable : %s", method, path, exc)
        raise ReeservaError("Reeserva est momentanément injoignable.", code="NETWORK") from None

    ok = payload.get("success", True) is not False and isinstance(payload, dict)
    _log_call(transaction, method, path, status, ok, started, body, payload, "" if ok else "success=false")
    if not ok:
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        raise ReeservaError(error.get("message") or "Réponse Reeserva invalide.", status=status, payload=payload,
                            code=str(error.get("code") or ""))
    result = payload.get("data", payload)
    return result if isinstance(result, dict) else {}


def collect(*, amount, currency, country, operator, phone, description, transaction=None, idempotency_key=None):
    """Envoie la demande de paiement (push USSD) sur le téléphone du client."""
    # Corps strictement conforme au schéma officiel CollectDto (https://reeserva.com/openapi.json) :
    # operator, country, phone_number (E.164 sans « + », ex. 242061234567), amount, currency, notify_url.
    # Tout champ en plus peut faire refuser la demande par la validation de Reeserva (HTTP 400).
    body = {
        "operator": operator,
        "country": country,
        "amount": int(amount),
        "currency": currency,
    }
    for field in settings.REESERVA_PHONE_FIELDS or ["phone_number"]:
        body[field] = phone
    if getattr(settings, "REESERVA_SEND_DESCRIPTION", False) and description:
        body["description"] = description[:140]
    if settings.REESERVA_NOTIFY_URL:
        body["notify_url"] = settings.REESERVA_NOTIFY_URL
    return _request("POST", "/payments/collect", body, transaction=transaction, idempotency_key=idempotency_key)


def fcf_recharge(*, country, amount, phone, operator, otp_code=""):
    """Recharge du portefeuille FCF du pays (demande USSD/Mobile Money envoyée au téléphone).

    Attention : Reeserva n'accepte pas de clé anti-doublon sur cette route ; ne jamais la rappeler
    automatiquement (renvoi réseau) sous peine de double encaissement.
    """
    body = {"countryCode": country, "amount": int(amount), "phone": phone, "operator": operator}
    if otp_code:
        body["otpCode"] = otp_code
    return _request("POST", "/payment-links/fcf-recharge", body)


def fcf_withdraw(*, country, amount, phone, operator, recipient_name=""):
    """Retrait du portefeuille FCF vers un téléphone Mobile Money (débit réservé immédiatement)."""
    body = {"countryCode": country, "amount": int(amount), "phone": phone, "operator": operator}
    if recipient_name:
        body["recipientName"] = recipient_name[:80]
    return _request("POST", "/payment-links/fcf-withdraw", body)


def get_payment(payment_id, *, transaction=None):
    return _request("GET", f"/payments/{urllib.request.quote(str(payment_id), safe='')}", transaction=transaction)


def parse_signature(header):
    """« t=1714901970,v1=78897e… » → (t, [v1…])."""
    timestamp, signatures = "", []
    for part in str(header or "").split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value.strip()
        elif key == "v1" and value.strip():
            signatures.append(value.strip().lower())
    return timestamp, signatures


def verify_signature(raw_body: bytes, header: str) -> bool:
    """X-Riserva-Signature = t=<unix>,v1=HMAC_SHA256(t + "." + corps brut, secret). Fenêtre de 5 minutes."""
    secret = settings.REESERVA_WEBHOOK_SECRET
    timestamp, signatures = parse_signature(header)
    if not secret or not timestamp or not signatures:
        return False
    try:
        if abs(time.time() - int(timestamp)) > settings.REESERVA_WEBHOOK_TOLERANCE:
            return False
    except ValueError:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)
