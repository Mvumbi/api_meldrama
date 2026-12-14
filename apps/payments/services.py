"""Logique de paiement : création chez GeniusPay, vérification, activation de l'abonnement, traçabilité.

Règle d'or : seul le serveur décide. Le montant vient de l'offre en base, l'abonnement n'est
activé qu'après confirmation par l'API GeniusPay (jamais sur la seule parole de l'app ou d'un webhook).
"""

import logging
import re
import threading
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, transaction as db_transaction
from django.utils import timezone

from apps.subscriptions.models import CHARGE_CURRENCY, PricingSettings
from apps.subscriptions.pricing import local_amount
from apps.subscriptions.services import grant_subscription

from . import geniuspay
from .models import Country, Operator, Transaction, TransactionEvent, WebhookEvent

logger = logging.getLogger("apps.payments")

DIGITS_RE = re.compile(r"\D")

# Statuts GeniusPay (API, webhook et SDK) -> statuts MelDrama
PROVIDER_STATUS = {
    "pending": Transaction.STATUS_PENDING,
    "initiated": Transaction.STATUS_PENDING,
    "processing": Transaction.STATUS_PROCESSING,
    "completed": Transaction.STATUS_COMPLETED,
    "success": Transaction.STATUS_COMPLETED,
    "paid": Transaction.STATUS_COMPLETED,
    "failed": Transaction.STATUS_FAILED,
    "cancelled": Transaction.STATUS_CANCELLED,
    "canceled": Transaction.STATUS_CANCELLED,
    "expired": Transaction.STATUS_EXPIRED,
    "refunded": Transaction.STATUS_REFUNDED,
}


class PaymentError(Exception):
    """Erreur affichable à l'utilisateur (message en clair, sans détail technique)."""

    def __init__(self, message, status=400, code="PAYMENT_ERROR"):
        super().__init__(message)
        self.status = status
        self.code = code


def log_event(tx, type_, message="", **data):
    TransactionEvent.objects.create(transaction=tx, type=type_, message=message[:255], data=data)


# ------------------------------------------------------------------ Numéros et opérateurs


def normalize_phone(country, raw):
    """Renvoie le numéro au format international (+242061234567) ou lève PaymentError."""
    raw = (raw or "").strip()
    digits = DIGITS_RE.sub("", raw)
    dial = country.dial_code.lstrip("+")
    if raw.startswith("+") or raw.startswith("00"):
        if raw.startswith("00"):
            digits = digits[2:]
        if not digits.startswith(dial):
            raise PaymentError(f"Ce numéro n'est pas un numéro {country.name} ({country.dial_code}).")
        national = digits[len(dial):]
    else:
        national = digits
    # Le 0 national se retire quand le pays ne le garde pas à l'international (ex. RDC : 081… -> +243 81…)
    if len(national) == country.phone_digits + 1 and national.startswith("0"):
        national = national[1:]
    if not 7 <= len(national) <= 12:
        raise PaymentError(f"Numéro incomplet. Exemple : {country.dial_code} " + "0" * country.phone_digits)
    return f"+{dial}{national}", national


def detect_operator(country, national):
    """Opérateur dont un préfixe correspond au numéro (préfixe le plus long), sinon None."""
    best, best_len = None, 0
    for op in country.operators.filter(is_active=True):
        for prefix in op.prefix_list:
            if national.startswith(prefix) and len(prefix) > best_len:
                best, best_len = op, len(prefix)
    return best


def check_operator_number(country, operator, national):
    """Contrôle strict : le numéro doit appartenir à l'opérateur choisi.

    - préfixes renseignés : longueur exacte + préfixe de l'opérateur obligatoires ;
    - numéro d'un autre opérateur du pays : refusé avec le bon nom ;
    - opérateur sans préfixe connu : seule la longueur est contrôlée (à compléter dans l'admin).
    """
    detected = detect_operator(country, national)
    if detected is not None and detected.pk != operator.pk:
        raise PaymentError(f"Ce numéro est un numéro {detected.name}, pas {operator.name}.")
    prefixes = operator.prefix_list
    if prefixes:
        if len(national) != country.phone_digits:
            raise PaymentError(
                f"Un numéro {operator.name} ({country.name}) a {country.phone_digits} chiffres après {country.dial_code}."
            )
        if not any(national.startswith(p) for p in prefixes):
            raise PaymentError(
                f"Ce numéro n'est pas un numéro {operator.name} {country.name}. "
                f"Il doit commencer par {', '.join(prefixes)} après {country.dial_code}."
            )
    elif not country.phone_digits - 1 <= len(national) <= country.phone_digits + 1:
        raise PaymentError(f"Numéro invalide : {country.phone_digits} chiffres attendus après {country.dial_code}.")


# ------------------------------------------------------------------ Anti-abus


def _guard_against_abuse(user):
    """Limites par compte, en plus des limites de fréquence par requête (throttles)."""
    now = timezone.now()
    recent_open = Transaction.objects.filter(
        user=user, status__in=Transaction.OPEN_STATUSES, created_at__gte=now - timedelta(minutes=15)
    ).count()
    if recent_open >= settings.PAYMENT_MAX_OPEN_PER_USER:
        raise PaymentError(
            "Tu as déjà des paiements en attente. Termine-les ou patiente quelques minutes.", 429, "TOO_MANY_PENDING"
        )
    daily = Transaction.objects.filter(user=user, created_at__gte=now - timedelta(hours=24)).count()
    if daily >= settings.PAYMENT_MAX_PER_DAY:
        raise PaymentError("Trop de tentatives de paiement aujourd'hui. Réessaie demain.", 429, "DAILY_LIMIT")


# ------------------------------------------------------------------ Création


def create_checkout(
    *, user, plan, method, country_code="", operator_code="", phone="", series=None,
    client_reference="", ip=None, user_agent="",
):
    if not geniuspay.is_configured():
        raise PaymentError("Le paiement n'est pas encore disponible. Réessaie un peu plus tard.", 503, "NOT_CONFIGURED")

    # Double appui ou renvoi après coupure réseau : on renvoie la même transaction.
    if client_reference:
        existing = Transaction.objects.filter(
            user=user, client_reference=client_reference, created_at__gte=timezone.now() - timedelta(minutes=30)
        ).first()
        if existing:
            return existing

    # Un seul paiement à la fois par compte (protège contre les rafales simultanées).
    lock_key = f"payments:checkout-lock:{user.pk}"
    if not cache.add(lock_key, 1, timeout=15):
        raise PaymentError("Un paiement est déjà en cours de création.", 429, "IN_PROGRESS")
    try:
        _guard_against_abuse(user)
        return _create_checkout(
            user=user, plan=plan, method=method, country_code=country_code.upper()[:2],
            operator_code=operator_code, phone=phone, series=series, client_reference=client_reference,
            ip=ip, user_agent=user_agent,
        )
    finally:
        cache.delete(lock_key)


def _create_checkout(*, user, plan, method, country_code, operator_code, phone, series, client_reference, ip, user_agent):
    country = Country.objects.filter(code=country_code, is_active=True).first() if country_code else None
    operator = None
    international = ""

    if method == Transaction.METHOD_MOBILE_MONEY:
        if country is None or not country.mobile_money_enabled:
            raise PaymentError("Le Mobile Money n'est pas disponible dans ce pays. Utilise la carte bancaire.")
        international, national = normalize_phone(country, phone)
        operator = country.operators.filter(code=operator_code, is_active=True).first()
        if operator is None:
            raise PaymentError("Choisis ton opérateur Mobile Money.")
        check_operator_number(country, operator, national)
        gateway = operator.gateway or country.mobile_money_gateway
    else:
        if country is not None and not country.card_enabled:
            raise PaymentError("La carte bancaire n'est pas disponible dans ce pays.")
        # Carte : on n'impose pas de passerelle (GeniusPay refuse "stripe" dans gateway) ;
        # payment_method "card" suffit, GeniusPay choisit la passerelle carte activée (Stripe).
        gateway = settings.GENIUSPAY_CARD_GATEWAY

    # Le montant est recalculé ici, au moment du paiement : prix en dollars × taux du tableau de bord.
    pricing = PricingSettings.load()
    amount = local_amount(plan.price_usd, pricing)
    tx = Transaction.objects.create(
        user=user, plan=plan, series=series, method=method, country=country, country_code=country_code,
        operator=operator, phone=international, gateway=gateway or "card", amount=amount, currency=CHARGE_CURRENCY,
        amount_usd=plan.price_usd, usd_rate=pricing.usd_rate,
        client_reference=client_reference[:64], ip_address=ip, user_agent=(user_agent or "")[:255],
    )
    log_event(
        tx, TransactionEvent.CREATED, f"{plan.name} · {plan.price_usd} $ → {amount} F · {tx.get_method_display()}",
        country=country_code, operator=operator.code if operator else "", gateway=gateway,
        series=series.slug if series else "", usd=str(plan.price_usd), rate=str(pricing.usd_rate),
    )

    body = {
        "amount": amount,
        # Toujours en XOF, explicitement : GeniusPay accepte d'autres devises mais les convertit à son propre taux.
        "currency": CHARGE_CURRENCY,
        "description": f"MelDrama — abonnement {plan.name} ({plan.price_usd} $)"[:500],
        "external_reference": str(tx.public_id),
        "customer": {"name": (user.full_name or user.email)[:100], "email": user.email},
        "metadata": {
            "transaction_id": str(tx.public_id), "user_id": str(user.pk), "plan": plan.code,
            "method": method, "operator": operator.code if operator else "",
            "price_usd": str(plan.price_usd), "usd_rate": str(pricing.usd_rate),
        },
    }
    if settings.GENIUSPAY_HOSTED_CHECKOUT:
        # Page sécurisée GeniusPay : le client y termine son paiement (pays et numéro pré-remplis).
        # Seule la carte est indiquée ; pour le Mobile Money, la page propose les opérateurs du pays.
        if method == Transaction.METHOD_CARD:
            body["payment_method"] = settings.GENIUSPAY_CARD_PAYMENT_METHOD
    else:
        # Mode direct : passerelle imposée, demande envoyée directement à l'opérateur.
        body["payment_method"] = (
            gateway if method == Transaction.METHOD_MOBILE_MONEY else settings.GENIUSPAY_CARD_PAYMENT_METHOD
        )
        if gateway:
            body["gateway"] = gateway
    if series is not None:
        body["metadata"]["series"] = series.slug
    if country_code:
        body["country"] = country_code
        body["customer"]["country"] = country_code
    if international:
        body["customer"]["phone"] = international
    if operator is not None and operator.provider_code and not settings.GENIUSPAY_HOSTED_CHECKOUT:
        body["mmo_provider"] = operator.provider_code
    if settings.PAYMENT_SUCCESS_URL:
        body["success_url"] = settings.PAYMENT_SUCCESS_URL
    if settings.PAYMENT_ERROR_URL:
        body["error_url"] = settings.PAYMENT_ERROR_URL

    try:
        data = geniuspay.create_payment(body, transaction=tx, idempotency_key=str(tx.public_id))
    except geniuspay.GeniusPayError as exc:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = str(exc)[:255]
        tx.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(tx, TransactionEvent.PROVIDER_ERROR, str(exc), http_status=exc.status, code=exc.code)
        raise PaymentError("Le paiement n'a pas pu être lancé. Vérifie tes informations et réessaie.", 502) from exc

    tx.reference = str(data.get("reference") or "")[:64]
    # Page sécurisée GeniusPay en priorité ; lien direct de la passerelle seulement à défaut.
    tx.checkout_url = _safe_url(data.get("checkout_url")) or _safe_url(data.get("payment_url"))
    tx.provider_status = str(data.get("status") or "")[:30]
    tx.provider_gateway = str(data.get("gateway") or "")[:30]
    tx.environment = str(data.get("environment") or geniuspay.key_environment())[:10]
    _store_amounts(tx, data)
    tx.save()
    log_event(tx, TransactionEvent.SENT, tx.reference, gateway=tx.provider_gateway, replay=bool(data.get("idempotent_replay")))
    return tx


def _safe_url(value):
    value = str(value or "")
    return value[:500] if value.startswith("https://") else ""


def _int_or_none(value):
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _store_amounts(tx, data):
    fees, net = _int_or_none(data.get("fees")), _int_or_none(data.get("net_amount"))
    if fees is not None and fees >= 0:
        tx.fees = fees
    if net is not None and net >= 0:
        tx.net_amount = net


# ------------------------------------------------------------------ Mise à jour depuis GeniusPay


@db_transaction.atomic
def apply_provider_data(tx_id, data, source="api"):
    """Applique l'état confirmé par GeniusPay. Idempotent : une transaction n'active qu'une période."""
    tx = Transaction.objects.select_for_update().select_related("plan", "user").get(pk=tx_id)
    now = timezone.now()
    provider_status = str(data.get("status") or "").lower()[:30]
    new_status = PROVIDER_STATUS.get(provider_status)
    old_status = tx.status

    tx.last_checked_at = now
    tx.provider_status = provider_status or tx.provider_status
    if data.get("gateway") or data.get("payment_method"):
        tx.provider_gateway = str(data.get("gateway") or data.get("payment_method"))[:30]
    _store_amounts(tx, data)

    if new_status == Transaction.STATUS_REFUNDED and old_status == Transaction.STATUS_COMPLETED:
        tx.status = Transaction.STATUS_REFUNDED
        _revoke_subscription(tx)
    elif tx.is_final:
        pass  # déjà réglée : rien ne change
    elif new_status == Transaction.STATUS_COMPLETED:
        received = _int_or_none(data.get("amount"))
        tx.amount_received = received
        problem = _verification_problem(tx, data)
        if received is None or received < tx.amount:
            tx.status = Transaction.STATUS_FAILED
            tx.failure_reason = f"Montant reçu {received} inférieur au prix {tx.amount}"
            log_event(tx, TransactionEvent.AMOUNT_MISMATCH, tx.failure_reason, source=source)
            logger.error("Transaction %s : %s", tx.public_id, tx.failure_reason)
        elif problem:
            tx.status = Transaction.STATUS_FAILED
            tx.failure_reason = problem[:255]
            log_event(tx, TransactionEvent.VERIFICATION_FAILED, problem, source=source)
            logger.error("Transaction %s refusée : %s", tx.public_id, problem)
        else:
            tx.subscription = grant_subscription(tx.user, tx.plan, amount_paid=tx.amount)
            tx.status = Transaction.STATUS_COMPLETED
            tx.completed_at = now
            log_event(
                tx, TransactionEvent.SUBSCRIPTION_GRANTED,
                f"Accès jusqu'au {timezone.localtime(tx.subscription.end_at):%d/%m/%Y %H:%M}",
                subscription_id=tx.subscription.pk,
            )
    elif new_status in (Transaction.STATUS_FAILED, Transaction.STATUS_CANCELLED, Transaction.STATUS_EXPIRED):
        tx.status = new_status
        tx.failure_reason = str(data.get("failure_reason") or data.get("message") or "")[:255]
    elif new_status == Transaction.STATUS_PROCESSING:
        tx.status = Transaction.STATUS_PROCESSING
    elif tx.created_at < now - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES):
        tx.status = Transaction.STATUS_EXPIRED
        log_event(tx, TransactionEvent.EXPIRED, "Délai de paiement dépassé")

    tx.save()
    if tx.status != old_status:
        log_event(tx, TransactionEvent.STATUS_CHANGED, f"{old_status} → {tx.status}", source=source)
    return tx


def _verification_problem(tx, data):
    """Contrôles avant d'ouvrir l'accès, en plus du montant. Renvoie le motif de refus, ou "".

    - devise : le paiement doit être en XOF (une autre devise voudrait dire un autre montant réel) ;
    - référence : la réponse doit concerner CE paiement ;
    - environnement : avec des clés live, un paiement de test (sandbox) n'ouvre jamais l'accès.
    """
    currency = str(data.get("currency") or "").upper()
    if currency and currency != (tx.currency or CHARGE_CURRENCY).upper():
        return f"Devise reçue {currency} au lieu de {tx.currency}"
    reference = str(data.get("reference") or "")
    if reference and tx.reference and reference != tx.reference:
        return f"Référence {reference} différente de {tx.reference}"
    environment = str(data.get("environment") or "").lower()
    if geniuspay.key_environment() == "live" and environment and environment != "live":
        return f"Paiement de test ({environment}) refusé en production"
    return ""


def _revoke_subscription(tx):
    """Remboursement : la période payée est retirée, les périodes suivantes sont avancées d'autant."""
    sub = tx.subscription
    if sub is None:
        return
    now = timezone.now()
    if sub.end_at <= now:
        return
    removed = sub.end_at - max(sub.start_at, now)
    old_end = sub.end_at
    sub.end_at = max(sub.start_at, now)
    sub.save(update_fields=["end_at"])
    later = type(sub).objects.filter(user=sub.user, start_at__gte=old_end).exclude(pk=sub.pk)
    for period in later:
        period.start_at -= removed
        period.end_at -= removed
        period.save(update_fields=["start_at", "end_at"])
    log_event(tx, TransactionEvent.SUBSCRIPTION_REVOKED, "Paiement remboursé : accès retiré", subscription_id=sub.pk)


def refresh_from_provider(tx, min_interval_seconds=4, source="app"):
    """Revérifie une transaction ouverte auprès de GeniusPay (au plus toutes les quelques secondes)."""
    if tx.is_final or not tx.reference:
        return tx
    if tx.last_checked_at and tx.last_checked_at > timezone.now() - timedelta(seconds=min_interval_seconds):
        return tx
    try:
        data = geniuspay.get_payment(tx.reference, transaction=tx)
    except geniuspay.GeniusPayError:
        Transaction.objects.filter(pk=tx.pk).update(last_checked_at=timezone.now())
        tx.refresh_from_db()
        return tx
    return apply_provider_data(tx.pk, data, source=source)


def expire_stale():
    """Clôt les transactions restées ouvertes au-delà du délai (lien GeniusPay expiré après 24 h)."""
    limit = timezone.now() - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES)
    count = 0
    for tx in Transaction.objects.filter(status__in=Transaction.OPEN_STATUSES, created_at__lt=limit):
        tx = refresh_from_provider(tx, min_interval_seconds=0, source="sync")
        if not tx.is_final:
            Transaction.objects.filter(pk=tx.pk).update(status=Transaction.STATUS_EXPIRED)
            log_event(tx, TransactionEvent.EXPIRED, "Délai de paiement dépassé")
            count += 1
    return count


# ------------------------------------------------------------------ Notifications (webhooks)


def extract_transaction_data(payload):
    """Le paiement se trouve dans data.transaction (doc GeniusPay) ; repli sur data."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    tx_data = data.get("transaction") if isinstance(data.get("transaction"), dict) else data
    return data, tx_data


def find_transaction(tx_data):
    metadata = tx_data.get("metadata") if isinstance(tx_data.get("metadata"), dict) else {}
    candidates = [metadata.get("transaction_id"), tx_data.get("external_reference")]
    for value in candidates:
        if value:
            try:
                tx = Transaction.objects.filter(public_id=str(value)).first()
            except (ValueError, Exception):
                tx = None
            if tx:
                return tx
    reference = str(tx_data.get("reference") or "")
    if reference:
        return Transaction.objects.filter(reference=reference).first()
    return None


def process_webhook(webhook_id):
    """Traitement d'une notification valide : on redemande toujours l'état réel à GeniusPay."""
    webhook = WebhookEvent.objects.filter(pk=webhook_id).select_related("transaction").first()
    if webhook is None:
        return
    tx = webhook.transaction
    try:
        if tx is None:
            webhook.status = WebhookEvent.STATUS_IGNORED
            webhook.error = "Transaction inconnue"
        else:
            log_event(tx, TransactionEvent.WEBHOOK, webhook.event_type, webhook_id=webhook.pk)
            confirmed = geniuspay.get_payment(tx.reference or webhook.reference, transaction=tx)
            apply_provider_data(tx.pk, confirmed, source="webhook")
            webhook.status = WebhookEvent.STATUS_PROCESSED
    except geniuspay.GeniusPayError as exc:
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    except Exception as exc:  # tracé, jamais silencieux
        logger.exception("Erreur de traitement du webhook %s", webhook_id)
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    webhook.processed_at = timezone.now()
    webhook.save(update_fields=["status", "error", "processed_at"])


def run_in_background(func, *args):
    """Réponse immédiate à GeniusPay (< 5 s), traitement juste après dans un fil séparé."""
    if not settings.PAYMENT_ASYNC_PROCESSING:
        func(*args)
        return

    def runner():
        close_old_connections()
        try:
            func(*args)
        finally:
            close_old_connections()

    db_transaction.on_commit(lambda: threading.Thread(target=runner, daemon=True).start())
