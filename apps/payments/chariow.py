"""Client de l'API Chariow — paiement sur la page sécurisée du partenaire (https://chariow.dev).

Parcours (Mobile Money ET carte bancaire, gérés par Chariow) :
1. MelDrama crée la vente : POST /v1/checkout (produit Chariow lié à l'offre, client, adresse de retour).
2. Le client est redirigé vers `payment.checkout_url` (page Chariow), paie, puis revient sur MelDrama.
3. Chariow envoie une « Pulse » signée (successful.sale / failed.sale / abandoned.sale).
4. MelDrama redemande TOUJOURS l'état réel de la vente (GET /v1/sales/{id}) avant d'ouvrir l'accès :
   ni le retour du client ni la notification ne suffisent.

Appelé uniquement depuis le serveur : la clé (sk_live_… / sk_test_…) ne quitte jamais Django. Chaque
appel est journalisé (ProviderCall) sans la clé, avec email et téléphone masqués.
"""

import copy
import hashlib
import hmac
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from django.conf import settings

logger = logging.getLogger("apps.payments")

PROVIDER = "chariow"

# Statuts d'une vente Chariow (GET /v1/sales/{id})
STATUS_INITIATED = "initiated"
STATUS_AWAITING = "awaiting_payment"
STATUS_COMPLETED = "completed"
STATUS_SETTLED = "settled"
STATUS_FAILED = "failed"
STATUS_ABANDONED = "abandoned"
PAID_STATUSES = {STATUS_COMPLETED, STATUS_SETTLED}

# Événements Pulse utiles au paiement
HANDLED_EVENTS = {"successful.sale", "failed.sale", "abandoned.sale"}

# Identifiant de vente Chariow (ex. « SALE45B8DINH7N5JNS2 ») : lettres, chiffres, « _ » et « - » seulement.
SALE_ID = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


class ChariowError(Exception):
    def __init__(self, message, status=None, payload=None, code=""):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}
        self.code = code


def products():
    """Offre MelDrama → produit Chariow, depuis CHARIOW_PRODUCTS (« weekly=prd_…,monthly=prd_…,yearly=prd_… »)."""
    mapping = {}
    for part in str(settings.CHARIOW_PRODUCTS or "").split(","):
        plan, _, product = part.partition("=")
        if plan.strip() and product.strip():
            mapping[plan.strip().lower()] = product.strip()
    return mapping


def product_for(plan):
    return products().get((plan.code or "").lower(), "")


def is_configured():
    return bool(settings.CHARIOW_API_KEY and settings.CHARIOW_PULSE_SECRET and products())


def key_mode():
    """'live' ou 'test' selon la clé configurée.

    Les clés Chariow commencent par « sk_ » sans indiquer de mode : seule une clé « sk_test_… » est
    considérée comme une clé de test."""
    return "test" if str(settings.CHARIOW_API_KEY).startswith("sk_test_") else "live"


def keys_problem():
    """Clé mal copiée (espace, caractère invisible…) : on le dit clairement. Ne renvoie jamais la valeur."""
    for name in ("CHARIOW_API_KEY", "CHARIOW_PULSE_SECRET"):
        value = str(getattr(settings, name, "") or "")
        if value and (not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)):
            return f"{name} contient un caractère invalide (clé mal copiée ?)"
    if settings.CHARIOW_PULSE_SECRET and not str(settings.CHARIOW_PULSE_SECRET).startswith("whsec_"):
        return "CHARIOW_PULSE_SECRET doit commencer par whsec_"
    return ""


def amount_value(money):
    """Montant Chariow ({"value": …, "currency": …}) → Decimal, ou None s'il est illisible."""
    if not isinstance(money, dict):
        return None
    try:
        value = Decimal(str(money.get("value")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value.is_finite() and value >= 0 else None


def amount_currency(money):
    return str(money.get("currency") or "").upper()[:3] if isinstance(money, dict) else ""


# ------------------------------------------------------------------ Journal (sans données sensibles)
def _mask_email(value):
    name, _, domain = str(value or "").partition("@")
    return f"{name[:2]}•••@{domain}" if domain else "•••"


def _mask_digits(value):
    value = str(value or "")
    return f"{value[:3]}•••{value[-2:]}" if len(value) > 6 else "•••"


def scrub(obj):
    """Masque emails, téléphones, adresses IP et liens signés dans une copie du contenu journalisé."""
    if isinstance(obj, dict):
        clean = {}
        for key, value in obj.items():
            low = str(key).lower()
            if low == "email" or low.endswith("_email"):
                clean[key] = _mask_email(value)
            elif low in ("number", "phone", "phone_number", "customer_ip", "ip_address", "ip") and isinstance(value, (str, int)):
                clean[key] = _mask_digits(value)
            elif low in ("checkout_url", "invoice_download_url", "certificate_url", "url") and isinstance(value, str):
                clean[key] = value.split("?", 1)[0]  # sans les paramètres (téléphone, signature)
            else:
                clean[key] = scrub(value)
        return clean
    if isinstance(obj, list):
        return [scrub(v) for v in obj[:50]]
    return obj


def _log_call(transaction, method, path, status, ok, started, body, response, error=""):
    from .models import ProviderCall

    try:
        ProviderCall.objects.create(
            transaction=transaction,
            method=method,
            endpoint=f"chariow{path}"[:200],
            status_code=status,
            success=ok,
            duration_ms=int((time.monotonic() - started) * 1000),
            request_body=scrub(copy.deepcopy(body)) if isinstance(body, dict) else {},
            response_body=scrub(copy.deepcopy(response)) if isinstance(response, dict) else {},
            error=str(error)[:255],
        )
    except Exception:  # la trace ne doit jamais casser un paiement
        logger.exception("Impossible d'enregistrer l'appel Chariow")


def _request(method, path, body=None, *, transaction=None):
    if not settings.CHARIOW_API_KEY:
        raise ChariowError("Chariow n'est pas configuré (clé API manquante).", code="NOT_CONFIGURED")
    problem = keys_problem()
    if problem:
        logger.error("Chariow : %s", problem)
        _log_call(transaction, method, path, None, False, time.monotonic(), body, {}, problem)
        raise ChariowError(problem, code="BAD_KEY")
    url = f"{settings.CHARIOW_BASE_URL.rstrip('/')}{path}"
    if not url.startswith("https://"):
        raise ChariowError("L'adresse Chariow doit être en https.", code="INSECURE_URL")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {settings.CHARIOW_API_KEY}")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "MelDrama/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/json")

    started = time.monotonic()
    status = None
    try:
        with urllib.request.urlopen(req, timeout=settings.CHARIOW_TIMEOUT) as resp:
            status = resp.status
            payload = json.loads(resp.read(1_000_000).decode() or "{}")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            payload = json.loads(exc.read(200_000).decode() or "{}")
        except ValueError:
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        message = payload.get("message") or "Erreur Chariow."
        errors = payload.get("errors") if isinstance(payload.get("errors"), dict) else {}
        if errors:
            first = next(iter(errors.values()))
            message = f"{message} ({first[0] if isinstance(first, list) and first else first})"
        _log_call(transaction, method, path, status, False, started, body, payload, message)
        logger.warning("Chariow %s %s -> HTTP %s", method, path, status)
        raise ChariowError(str(message)[:300], status=status, payload=payload) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        _log_call(transaction, method, path, status, False, started, body, {}, exc)
        logger.warning("Chariow %s %s injoignable : %s", method, path, exc)
        raise ChariowError("Chariow est momentanément injoignable.", code="NETWORK") from None

    if not isinstance(payload, dict):
        _log_call(transaction, method, path, status, False, started, body, {}, "Réponse illisible")
        raise ChariowError("Réponse Chariow invalide.", status=status)
    _log_call(transaction, method, path, status, True, started, body, payload)
    result = payload.get("data", payload)
    return result if isinstance(result, dict) else {}


# ------------------------------------------------------------------ Appels
def init_checkout(*, product_id, email, first_name, last_name, phone_number, phone_country, redirect_url,
                  metadata=None, customer_ip=None, transaction=None):
    """Crée la vente et renvoie la réponse Chariow (step, purchase, payment.checkout_url)."""
    body = {
        "product_id": product_id,
        "email": email,
        "first_name": first_name[:50],
        "last_name": last_name[:50],
        "phone": {"number": phone_number, "country_code": phone_country},
        "redirect_url": redirect_url[:2048],
    }
    if settings.CHARIOW_PAYMENT_CURRENCY:
        body["payment_currency"] = settings.CHARIOW_PAYMENT_CURRENCY
    if metadata:
        # 10 clés au plus, valeurs de 255 caractères au plus (renvoyées dans les Pulses).
        body["custom_metadata"] = {str(k)[:40]: str(v)[:255] for k, v in list(metadata.items())[:10]}
    if customer_ip:
        body["customer_ip"] = customer_ip
    return _request("POST", "/checkout", body, transaction=transaction)


def get_sale(sale_id, *, transaction=None):
    """État réel d'une vente (source de vérité avant d'ouvrir l'accès)."""
    if not SALE_ID.match(str(sale_id or "")):
        raise ChariowError("Identifiant de vente Chariow invalide.", code="BAD_ID")
    return _request("GET", f"/sales/{urllib.parse.quote(sale_id, safe='')}", transaction=transaction)


def verify_signature(raw_body: bytes, header: str) -> bool:
    """En-tête x-chariow-signature = « sha256=<hex> », HMAC-SHA256 du corps brut avec le secret de la Pulse."""
    secret = str(settings.CHARIOW_PULSE_SECRET or "")
    if not secret or not header:
        return False
    scheme, _, received = header.strip().partition("=")
    if scheme.lower() != "sha256" or not re.fullmatch(r"[0-9a-fA-F]{64}", received or ""):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received.lower())
