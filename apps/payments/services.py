"""Logique de paiement : Reeserva (Mobile Money), MaishaPay (carte bancaire), vérification, activation.

Règle d'or : seul le serveur décide. Le montant vient de l'offre en base (prix en dollars × taux),
l'abonnement n'est activé qu'après confirmation par l'API du prestataire (jamais sur la seule parole
de l'app, du retour sur la page de succès ou d'un webhook).

Mobile Money (Reeserva) : pays, opérateur et numéro choisis dans l'app → montant dans la devise du pays
(XAF, XOF ou CDF) → demande de paiement envoyée sur le téléphone (push USSD) → le client valide avec son
code secret → Reeserva confirme (webhook signé, puis vérification GET /payments/{id}) → contrôles
(identifiant, montant, devise) → accès Premium. Monerails reste disponible (MOBILE_MONEY_PROVIDER=monerails).

Carte bancaire (tous les pays) : montant en dollars (prix de l'offre) → page MaishaPay (CyberSource) →
retour du client sur notre callback → vérification auprès de l'API MaishaPay → accès Premium.

Chariow (prioritaire dès qu'il est configuré) : clic sur l'offre → page sécurisée Chariow, où le client
choisit Mobile Money ou carte → retour sur MelDrama → Pulse signée → vérification GET /sales/{id}
(produit, statut, montant, devise) → accès Premium.
"""

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, transaction as db_transaction
from django.db.models import Q
from django.utils import timezone

from apps.subscriptions.models import PricingSettings
from apps.subscriptions.pricing import local_amount, rate_for
from apps.subscriptions.services import grant_subscription

from . import chariow, maishapay, monerails, reeserva
from .models import CENT_CURRENCIES, Country, Transaction, TransactionEvent, WebhookEvent

logger = logging.getLogger("apps.payments")

PROVIDER = "monerails"

# Statut d'une session de paiement Monerails -> statut MelDrama
SESSION_STATUS = {
    "open": Transaction.STATUS_PENDING,
    "complete": Transaction.STATUS_COMPLETED,
    "expired": Transaction.STATUS_EXPIRED,
    "canceled": Transaction.STATUS_CANCELLED,
}


class PaymentError(Exception):
    """Erreur affichable à l'utilisateur (message en clair, sans détail technique)."""

    def __init__(self, message, status=400, code="PAYMENT_ERROR"):
        super().__init__(message)
        self.status = status
        self.code = code


def log_event(tx, type_, message="", **data):
    TransactionEvent.objects.create(transaction=tx, type=type_, message=message[:255], data=data)


def mobile_money_provider_name():
    """Prestataire du Mobile Money choisi dans le .env (MOBILE_MONEY_PROVIDER) : reeserva ou monerails."""
    return PROVIDER if settings.MOBILE_MONEY_PROVIDER == PROVIDER else reeserva.PROVIDER


def mobile_money_configured():
    return monerails.is_configured() if mobile_money_provider_name() == PROVIDER else reeserva.is_configured()


def mobile_money_currency(country):
    """Devise débitée en Mobile Money : toujours celle du pays (XAF, XOF ou CDF)."""
    return country.currency


def mobile_money_operators(country):
    """Opérateurs actifs du pays réellement payables chez le prestataire (Reeserva : sa liste officielle)."""
    ops = [op for op in country.operators.all() if op.is_active]
    if mobile_money_provider_name() == reeserva.PROVIDER:
        ops = [op for op in ops if reeserva.supports(country.code, op)]
    return ops


def payable_countries():
    """Pays où le Mobile Money est ouvert chez le prestataire choisi."""
    qs = Country.objects.filter(is_active=True, mobile_money_enabled=True)
    if mobile_money_provider_name() == PROVIDER:
        return qs.filter(currency__in=monerails.SUPPORTED_CURRENCIES)
    ids = [
        c.pk for c in qs.filter(code__in=list(reeserva.COVERAGE)).prefetch_related("operators")
        if c.currency == reeserva.COVERAGE[c.code][0] and mobile_money_operators(c)
    ]
    return qs.filter(pk__in=ids)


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


def create_checkout(*, user, plan, country_code="", series=None, client_reference="", ip=None, user_agent="",
                    method="", card_provider="", card_holder=("", ""), operator="", phone="", **_ignored):
    """Crée la transaction et lance le paiement chez le prestataire.

    - Carte : page sécurisée MaishaPay (type de carte et titulaire demandés dans l'app).
    - Mobile Money : page sécurisée Chariow (l'ancien parcours direct Reeserva / Monerails est désactivé,
      sauf si DIRECT_MOBILE_MONEY_ENABLED est activé).
    """
    direct_mobile_money = settings.DIRECT_MOBILE_MONEY_ENABLED and (
        method == Transaction.METHOD_MOBILE_MONEY or (not method and not partner_checkout_enabled())
    )
    if method != Transaction.METHOD_CARD and not direct_mobile_money:
        return _with_checkout_guards(
            user, client_reference,
            lambda: _create_chariow_checkout(
                user=user, plan=plan, series=series, client_reference=client_reference, ip=ip,
                user_agent=user_agent, phone=phone, phone_country=(country_code or "").upper()[:2],
            ),
        )
    card = method == Transaction.METHOD_CARD
    configured = card_configured() if card else mobile_money_configured()
    if not configured or not settings.PAYMENT_SUCCESS_URL:
        raise PaymentError("Le paiement n'est pas encore disponible. Réessaie un peu plus tard.", 503, "NOT_CONFIGURED")

    # Double appui ou renvoi après coupure réseau : on renvoie la même transaction (sauf si elle a échoué).
    if client_reference:
        existing = Transaction.objects.filter(
            user=user, client_reference=client_reference, created_at__gte=timezone.now() - timedelta(minutes=30)
        ).exclude(status=Transaction.STATUS_FAILED).first()
        if existing:
            return existing

    # Un seul paiement à la fois par compte (protège contre les rafales simultanées).
    lock_key = f"payments:checkout-lock:{user.pk}"
    if not cache.add(lock_key, 1, timeout=30):
        raise PaymentError("Un paiement est déjà en cours de création.", 429, "IN_PROGRESS")
    try:
        _guard_against_abuse(user)
        common = dict(
            user=user, plan=plan, country_code=(country_code or "").upper()[:2], series=series,
            client_reference=client_reference, ip=ip, user_agent=user_agent,
        )
        if card:
            return _create_card_checkout(**common, card_provider=card_provider, card_holder=card_holder)
        if mobile_money_provider_name() == reeserva.PROVIDER:
            return _create_reeserva_checkout(**common, operator_code=operator, phone=phone)
        return _create_checkout(**common)
    finally:
        cache.delete(lock_key)


def _create_checkout(*, user, plan, country_code, series, client_reference, ip, user_agent):
    country = payable_countries().filter(code=country_code).first() if country_code else None
    if country is None:
        raise PaymentError("Choisis ton pays : le paiement Mobile Money n'est pas encore ouvert pour ce pays.")

    # Montant recalculé ici, au moment du paiement : prix en dollars × taux du tableau de bord.
    currency = country.currency
    pricing = PricingSettings.load()
    amount = local_amount(plan.price_usd, pricing, currency)
    rate = rate_for(currency, pricing)
    tx = Transaction.objects.create(
        user=user, plan=plan, series=series, method=Transaction.METHOD_MOBILE_MONEY, country=country,
        country_code=country.code, gateway=PROVIDER, amount=amount, currency=currency,
        amount_usd=plan.price_usd, usd_rate=rate,
        client_reference=client_reference[:64], ip_address=ip, user_agent=(user_agent or "")[:255],
    )
    log_event(
        tx, TransactionEvent.CREATED, f"{plan.name} · {plan.price_usd} $ → {amount} {currency} · {country.name}",
        country=country.code, series=series.slug if series else "", usd=str(plan.price_usd), rate=str(rate),
    )

    body = {
        "currency": currency,
        "amount_type": "fixed",
        "amount": monerails.to_minor(amount, currency),
        "title": f"MelDrama Premium — {plan.name}"[:80],
        "description": f"Abonnement {plan.name} ({plan.duration_days} jours) · {plan.price_usd} $"[:500],
        "countries": [country.code],
        "success_url": settings.PAYMENT_SUCCESS_URL,
        "client_reference": str(tx.public_id),
        "expires_at": (timezone.now() + timedelta(minutes=settings.PAYMENT_PENDING_MINUTES)).isoformat(),
        "metadata": {
            "transaction_id": str(tx.public_id), "user_id": str(user.pk), "plan": plan.code,
            "price_usd": str(plan.price_usd), "rate": str(rate),
        },
    }
    if settings.PAYMENT_ERROR_URL:
        body["cancel_url"] = settings.PAYMENT_ERROR_URL
    if series is not None:
        body["metadata"]["series"] = series.slug[:500]

    try:
        data = monerails.create_checkout_session(body, transaction=tx, idempotency_key=str(tx.public_id))
    except monerails.MonerailsError as exc:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = str(exc)[:255]
        tx.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(tx, TransactionEvent.PROVIDER_ERROR, str(exc), http_status=exc.status, code=exc.code)
        raise PaymentError("Le paiement n'a pas pu être lancé. Réessaie dans un instant.", 503) from exc

    tx.reference = str(data.get("id") or "")[:64]
    tx.checkout_url = _safe_url(data.get("url"))
    tx.provider_status = str(data.get("status") or "")[:30]
    tx.provider_gateway = PROVIDER
    tx.environment = "live" if data.get("livemode") else "test"
    tx.save()
    if not tx.reference or not tx.checkout_url:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = "Réponse Monerails incomplète (identifiant ou page de paiement manquant)"
        tx.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(tx, TransactionEvent.PROVIDER_ERROR, tx.failure_reason)
        raise PaymentError("Le paiement n'a pas pu être lancé. Réessaie dans un instant.", 503)
    log_event(tx, TransactionEvent.SENT, tx.reference, mode=tx.environment)
    return tx


# ------------------------------------------------------------------ Chariow (page du partenaire)


def partner_checkout_enabled():
    """Parcours « page partenaire » (Chariow) actif : le site et l'app l'utilisent à la place des autres."""
    return bool(settings.CHARIOW_ENABLED and chariow.is_configured() and settings.PAYMENT_SUCCESS_URL)


def _with_checkout_guards(user, client_reference, create):
    """Garde-fous communs : même clé anti-doublon → même transaction, un paiement à la fois, limites."""
    if client_reference:
        existing = Transaction.objects.filter(
            user=user, client_reference=client_reference, created_at__gte=timezone.now() - timedelta(minutes=30)
        ).exclude(status=Transaction.STATUS_FAILED).first()
        if existing:
            return existing
    lock_key = f"payments:checkout-lock:{user.pk}"
    if not cache.add(lock_key, 1, timeout=30):
        raise PaymentError("Un paiement est déjà en cours de création.", 429, "IN_PROGRESS")
    try:
        _guard_against_abuse(user)
        return create()
    finally:
        cache.delete(lock_key)


def partner_charge(plan):
    """(montant, devise) attendus pour l'offre dans la boutique Chariow : centimes de dollar, ou F CFA / FC."""
    currency = settings.CHARIOW_CURRENCY or "USD"
    if currency in CENT_CURRENCIES:
        return maishapay.cents(plan.price_usd), currency
    pricing = PricingSettings.load()
    if rate_for(currency, pricing) is None:
        raise PaymentError("Le paiement n'est pas encore disponible. Réessaie un peu plus tard.", 503, "NOT_CONFIGURED")
    return local_amount(plan.price_usd, pricing, currency), currency


def _split_name(user):
    parts = (user.full_name or "").split()
    first = parts[0] if parts else "Client"
    last = " ".join(parts[1:]) if len(parts) > 1 else "MelDrama"
    return first[:50], last[:50]


def partner_phone(user, raw_phone="", raw_country=""):
    """Téléphone pour Chariow : (numéro national, pays ISO). Celui saisi maintenant, sinon celui du profil.

    Renvoie (numéro, pays, numéro international à enregistrer dans le profil ou "")."""
    if raw_phone:
        country_code = (raw_country or "").upper()
        if len(country_code) != 2 or not country_code.isalpha():
            raise PaymentError("Choisis le pays de ton numéro.", 400, "BAD_PHONE")
        country = Country.objects.filter(code=country_code).first()
        if country is not None:
            national = normalize_phone(country, raw_phone)
            return national, country.code, f"{country.dial_code}{national}"
        digits = "".join(ch for ch in str(raw_phone) if ch.isdigit())
        if not 6 <= len(digits) <= 15:
            raise PaymentError("Numéro invalide.", 400, "BAD_PHONE")
        return digits, country_code, ""
    stored = "".join(ch for ch in str(user.phone or "") if ch.isdigit())
    if stored:
        # Indicatif le plus long qui correspond (ex. +242 avant +24).
        for country in sorted(Country.objects.all(), key=lambda c: -len(c.dial_code)):
            dial = country.dial_code.lstrip("+")
            if stored.startswith(dial) and len(stored) > len(dial) + 5:
                try:
                    return normalize_phone(country, stored), country.code, ""
                except PaymentError:
                    break
    raise PaymentError(
        "Indique ton numéro de téléphone : il sert au reçu et au paiement Mobile Money sur la page sécurisée.",
        400, "PHONE_REQUIRED",
    )


def _create_chariow_checkout(*, user, plan, series, client_reference, ip, user_agent, phone="", phone_country=""):
    if not partner_checkout_enabled():
        raise PaymentError("Le paiement n'est pas encore disponible. Réessaie un peu plus tard.", 503, "NOT_CONFIGURED")
    product_id = chariow.product_for(plan)
    if not product_id:
        raise PaymentError("Cette offre n'est pas encore disponible au paiement.", 503, "NOT_CONFIGURED")
    national, country_code, to_save = partner_phone(user, phone, phone_country)
    if to_save and not user.phone:
        type(user).objects.filter(pk=user.pk, phone="").update(phone=to_save[:20])
    amount, currency = partner_charge(plan)
    country = Country.objects.filter(code=country_code).first()
    tx = Transaction.objects.create(
        user=user, plan=plan, series=series, method=Transaction.METHOD_PARTNER, country=country,
        country_code=country_code, gateway=chariow.PROVIDER, amount=amount, currency=currency,
        amount_usd=plan.price_usd, client_reference=client_reference[:64], ip_address=ip,
        user_agent=(user_agent or "")[:255],
    )
    log_event(tx, TransactionEvent.CREATED, f"{plan.name} · {plan.price_usd} $ · page Chariow", product=product_id)
    first, last = _split_name(user)
    separator = "&" if "?" in settings.PAYMENT_SUCCESS_URL else "?"
    redirect = f"{settings.PAYMENT_SUCCESS_URL}{separator}tx={tx.public_id}&mode=partner"
    metadata = {"transaction_id": str(tx.public_id), "user_id": str(user.pk), "plan": plan.code}
    if series is not None:
        metadata["series"] = series.slug
    try:
        data = chariow.init_checkout(
            product_id=product_id, email=user.email, first_name=first, last_name=last,
            phone_number=national, phone_country=country_code, redirect_url=redirect, metadata=metadata,
            customer_ip=ip, transaction=tx,
        )
    except chariow.ChariowError as exc:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = str(exc)[:255]
        tx.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(tx, TransactionEvent.PROVIDER_ERROR, str(exc), http_status=exc.status)
        if exc.status in (400, 422) and "phone" in str(exc).lower():
            raise PaymentError("Numéro de téléphone refusé par notre partenaire : vérifie-le.", 400, "BAD_PHONE") from exc
        raise PaymentError("Le paiement n'a pas pu être lancé. Réessaie dans un instant.", 503) from exc

    step = str(data.get("step") or "")
    purchase = data.get("purchase") if isinstance(data.get("purchase"), dict) else {}
    payment = data.get("payment") if isinstance(data.get("payment"), dict) else {}
    tx.reference = str(purchase.get("id") or "")[:64]
    tx.checkout_url = _safe_url(payment.get("checkout_url"))
    tx.provider_status = str(purchase.get("status") or step)[:30]
    tx.provider_gateway = f"{chariow.PROVIDER}:{str(payment.get('gateway') or '')[:20]}".rstrip(":")
    tx.environment = chariow.key_mode()
    tx.save()
    if step == "payment" and tx.reference and tx.checkout_url:
        log_event(tx, TransactionEvent.SENT, tx.reference, mode=tx.environment)
        return tx
    if step == "completed" and tx.reference:
        # Total nul (remise de 100 %) : on vérifie tout de même la vente avant d'ouvrir l'accès.
        log_event(tx, TransactionEvent.SENT, tx.reference, mode=tx.environment, step=step)
        return confirm_chariow(tx, source="checkout")
    tx.status = Transaction.STATUS_FAILED
    tx.failure_reason = (str(data.get("message") or "") or f"Réponse Chariow inattendue ({step or 'vide'})")[:255]
    tx.save(update_fields=["status", "failure_reason", "updated_at"])
    log_event(tx, TransactionEvent.PROVIDER_ERROR, tx.failure_reason)
    raise PaymentError("Le paiement n'a pas pu être lancé. Réessaie dans un instant.", 503)


CHARIOW_STATUS = {
    chariow.STATUS_INITIATED: Transaction.STATUS_PENDING,
    chariow.STATUS_AWAITING: Transaction.STATUS_PENDING,
    chariow.STATUS_COMPLETED: Transaction.STATUS_COMPLETED,
    chariow.STATUS_SETTLED: Transaction.STATUS_COMPLETED,
    chariow.STATUS_FAILED: Transaction.STATUS_FAILED,
    chariow.STATUS_ABANDONED: Transaction.STATUS_EXPIRED,
}


def _minor(value, currency):
    """Montant Chariow (Decimal) → unités enregistrées (centimes pour le dollar)."""
    if value is None:
        return None
    return int((value * 100).to_integral_value()) if currency in CENT_CURRENCIES else int(value.to_integral_value())


def _chariow_problem(tx, sale):
    """Contrôles avant d'ouvrir l'accès : identifiant, produit de l'offre, accès non révoqué, devise, montant."""
    if str(sale.get("id") or "") != tx.reference:
        return f"Vente Chariow {sale.get('id')} différente de {tx.reference}"
    product = sale.get("product") if isinstance(sale.get("product"), dict) else {}
    expected_product = chariow.product_for(tx.plan)
    if not expected_product or str(product.get("id") or "") != expected_product:
        return f"Produit {product.get('id') or '?'} différent de celui de l'offre {tx.plan.code}"
    if sale.get("is_access_revoked") is True:
        return "Accès révoqué chez Chariow (remboursement ?)"
    money = sale.get("amount")
    currency = chariow.amount_currency(money) or tx.currency
    expected = _chariow_expected(tx, currency)
    if expected is None:
        return f"Devise reçue {currency} non prise en charge (prix attendu en {tx.currency})"
    received = _minor(chariow.amount_value(money), currency)
    # Petite marge : taux de change et arrondis de la boutique Chariow peuvent différer des nôtres.
    floor = expected * (100 - settings.CHARIOW_AMOUNT_TOLERANCE_PERCENT) / 100
    if received is None or received < floor:
        return f"Montant reçu {received} {currency} inférieur au prix {expected} {currency}"
    return ""


def _chariow_expected(tx, currency):
    """Prix de l'offre exprimé dans la devise de la vente Chariow (centimes pour le dollar), ou None."""
    if currency == tx.currency:
        return tx.amount
    usd = tx.amount_usd if tx.amount_usd is not None else tx.plan.price_usd
    if currency in CENT_CURRENCIES:
        return maishapay.cents(usd)
    if currency in ("CDF", "XAF", "XOF"):
        return local_amount(usd, PricingSettings.load(), currency)
    return None


@db_transaction.atomic
def apply_chariow_sale(tx_id, sale, source="api"):
    """Applique l'état confirmé par l'API Chariow. Idempotent : une transaction n'active qu'une période."""
    tx = Transaction.objects.select_for_update().select_related("plan", "user").get(pk=tx_id)
    now = timezone.now()
    provider_status = str(sale.get("status") or "").lower()[:30]
    new_status = CHARIOW_STATUS.get(provider_status)
    old_status = tx.status
    tx.last_checked_at = now
    tx.provider_status = provider_status or tx.provider_status
    payment = sale.get("payment") if isinstance(sale.get("payment"), dict) else {}
    if payment.get("gateway"):
        # Champ limité à 30 caractères (ex. « chariow:orqex »).
        tx.provider_gateway = f"{chariow.PROVIDER}:{str(payment['gateway'])}"[:30]
    # Payé après notre délai (client lent, page restée ouverte) : il a payé, il doit avoir son accès.
    late_success = old_status == Transaction.STATUS_EXPIRED and new_status == Transaction.STATUS_COMPLETED

    if tx.is_final and not late_success:
        if tx.status == Transaction.STATUS_COMPLETED and sale.get("is_access_revoked") is True:
            log_event(tx, TransactionEvent.VERIFICATION_FAILED, "Accès révoqué chez Chariow après coup", source=source)
            logger.error("Transaction %s : accès révoqué chez Chariow après paiement", tx.public_id)
    elif new_status == Transaction.STATUS_COMPLETED:
        if late_success:
            log_event(tx, TransactionEvent.STATUS_CHANGED, "Paiement confirmé par Chariow après expiration", source=source)
        problem = _chariow_problem(tx, sale)
        sale_currency = chariow.amount_currency(sale.get("amount"))
        if not problem and sale_currency and sale_currency != tx.currency:
            # Vente réglée dans la devise de la boutique Chariow : on enregistre le prix dans cette devise.
            log_event(tx, TransactionEvent.STATUS_CHANGED, f"Devise de la vente : {tx.currency} → {sale_currency}", source=source)
            tx.amount = _chariow_expected(tx, sale_currency)
            tx.currency = sale_currency
        _apply_chariow_money(tx, sale)
        if problem:
            tx.status = Transaction.STATUS_FAILED
            tx.failure_reason = problem[:255]
            event = TransactionEvent.AMOUNT_MISMATCH if "Montant" in problem else TransactionEvent.VERIFICATION_FAILED
            log_event(tx, event, problem, source=source)
            logger.error("Transaction Chariow %s refusée : %s", tx.public_id, problem)
        else:
            if tx.amount_received is not None and tx.net_amount is None:
                tx.net_amount = max(0, tx.amount_received - (tx.fees or 0))
            tx.subscription = grant_subscription(tx.user, tx.plan, amount_paid=tx.amount)
            tx.status = Transaction.STATUS_COMPLETED
            tx.completed_at = now
            log_event(
                tx, TransactionEvent.SUBSCRIPTION_GRANTED,
                f"Accès jusqu'au {timezone.localtime(tx.subscription.end_at):%d/%m/%Y %H:%M}",
                subscription_id=tx.subscription.pk, provider_reference=tx.reference,
            )
    elif new_status == Transaction.STATUS_FAILED:
        tx.status = Transaction.STATUS_FAILED
        error = payment.get("failure_error") if isinstance(payment.get("failure_error"), dict) else {}
        reason = str(error.get("customer_message") or error.get("code") or "").strip()
        tx.failure_reason = (reason or "Paiement refusé sur la page Chariow")[:255]
    elif new_status == Transaction.STATUS_EXPIRED:
        tx.status = Transaction.STATUS_EXPIRED
        tx.failure_reason = "Paiement abandonné sur la page Chariow"
        log_event(tx, TransactionEvent.EXPIRED, "Vente abandonnée chez Chariow", source=source)
    elif tx.created_at < now - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES):
        tx.status = Transaction.STATUS_EXPIRED
        log_event(tx, TransactionEvent.EXPIRED, "Délai de paiement dépassé")

    tx.save()
    if tx.status != old_status:
        log_event(tx, TransactionEvent.STATUS_CHANGED, f"{old_status} → {tx.status}", source=source)
    return tx


def _apply_chariow_money(tx, sale):
    """Montants réels de la vente Chariow (dans la devise de la transaction) : payé par le client, frais
    (paiement + service Chariow) et net reversé à MelDrama (« settlement »)."""
    currency = tx.currency

    def value(money):
        if not isinstance(money, dict):
            return None
        if chariow.amount_currency(money) not in ("", currency):
            return None
        return _minor(chariow.amount_value(money), currency)

    payment = sale.get("payment") if isinstance(sale.get("payment"), dict) else {}
    settlement = sale.get("settlement") if isinstance(sale.get("settlement"), dict) else {}
    received = value(sale.get("amount"))
    net = value(settlement.get("amount"))
    if received is not None:
        tx.amount_received = received
    if received is not None and net is not None:
        tx.net_amount = max(0, net)
        tx.fees = max(0, received - net)
        return
    fees = [f for f in (value(payment.get("fee")), value(settlement.get("service_fee"))) if f is not None]
    if fees:
        tx.fees = sum(fees)
    if received is not None:
        tx.net_amount = max(0, received - (tx.fees or 0))


def sync_chariow_amounts(limit=500):
    """Recharge depuis l'API Chariow les montants (payé, frais, net) des ventes Chariow réussies."""
    updated = 0
    qs = Transaction.objects.filter(gateway=chariow.PROVIDER, status=Transaction.STATUS_COMPLETED).exclude(reference="")
    for tx in qs.order_by("-completed_at")[:limit]:
        try:
            sale = chariow.get_sale(tx.reference, transaction=tx)
        except chariow.ChariowError:
            continue
        _apply_chariow_money(tx, sale)
        tx.save(update_fields=["amount_received", "fees", "net_amount", "updated_at"])
        updated += 1
    return updated


def confirm_chariow(tx, source="api"):
    sale = chariow.get_sale(tx.reference, transaction=tx)
    return apply_chariow_sale(tx.pk, sale, source=source)


def chariow_find_transaction(payload):
    """Transaction liée à une Pulse : identifiant de la vente, ou notre identifiant dans custom_metadata."""
    sale = payload.get("sale") if isinstance(payload.get("sale"), dict) else {}
    sale_id = str(sale.get("id") or "")[:64]
    if sale_id:
        tx = Transaction.objects.filter(reference=sale_id, gateway=chariow.PROVIDER).first()
        if tx:
            return tx
    meta = sale.get("custom_metadata") if isinstance(sale.get("custom_metadata"), dict) else {}
    public_id = str(meta.get("transaction_id") or "")
    if public_id:
        try:
            tx = Transaction.objects.filter(public_id=public_id, gateway=chariow.PROVIDER).first()
        except Exception:  # valeur qui n'est pas un UUID
            return None
        # Rattachement par métadonnée seulement si la vente n'est pas déjà liée à une autre transaction.
        if tx and (not tx.reference or tx.reference == sale_id):
            if sale_id and not tx.reference:
                Transaction.objects.filter(pk=tx.pk, reference="").update(reference=sale_id)
                tx.reference = sale_id
            return tx
    return None


def process_chariow_webhook(webhook_id):
    """Pulse Chariow valide : on redemande toujours l'état réel de la vente à l'API Chariow."""
    webhook = WebhookEvent.objects.filter(pk=webhook_id).select_related("transaction").first()
    if webhook is None:
        return
    tx = webhook.transaction
    try:
        if tx is None or not tx.reference:
            webhook.status = WebhookEvent.STATUS_IGNORED
            webhook.error = "Transaction inconnue"
        else:
            log_event(tx, TransactionEvent.WEBHOOK, webhook.event_type, webhook_id=webhook.pk)
            confirm_chariow(tx, source="webhook")
            webhook.status = WebhookEvent.STATUS_PROCESSED
    except chariow.ChariowError as exc:
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    except Exception as exc:  # tracé, jamais silencieux
        logger.exception("Erreur de traitement de la Pulse Chariow %s", webhook_id)
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    webhook.processed_at = timezone.now()
    webhook.save(update_fields=["status", "error", "processed_at"])


# ------------------------------------------------------------------ Carte bancaire : prestataire


def card_provider_name():
    """Prestataire de la carte bancaire : MaishaPay (page CyberSource, montant en dollars)."""
    return maishapay.PROVIDER


def card_configured():
    return maishapay.is_configured()


def card_charge(plan, pricing=None):
    """(montant, devise) réellement débités par carte : dollars, enregistrés en centimes."""
    return maishapay.cents(plan.price_usd), maishapay.CURRENCY


# ------------------------------------------------------------------ Mobile Money (Reeserva)

# Statuts Reeserva -> statuts MelDrama
REESERVA_STATUS = {
    reeserva.STATUS_PENDING: Transaction.STATUS_PENDING,
    reeserva.STATUS_COMPLETED: Transaction.STATUS_COMPLETED,
    reeserva.STATUS_FAILED: Transaction.STATUS_FAILED,
    reeserva.STATUS_REVERSED: Transaction.STATUS_FAILED,
}
CFA = {"XAF", "XOF"}  # même valeur (parité fixe avec l'euro)


def normalize_phone(country, raw, operator=None):
    """Numéro saisi → numéro national (sans indicatif). Refuse un numéro manifestement faux."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    dial = country.dial_code.lstrip("+")
    expected = country.phone_digits
    if digits.startswith("00" + dial):
        digits = digits[2:]
    if digits.startswith(dial) and len(digits) == len(dial) + expected:
        digits = digits[len(dial):]
    if len(digits) == expected + 1 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != expected:
        raise PaymentError(f"Numéro invalide : saisis les {expected} chiffres de ton numéro {country.name}.", 400, "BAD_PHONE")
    if operator is not None and operator.prefix_list and not digits.startswith(tuple(operator.prefix_list)):
        raise PaymentError(f"Ce numéro ne semble pas être un numéro {operator.name}. Vérifie l'opérateur choisi.",
                           400, "BAD_PHONE")
    return digits


PUSH_GRACE_SECONDS = 5


def expire_unvalidated_push(tx, *, reason="Demande non validée sur le téléphone dans le délai", cancelled=False):
    """Mobile Money : la demande n'a pas été validée à temps (ou le client a annulé) → marquée expirée.

    On garde le statut « expiré » (et non « annulé ») : si le client valide malgré tout sur son téléphone,
    la confirmation tardive de Reeserva ouvre quand même l'accès (aucun client débité sans Premium).
    """
    if tx.gateway != reeserva.PROVIDER or tx.status not in Transaction.OPEN_STATUSES:
        return tx
    if not cancelled:
        limit = tx.created_at + timedelta(seconds=settings.PAYMENT_PUSH_WAIT_SECONDS + PUSH_GRACE_SECONDS)
        if timezone.now() < limit:
            return tx
    with db_transaction.atomic():
        locked = Transaction.objects.select_for_update().get(pk=tx.pk)
        if locked.status not in Transaction.OPEN_STATUSES:
            return locked
        old = locked.status
        locked.status = Transaction.STATUS_EXPIRED
        locked.failure_reason = ("Annulée par le client" if cancelled else reason)[:255]
        locked.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(locked, TransactionEvent.EXPIRED, locked.failure_reason)
        log_event(locked, TransactionEvent.STATUS_CHANGED, f"{old} → {locked.status}", source="app")
    return locked


def retry_push(tx, *, ip=None, user_agent=""):
    """Renvoie une nouvelle demande Mobile Money avec les mêmes offre, pays, opérateur et numéro."""
    if tx.gateway != reeserva.PROVIDER or not tx.operator_id or not tx.phone:
        raise PaymentError("Ce paiement ne peut pas être relancé. Choisis à nouveau ton offre.", 400, "NO_RETRY")
    if tx.status == Transaction.STATUS_COMPLETED:
        raise PaymentError("Ce paiement a déjà réussi.", 409, "ALREADY_PAID")
    tx = expire_unvalidated_push(tx, cancelled=True) if tx.status in Transaction.OPEN_STATUSES else tx
    return create_checkout(
        user=tx.user, plan=tx.plan, country_code=tx.country_code, series=tx.series,
        operator=tx.operator.code, phone=tx.phone, ip=ip, user_agent=user_agent,
        client_reference=f"retry-{tx.public_id}-{timezone.now():%H%M%S}",
    )


# Les erreurs des prestataires (Reeserva, MaishaPay) sont renvoyées en 503 et jamais en 502/504 :
# Cloudflare remplace les réponses 502/504 du serveur par sa propre page d'erreur, et le client ne
# verrait alors plus le message clair prévu.
def _reeserva_user_message(exc):
    code = (exc.code or "").upper()
    if code == "PROVIDER_UNSUPPORTED":
        return "Cet opérateur n'est pas encore disponible pour ce pays. Choisis-en un autre ou paie par carte.", 400
    if code == "PROVIDER_REJECTED":
        # Refus de l'opérateur ou du compte marchand (ex. « Vous n'êtes pas autorisé à effectuer cette opération ») :
        # ce n'est pas une erreur de saisie du client.
        return ("Le paiement Mobile Money est momentanément indisponible pour cet opérateur. "
                "Réessaie plus tard ou paie par carte bancaire."), 503
    if code in ("VALIDATION_ERROR", "AMOUNT_OUT_OF_RANGE") or exc.status == 400:
        return "La demande de paiement a été refusée (numéro ou montant). Vérifie ton numéro et réessaie.", 400
    return "Le paiement n'a pas pu être lancé. Réessaie dans un instant.", 503


def _create_reeserva_checkout(*, user, plan, country_code, series, client_reference, ip, user_agent,
                              operator_code="", phone=""):
    country = payable_countries().prefetch_related("operators").filter(code=country_code).first() if country_code else None
    if country is None:
        raise PaymentError("Choisis ton pays : le paiement Mobile Money n'est pas encore ouvert pour ce pays.")
    operator = next((op for op in mobile_money_operators(country) if op.code == (operator_code or "").lower()), None)
    if operator is None:
        raise PaymentError("Choisis ton opérateur Mobile Money.", 400, "BAD_OPERATOR")
    national = normalize_phone(country, phone, operator)
    full_phone = country.dial_code.lstrip("+") + national

    # Anti-doublon : une seule demande de paiement à la fois sur un téléphone. Tant que la précédente
    # attend la validation (code secret), on ne renvoie pas une deuxième demande qui pourrait être payée aussi.
    window = timezone.now() - timedelta(seconds=settings.PAYMENT_PUSH_WAIT_SECONDS)
    waiting = (Transaction.objects.filter(gateway=reeserva.PROVIDER, status__in=Transaction.OPEN_STATUSES,
                                          created_at__gte=window)
               .filter(Q(user=user) | Q(phone=full_phone)).order_by("-created_at").first())
    if waiting is not None:
        if waiting.user_id == user.pk and waiting.plan_id == plan.pk and waiting.phone == full_phone:
            return waiting  # même demande (double appui, page rechargée) : on reprend celle en cours
        raise PaymentError(
            "Une demande de paiement attend déjà d'être validée sur ce téléphone. Valide-la avec ton code secret "
            "ou patiente une minute avant d'en relancer une.", 409, "PUSH_PENDING",
        )

    currency = country.currency
    pricing = PricingSettings.load()
    amount = local_amount(plan.price_usd, pricing, currency)
    if not reeserva.MIN_AMOUNT <= amount <= reeserva.MAX_AMOUNT:
        raise PaymentError("Ce montant ne peut pas être payé par Mobile Money. Paie par carte bancaire.", 400, "AMOUNT_RANGE")
    rate = rate_for(currency, pricing)
    tx = Transaction.objects.create(
        user=user, plan=plan, series=series, method=Transaction.METHOD_MOBILE_MONEY, country=country,
        country_code=country.code, operator=operator, phone=full_phone, gateway=reeserva.PROVIDER,
        amount=amount, currency=currency, amount_usd=plan.price_usd, usd_rate=rate,
        environment=reeserva.key_mode(),
        client_reference=client_reference[:64], ip_address=ip, user_agent=(user_agent or "")[:255],
    )
    log_event(
        tx, TransactionEvent.CREATED,
        f"{plan.name} · {plan.price_usd} $ → {amount} {currency} · {operator.name} {country.name}",
        country=country.code, operator=operator.code, series=series.slug if series else "",
        usd=str(plan.price_usd), rate=str(rate),
    )
    try:
        data = reeserva.collect(
            amount=amount, currency=currency, country=country.code, operator=reeserva.operator_code(operator),
            phone=full_phone, description=f"MelDrama Premium {plan.name}", transaction=tx,
            idempotency_key=str(tx.public_id),
        )
    except reeserva.ReeservaError as exc:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = (f"{exc.code}: {exc}" if exc.code else str(exc))[:255]
        tx.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(tx, TransactionEvent.PROVIDER_ERROR, str(exc), http_status=exc.status, code=exc.code)
        message, status = _reeserva_user_message(exc)
        raise PaymentError(message, status) from exc

    tx.reference = str(data.get("id") or data.get("transactionId") or "")[:64]
    tx.provider_status = str(data.get("status") or "").upper()[:30]
    tx.provider_gateway = f"{reeserva.PROVIDER}:{reeserva.operator_code(operator)}"
    if not tx.reference:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = "Réponse Reeserva sans identifiant de paiement"
        tx.save()
        log_event(tx, TransactionEvent.PROVIDER_ERROR, tx.failure_reason)
        raise PaymentError("Le paiement n'a pas pu être lancé. Réessaie dans un instant.", 503)
    tx.save()
    log_event(tx, TransactionEvent.SENT, tx.reference, mode=tx.environment, operator=operator.code)

    # Réponse directe de l'API (serveur à serveur) déjà finale : on l'applique avec les mêmes contrôles.
    if tx.provider_status in (reeserva.STATUS_COMPLETED, reeserva.STATUS_FAILED, reeserva.STATUS_REVERSED):
        tx = apply_reeserva_data(tx.pk, data, source="collect")
    _link_early_webhooks(tx)
    if tx.status == Transaction.STATUS_FAILED:
        raise PaymentError(
            "L'opérateur a refusé la demande de paiement. Vérifie ton numéro et ton solde, puis réessaie.",
            402, "PAYMENT_DECLINED",
        )
    return tx


def _link_early_webhooks(tx):
    """Webhook arrivé avant l'enregistrement de l'identifiant Reeserva : on le rattache et on le traite."""
    early = list(WebhookEvent.objects.filter(
        reference=tx.reference, transaction__isnull=True, signature_valid=True,
        received_at__gte=timezone.now() - timedelta(hours=1),
    ).exclude(status=WebhookEvent.STATUS_PROCESSED).values_list("pk", flat=True))
    if not early:
        return
    WebhookEvent.objects.filter(pk__in=early).update(transaction=tx, status=WebhookEvent.STATUS_RECEIVED, error="")
    if not tx.is_final:
        run_in_background(process_reeserva_webhook, early[-1])


def _reeserva_problem(tx, data):
    """Contrôles avant d'ouvrir l'accès : identifiant, type, clé anti-doublon, pays, devise, montant."""
    if str(data.get("id") or "") != tx.reference:
        return f"Paiement Reeserva {data.get('id')} différent de {tx.reference}"
    kind = str(data.get("type") or "").upper()
    if kind and kind != "COLLECTION":
        return f"Type {kind} au lieu de COLLECTION"
    key = str(data.get("idempotencyKey") or "")
    if key and key != str(tx.public_id):
        return "Clé anti-doublon différente de la transaction"
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    country = str(metadata.get("country") or "").upper()
    if country and country != tx.country_code:
        return f"Pays {country} au lieu de {tx.country_code}"
    currency = str(data.get("currency") or "").upper()
    same_value = currency == tx.currency or {currency, tx.currency} <= CFA
    if currency and not same_value:
        # Montant converti dans la devise du portefeuille Reeserva : il n'est comparable que si la
        # clé anti-doublon prouve qu'il s'agit bien de notre demande (montant fixé par nous).
        return "" if key == str(tx.public_id) else f"Devise reçue {currency} au lieu de {tx.currency}"
    received, fee = _int_or_none(data.get("amount")), _int_or_none(data.get("fee")) or 0
    if received is None or (received < tx.amount and received + fee < tx.amount):
        return f"Montant reçu {received} inférieur au prix {tx.amount}"
    return ""


@db_transaction.atomic
def apply_reeserva_data(tx_id, data, source="api"):
    """Applique l'état confirmé par l'API Reeserva. Idempotent : une transaction n'active qu'une période."""
    tx = Transaction.objects.select_for_update().select_related("plan", "user").get(pk=tx_id)
    now = timezone.now()
    provider_status = str(data.get("status") or "").upper()[:30]
    new_status = REESERVA_STATUS.get(provider_status)
    old_status = tx.status
    previous_provider_status = tx.provider_status
    tx.last_checked_at = now
    tx.provider_status = provider_status or tx.provider_status
    fee = _int_or_none(data.get("fee"))
    if fee is not None and fee >= 0:
        tx.fees = fee
    # Validé sur le téléphone après notre expiration : le client a payé, il doit avoir son accès.
    late_success = old_status == Transaction.STATUS_EXPIRED and new_status == Transaction.STATUS_COMPLETED

    if tx.is_final and not late_success:
        if provider_status == reeserva.STATUS_REVERSED and previous_provider_status != reeserva.STATUS_REVERSED:
            log_event(tx, TransactionEvent.VERIFICATION_FAILED, "Paiement annulé (REVERSED) chez Reeserva", source=source)
            logger.error("Transaction %s annulée (REVERSED) chez Reeserva après coup", tx.public_id)
    elif new_status == Transaction.STATUS_COMPLETED:
        if late_success:
            log_event(tx, TransactionEvent.STATUS_CHANGED, "Paiement confirmé par Reeserva après expiration", source=source)
        problem = _reeserva_problem(tx, data)
        tx.amount_received = _int_or_none(data.get("amount"))
        if problem:
            tx.status = Transaction.STATUS_FAILED
            tx.failure_reason = problem[:255]
            event = TransactionEvent.AMOUNT_MISMATCH if "Montant" in problem else TransactionEvent.VERIFICATION_FAILED
            log_event(tx, event, problem, source=source)
            logger.error("Transaction %s refusée : %s", tx.public_id, problem)
        else:
            if tx.amount_received is not None:
                tx.net_amount = max(0, tx.amount_received - (tx.fees or 0))
            tx.subscription = grant_subscription(tx.user, tx.plan, amount_paid=tx.amount)
            tx.status = Transaction.STATUS_COMPLETED
            tx.completed_at = now
            log_event(
                tx, TransactionEvent.SUBSCRIPTION_GRANTED,
                f"Accès jusqu'au {timezone.localtime(tx.subscription.end_at):%d/%m/%Y %H:%M}",
                subscription_id=tx.subscription.pk, provider_reference=tx.reference,
                provider_tx=str(data.get("providerTxId") or ""),
            )
    elif new_status == Transaction.STATUS_FAILED:
        tx.status = Transaction.STATUS_FAILED
        reason = str(data.get("failureReason") or data.get("reason") or "").strip()
        if provider_status == reeserva.STATUS_REVERSED:
            reason = reason or "Paiement annulé par l'opérateur"
        tx.failure_reason = (reason or "Paiement refusé ou non validé sur le téléphone")[:255]
    elif tx.created_at < now - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES):
        tx.status = Transaction.STATUS_EXPIRED
        log_event(tx, TransactionEvent.EXPIRED, "Délai de paiement dépassé")

    tx.save()
    if tx.status != old_status:
        log_event(tx, TransactionEvent.STATUS_CHANGED, f"{old_status} → {tx.status}", source=source)
    return tx


def confirm_reeserva(tx, source="api"):
    data = reeserva.get_payment(tx.reference, transaction=tx)
    return apply_reeserva_data(tx.pk, data, source=source)


def reeserva_find_transaction(data):
    """Transaction liée à un événement Reeserva (identifiant du paiement renvoyé par /payments/collect)."""
    payment_id = str(data.get("transactionId") or data.get("id") or "")[:64]
    if not payment_id:
        return None
    return Transaction.objects.filter(reference=payment_id, gateway=reeserva.PROVIDER).first()


def process_reeserva_webhook(webhook_id):
    """Notification Reeserva valide : on redemande toujours l'état réel à l'API Reeserva."""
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
            confirm_reeserva(tx, source="webhook")
            webhook.status = WebhookEvent.STATUS_PROCESSED
    except reeserva.ReeservaError as exc:
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    except Exception as exc:  # tracé, jamais silencieux
        logger.exception("Erreur de traitement du webhook Reeserva %s", webhook_id)
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    webhook.processed_at = timezone.now()
    webhook.save(update_fields=["status", "error", "processed_at"])


# ------------------------------------------------------------------ Carte bancaire (MaishaPay)


def _customer(user, country_code, card_holder=("", "")):
    """Identité du payeur demandée par MaishaPay : nom du titulaire tel qu'écrit sur la carte."""
    from apps.backoffice.models import Visit

    first, last = (" ".join(str(v or "").split()) for v in card_holder)
    if not first or not last:  # anciennes versions de l'app : nom du compte
        parts = (user.full_name or "").split()
        first = first or (parts[0] if parts else (user.email.split("@")[0] or "Client"))
        last = last or (" ".join(parts[1:]) if len(parts) > 1 else first)
    visit = Visit.objects.filter(user=user).exclude(city="").order_by("-last_seen").values("city", "country_code").first()
    country = Country.objects.filter(code=country_code).first() if country_code else None
    city = (visit or {}).get("city") or (country.name if country else "") or "Non précisée"
    return {
        "first_name": first[:60], "last_name": last[:60], "email": user.email,
        "phone": str(getattr(user, "phone", "") or "")[:20], "city": city[:60], "address": city[:120],
    }


def card_reference(tx) -> str:
    """Référence marchand envoyée à MaishaPay : identifiant public de la transaction, sans tirets."""
    return tx.public_id.hex


def _create_card_checkout(*, user, plan, country_code, series, client_reference, ip, user_agent, card_provider,
                          card_holder=("", "")):
    provider = (card_provider or "").upper()
    if provider not in maishapay.CARD_PROVIDERS:
        raise PaymentError("Choisis le type de ta carte : Visa, Mastercard ou American Express.")
    amount = maishapay.cents(plan.price_usd)
    if not amount or amount < 1:
        raise PaymentError("Cette offre n'a pas de prix en dollars.", 400, "NO_PRICE")
    country = Country.objects.filter(code=country_code).first() if country_code else None

    tx = Transaction.objects.create(
        user=user, plan=plan, series=series, method=Transaction.METHOD_CARD, country=country,
        country_code=country_code, gateway=maishapay.PROVIDER, amount=amount, currency=maishapay.CURRENCY,
        amount_usd=plan.price_usd, usd_rate=1,
        client_reference=client_reference[:64], ip_address=ip, user_agent=(user_agent or "")[:255],
    )
    log_event(
        tx, TransactionEvent.CREATED, f"{plan.name} · {plan.price_usd} $ · carte {maishapay.CARD_PROVIDERS[provider]}",
        series=series.slug if series else "", usd=str(plan.price_usd), card=provider, country=country_code,
    )
    callback = f"{settings.MAISHAPAY_CALLBACK_URL.rstrip('/')}/{card_reference(tx)}/"
    try:
        data = maishapay.init_card_payment(
            reference=card_reference(tx), amount_cents=amount, customer=_customer(user, country_code, card_holder),
            provider=provider, callback_url=callback, transaction=tx,
        )
    except maishapay.MaishaPayError as exc:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = str(exc)[:255]
        tx.save(update_fields=["status", "failure_reason", "updated_at"])
        log_event(tx, TransactionEvent.PROVIDER_ERROR, str(exc), http_status=exc.status)
        raise PaymentError("Le paiement par carte n'a pas pu être lancé. Réessaie dans un instant.", 503) from exc

    tx.reference = str(data.get("transactionId") or "")[:64]
    tx.checkout_url = _safe_url(data.get("paymentPage"))
    tx.provider_status = str(data.get("transactionStatus") or "")[:30]
    tx.provider_gateway = f"{maishapay.PROVIDER}:{provider.lower()}"
    tx.environment = maishapay.key_mode()
    if str(data.get("transactionStatus") or "").upper() == "FAILED" or not tx.checkout_url:
        tx.status = Transaction.STATUS_FAILED
        tx.failure_reason = (str(data.get("transactionDescription") or "")
                             or "Réponse MaishaPay sans page de paiement")[:255]
        tx.save()
        log_event(tx, TransactionEvent.PROVIDER_ERROR, tx.failure_reason)
        raise PaymentError("Le paiement par carte n'a pas pu être lancé. Réessaie dans un instant.", 503)
    tx.save()
    log_event(tx, TransactionEvent.SENT, tx.reference or card_reference(tx), mode=tx.environment, card=provider)
    return tx


def _card_problem(tx, data):
    """Contrôles avant d'ouvrir l'accès après un paiement par carte. Renvoie le motif de refus, ou ""."""
    if str(data.get("originatingTransactionId") or "") != card_reference(tx):
        return "Référence MaishaPay différente de la transaction"
    if tx.reference and str(data.get("transactionId") or "") not in ("", tx.reference):
        return f"Identifiant MaishaPay {data.get('transactionId')} différent de {tx.reference}"
    channel = data.get("paymentChannel") if isinstance(data.get("paymentChannel"), dict) else {}
    if channel and str(channel.get("channel") or "").upper() not in ("", "CARD"):
        return f"Canal {channel.get('channel')} au lieu de CARD"
    order = data.get("order") if isinstance(data.get("order"), dict) else {}
    cost = order.get("cost") if isinstance(order.get("cost"), dict) else {}
    currency = str(cost.get("currency") or "").upper()
    if currency != maishapay.CURRENCY:
        return f"Devise reçue {currency or '?'} au lieu de USD"
    paid = maishapay.cents(cost.get("amount"))
    if paid is None or paid < tx.amount:
        return f"Montant reçu {cost.get('amount')} $ inférieur au prix {maishapay.dollars(tx.amount)} $"
    return ""


@db_transaction.atomic
def apply_card_status(tx_id, data, source="api"):
    """Applique l'état confirmé par l'API MaishaPay. Idempotent : une transaction n'active qu'une période."""
    tx = Transaction.objects.select_for_update().select_related("plan", "user").get(pk=tx_id)
    now = timezone.now()
    old_status = tx.status
    provider_status = str(data.get("transactionStatus") or "").upper()[:30]
    tx.last_checked_at = now
    tx.provider_status = provider_status or tx.provider_status
    if not tx.reference and data.get("transactionId"):
        tx.reference = str(data["transactionId"])[:64]

    # Un paiement carte « expiré » chez nous peut encore être confirmé par MaishaPay plus tard
    # (retour du client perdu, panne de leur callback…) : le client a été débité, il doit avoir son accès.
    late_success = tx.status == Transaction.STATUS_EXPIRED and provider_status == "SUCCESS"
    if tx.is_final and not late_success:
        pass
    elif provider_status == "SUCCESS":
        if late_success:
            log_event(tx, TransactionEvent.STATUS_CHANGED, "Paiement confirmé par MaishaPay après expiration", source=source)
        problem = _card_problem(tx, data)
        cost = (data.get("order") or {}).get("cost") or {}
        tx.amount_received = maishapay.cents(cost.get("amount"))
        fee = maishapay.cents(cost.get("frais"))
        if fee is not None and fee >= 0:
            tx.fees = fee
        if problem:
            tx.status = Transaction.STATUS_FAILED
            tx.failure_reason = problem[:255]
            event = TransactionEvent.AMOUNT_MISMATCH if "Montant" in problem else TransactionEvent.VERIFICATION_FAILED
            log_event(tx, event, problem, source=source)
            logger.error("Transaction carte %s refusée : %s", tx.public_id, problem)
        else:
            # Les frais MaishaPay s'ajoutent au prix (payés par le client) : le net est le prix de l'offre.
            tx.net_amount = tx.amount_received
            tx.subscription = grant_subscription(tx.user, tx.plan, amount_paid=tx.amount)
            tx.status = Transaction.STATUS_COMPLETED
            tx.completed_at = now
            log_event(
                tx, TransactionEvent.SUBSCRIPTION_GRANTED,
                f"Accès jusqu'au {timezone.localtime(tx.subscription.end_at):%d/%m/%Y %H:%M}",
                subscription_id=tx.subscription.pk, provider_reference=tx.reference,
            )
    elif provider_status == "FAILED":
        tx.status = Transaction.STATUS_FAILED
        # Motif précis de MaishaPay / CyberSource, visible dans le tableau de bord (jamais montré au client).
        reason = str(data.get("message") or data.get("transactionDescription") or "").strip()
        tx.failure_reason = (reason or "Paiement par carte refusé")[:255]
    elif tx.created_at < now - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES):
        tx.status = Transaction.STATUS_EXPIRED
        log_event(tx, TransactionEvent.EXPIRED, "Délai de paiement dépassé")

    tx.save()
    if tx.status != old_status:
        log_event(tx, TransactionEvent.STATUS_CHANGED, f"{old_status} → {tx.status}", source=source)
    return tx


def confirm_card_with_provider(tx, source="api"):
    data = maishapay.check_transaction(card_reference(tx), transaction=tx)
    return apply_card_status(tx.pk, data, source=source)


def _safe_url(value):
    value = str(value or "")
    return value[:500] if value.startswith("https://") else ""


def _int_or_none(value):
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ Mise à jour depuis Monerails


def _verification_problem(tx, session, payment, collection):
    """Contrôles avant d'ouvrir l'accès. Renvoie le motif de refus, ou "".

    - la session doit être CELLE de ce paiement (identifiant et référence client) ;
    - devise identique à celle demandée (un montant dans une autre devise vaudrait autre chose) ;
    - montant payé au moins égal au prix ;
    - mode : avec une clé live, un paiement de test n'ouvre jamais l'accès ;
    - l'encaissement lié (collection) doit être « succeeded », dans la même devise et du même montant.
    """
    if str(session.get("id") or "") != tx.reference:
        return f"Session {session.get('id')} différente de {tx.reference}"
    reference = str(session.get("client_reference") or "")
    if reference and reference != str(tx.public_id):
        return "Référence client différente de la transaction"
    currency = str(session.get("currency") or "").upper()
    if currency != tx.currency:
        return f"Devise reçue {currency or '?'} au lieu de {tx.currency}"
    if monerails.key_mode() == "live" and session.get("livemode") is not True:
        return "Paiement de test refusé en production"
    paid = monerails.from_minor(payment.get("amount"), tx.currency)
    if paid is None or paid < tx.amount:
        return f"Montant reçu {paid} inférieur au prix {tx.amount}"
    if collection is not None:
        if str(collection.get("status") or "") != "succeeded":
            return f"Encaissement {collection.get('status') or 'inconnu'} au lieu de succeeded"
        if str(collection.get("currency") or "").upper() != tx.currency:
            return "Devise de l'encaissement différente"
        collected = monerails.from_minor(collection.get("amount"), tx.currency)
        if collected is None or collected < tx.amount:
            return f"Montant encaissé {collected} inférieur au prix {tx.amount}"
    return ""


@db_transaction.atomic
def apply_session(tx_id, session, collection=None, source="api"):
    """Applique l'état confirmé par Monerails. Idempotent : une transaction n'active qu'une période."""
    tx = Transaction.objects.select_for_update().select_related("plan", "user").get(pk=tx_id)
    now = timezone.now()
    provider_status = str(session.get("status") or "").lower()[:30]
    new_status = SESSION_STATUS.get(provider_status)
    old_status = tx.status
    payment = session.get("payment") if isinstance(session.get("payment"), dict) else {}

    tx.last_checked_at = now
    tx.provider_status = provider_status or tx.provider_status
    fee = monerails.from_minor(payment.get("fee"), tx.currency)
    if fee is not None and fee >= 0:
        tx.fees = fee

    if tx.is_final:
        pass  # déjà réglée : rien ne change
    elif new_status == Transaction.STATUS_COMPLETED:
        problem = _verification_problem(tx, session, payment, collection)
        tx.amount_received = monerails.from_minor(payment.get("amount"), tx.currency)
        if problem:
            tx.status = Transaction.STATUS_FAILED
            tx.failure_reason = problem[:255]
            event = TransactionEvent.AMOUNT_MISMATCH if "Montant" in problem else TransactionEvent.VERIFICATION_FAILED
            log_event(tx, event, problem, source=source)
            logger.error("Transaction %s refusée : %s", tx.public_id, problem)
        else:
            if tx.fees is not None and tx.amount_received is not None:
                tx.net_amount = max(0, tx.amount_received - tx.fees)
            tx.subscription = grant_subscription(tx.user, tx.plan, amount_paid=tx.amount)
            tx.status = Transaction.STATUS_COMPLETED
            tx.completed_at = now
            log_event(
                tx, TransactionEvent.SUBSCRIPTION_GRANTED,
                f"Accès jusqu'au {timezone.localtime(tx.subscription.end_at):%d/%m/%Y %H:%M}",
                subscription_id=tx.subscription.pk, collection=str(payment.get("collection") or ""),
                provider_reference=str(payment.get("reference") or ""),
            )
    elif new_status in (Transaction.STATUS_EXPIRED, Transaction.STATUS_CANCELLED):
        tx.status = new_status
        tx.failure_reason = "Page de paiement expirée" if new_status == Transaction.STATUS_EXPIRED else "Paiement annulé"
    elif tx.created_at < now - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES):
        tx.status = Transaction.STATUS_EXPIRED
        log_event(tx, TransactionEvent.EXPIRED, "Délai de paiement dépassé")

    tx.save()
    if tx.status != old_status:
        log_event(tx, TransactionEvent.STATUS_CHANGED, f"{old_status} → {tx.status}", source=source)
    return tx


def confirm_with_provider(tx, source="api"):
    """Demande l'état réel à Monerails (session, puis encaissement lié si payé) et l'applique."""
    session = monerails.get_checkout_session(tx.reference, transaction=tx)
    collection = None
    payment = session.get("payment") if isinstance(session.get("payment"), dict) else {}
    if str(session.get("status") or "") == "complete" and payment.get("collection"):
        collection = monerails.get_collection(payment["collection"], transaction=tx)
    return apply_session(tx.pk, session, collection, source=source)


def refresh_from_provider(tx, min_interval_seconds=4, source="app"):
    """Revérifie une transaction ouverte auprès du prestataire (au plus toutes les quelques secondes)."""
    if tx.gateway not in (PROVIDER, maishapay.PROVIDER, reeserva.PROVIDER, chariow.PROVIDER):
        return tx
    if tx.is_final and not _late_candidate(tx):
        return tx
    if tx.gateway in (PROVIDER, reeserva.PROVIDER, chariow.PROVIDER) and not tx.reference:
        return tx
    if tx.last_checked_at and tx.last_checked_at > timezone.now() - timedelta(seconds=min_interval_seconds):
        return tx
    try:
        if tx.gateway == maishapay.PROVIDER:
            return confirm_card_with_provider(tx, source=source)
        if tx.gateway == reeserva.PROVIDER:
            return confirm_reeserva(tx, source=source)
        if tx.gateway == chariow.PROVIDER:
            return confirm_chariow(tx, source=source)
        return confirm_with_provider(tx, source=source)
    except (monerails.MonerailsError, maishapay.MaishaPayError, reeserva.ReeservaError, chariow.ChariowError):
        Transaction.objects.filter(pk=tx.pk).update(last_checked_at=timezone.now())
        tx.refresh_from_db()
        return tx


LATE_CARD_DAYS = 3
LATE_GATEWAYS = (maishapay.PROVIDER, reeserva.PROVIDER, chariow.PROVIDER)
# Statuts encore ouverts chez le prestataire (une vente Chariow « abandonnée » peut encore être payée).
LATE_OPEN_STATUSES = ["", "PENDING", chariow.STATUS_INITIATED, chariow.STATUS_AWAITING, chariow.STATUS_ABANDONED]


def _late_candidate(tx):
    """Paiement expiré chez nous alors que le prestataire n'avait pas encore de statut final."""
    return (
        tx.gateway in LATE_GATEWAYS and tx.status == Transaction.STATUS_EXPIRED
        and tx.provider_status in LATE_OPEN_STATUSES and bool(tx.reference or tx.gateway == maishapay.PROVIDER)
        and tx.created_at >= timezone.now() - timedelta(days=LATE_CARD_DAYS)
    )


def recheck_late_card_payments(limit=100):
    """Revérifie les paiements (carte et Mobile Money) expirés des 3 derniers jours encore « en attente »."""
    since = timezone.now() - timedelta(days=LATE_CARD_DAYS)
    candidates = Transaction.objects.filter(
        gateway__in=LATE_GATEWAYS, status=Transaction.STATUS_EXPIRED,
        provider_status__in=LATE_OPEN_STATUSES, created_at__gte=since,
    ).order_by("created_at")[:limit]
    recovered = 0
    for tx in candidates:
        tx = refresh_from_provider(tx, min_interval_seconds=240, source="sync")
        recovered += tx.status == Transaction.STATUS_COMPLETED
    return recovered


def expire_stale():
    """Clôt les transactions restées ouvertes au-delà du délai de la page de paiement."""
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


def find_transaction(obj):
    """Transaction liée à l'objet d'un événement (session de paiement ou encaissement)."""
    if not isinstance(obj, dict):
        return None
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    for value in (obj.get("client_reference"), metadata.get("transaction_id")):
        if value:
            try:
                tx = Transaction.objects.filter(public_id=str(value)).first()
            except Exception:  # valeur qui n'est pas un UUID
                tx = None
            if tx:
                return tx
    if obj.get("object") == "checkout.session" and obj.get("id"):
        return Transaction.objects.filter(reference=str(obj["id"])[:64], gateway=PROVIDER).first()
    return None


def process_webhook(webhook_id):
    """Traitement d'une notification valide : on redemande toujours l'état réel à Monerails."""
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
            confirm_with_provider(tx, source="webhook")
            webhook.status = WebhookEvent.STATUS_PROCESSED
    except monerails.MonerailsError as exc:
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    except Exception as exc:  # tracé, jamais silencieux
        logger.exception("Erreur de traitement du webhook %s", webhook_id)
        webhook.status = WebhookEvent.STATUS_ERROR
        webhook.error = str(exc)[:255]
    webhook.processed_at = timezone.now()
    webhook.save(update_fields=["status", "error", "processed_at"])


def run_in_background(func, *args):
    """Réponse immédiate au prestataire (quelques secondes exigées), traitement juste après dans un fil séparé."""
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
