"""Client de l'API MaishaPay — paiement par carte bancaire (Visa, Mastercard, American Express).

Le client saisit sa carte sur la page hébergée par MaishaPay (CyberSource) : MelDrama ne voit,
ne reçoit et ne stocke jamais de numéro de carte.

- Lancer : POST /collect/v3/store/card → `paymentPage` vers laquelle rediriger le client.
- Vérifier : POST /transaction/rest/v2/check?useRef=1 avec notre référence marchand.
- Les clés (publique + secrète) partent dans le corps JSON, comme l'exige MaishaPay : elles ne quittent
  jamais Django et sont retirées de toutes les traces (ProviderCall).
- gatewayMode : "0" = bac à sable, "1" = production. Une clé live commence par MP-LIVE.
"""

import json
import logging
import time
import urllib.error
import urllib.request
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings

logger = logging.getLogger("apps.payments")

PROVIDER = "maishapay"
CURRENCY = "USD"
# Marques de carte proposées (valeur envoyée à MaishaPay → libellé)
CARD_PROVIDERS = {"VISA": "Visa", "MASTERCARD": "Mastercard", "AMEX": "American Express"}
SECRET_FIELDS = ("publicApiKey", "secretApiKey")


class MaishaPayError(Exception):
    def __init__(self, message, status=None, code="", payload=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = payload or {}


def is_configured():
    return bool(settings.MAISHAPAY_PUBLIC_KEY and settings.MAISHAPAY_SECRET_KEY and settings.MAISHAPAY_CALLBACK_URL)


def gateway_mode() -> str:
    return "1" if str(settings.MAISHAPAY_GATEWAY_MODE).strip() == "1" else "0"


def key_mode() -> str:
    return "live" if gateway_mode() == "1" else "test"


def keys_problem():
    """Clé mal copiée ou incohérente avec le mode : motif clair, jamais la valeur."""
    for name in ("MAISHAPAY_PUBLIC_KEY", "MAISHAPAY_SECRET_KEY"):
        value = str(getattr(settings, name, "") or "")
        if value and (not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)):
            return f"{name} contient un caractère invalide (clé mal copiée ?)"
    public = str(settings.MAISHAPAY_PUBLIC_KEY or "").upper()
    if gateway_mode() == "1" and public and "LIVE" not in public:
        return "MAISHAPAY_GATEWAY_MODE=1 (production) mais la clé publique n'est pas une clé live"
    if gateway_mode() == "0" and "LIVE" in public:
        return "Clé live MaishaPay utilisée en mode bac à sable (MAISHAPAY_GATEWAY_MODE=0)"
    return ""


def cents(value) -> int | None:
    """Montant en dollars (« 0.82 », 1.03…) → centimes entiers."""
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return None


def dollars(amount_cents: int) -> str:
    return f"{Decimal(amount_cents) / 100:.2f}"


def _clean(body):
    if not isinstance(body, dict):
        return {}
    return {k: ("***" if k in SECRET_FIELDS else v) for k, v in body.items()}


def _log_call(transaction, method, path, status, ok, started, body, response, error=""):
    from .models import ProviderCall

    try:
        ProviderCall.objects.create(
            transaction=transaction, method=method, endpoint=f"maishapay{path}"[:200], status_code=status,
            success=ok, duration_ms=int((time.monotonic() - started) * 1000),
            request_body=_clean(body), response_body=response if isinstance(response, dict) else {},
            error=str(error)[:255],
        )
    except Exception:  # la trace ne doit jamais casser un paiement
        logger.exception("Impossible d'enregistrer l'appel MaishaPay")


def _post(path, body, *, transaction=None):
    if not is_configured():
        raise MaishaPayError("MaishaPay n'est pas configuré (clés ou adresse de retour manquantes).", code="NOT_CONFIGURED")
    started = time.monotonic()
    problem = keys_problem()
    if problem:
        logger.error("MaishaPay : %s", problem)
        _log_call(transaction, "POST", path, None, False, started, body, {}, problem)
        raise MaishaPayError(problem, code="BAD_KEY")

    full = {
        "gatewayMode": gateway_mode(),
        "publicApiKey": settings.MAISHAPAY_PUBLIC_KEY,
        "secretApiKey": settings.MAISHAPAY_SECRET_KEY,
        **body,
    }
    url = f"{settings.MAISHAPAY_BASE_URL.rstrip('/')}{path}"
    req = urllib.request.Request(url, data=json.dumps(full).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "MelDrama/1.0")
    try:
        with urllib.request.urlopen(req, timeout=settings.MAISHAPAY_TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read() or b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _log_call(transaction, "POST", path, None, False, started, full, {}, exc.__class__.__name__)
        raise MaishaPayError("MaishaPay est momentanément injoignable.", code="NETWORK") from None

    try:
        payload = json.loads(raw.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    ok = 200 <= status < 300
    message = str(payload.get("transactionDescription") or payload.get("message") or payload.get("error") or "")
    _log_call(transaction, "POST", path, status, ok, started, full, payload, "" if ok else message or f"HTTP {status}")
    if not ok:
        raise MaishaPayError(message[:255] or f"Erreur MaishaPay ({status})", status=status, payload=payload)
    return payload


def init_card_payment(*, reference, amount_cents, customer, provider, callback_url, transaction=None):
    """Lance la collecte par carte ; renvoie la réponse (transactionId, transactionStatus, paymentPage)."""
    body = {
        "transactionReference": reference,
        "order": {
            "amount": dollars(amount_cents),
            "currency": CURRENCY,
            "customerFirstname": customer.get("first_name", ""),
            "customerLastname": customer.get("last_name", ""),
            "customerAddress": customer.get("address", ""),
            "customerCity": customer.get("city", ""),
            "customerPhoneNumber": customer.get("phone", ""),
            "customerEmailAdress": customer.get("email", ""),
        },
        "paymentChannel": {"channel": "CARD", "provider": provider, "callbackUrl": callback_url},
    }
    return _post("/collect/v3/store/card", body, transaction=transaction)


def check_transaction(reference, *, transaction=None):
    """État réel d'une transaction, retrouvée par notre référence marchand."""
    return _post("/transaction/rest/v2/check?useRef=1", {"transactionId": str(reference)}, transaction=transaction)
