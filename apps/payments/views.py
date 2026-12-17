import json
import logging

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction as db_transaction
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.subscriptions.services import subscription_status

from . import geniuspay, maishapay, monerails
from .models import Transaction, TransactionEvent, WebhookEvent
from .security import (
    CheckoutBurstThrottle,
    CheckoutHourlyThrottle,
    CheckoutIPThrottle,
    CountriesThrottle,
    PaymentStatusThrottle,
    WebhookThrottle,
    client_ip,
)
from .serializers import CheckoutSerializer, CountrySerializer, transaction_payload
from .services import (
    PaymentError,
    confirm_card_with_provider,
    create_checkout,
    card_charge,
    card_configured,
    card_provider_name,
    geniuspay_find_transaction,
    log_event,
    mobile_money_provider_name,
    process_geniuspay_webhook,
    find_transaction,
    payable_countries,
    process_webhook,
    refresh_from_provider,
    run_in_background,
)

logger = logging.getLogger("apps.payments")
COUNTRIES_CACHE_KEY = "payments:countries:v5"


def _payload(tx, user):
    sub = subscription_status(user) if tx.status == Transaction.STATUS_COMPLETED else None
    return transaction_payload(tx, sub)


def _card_options():
    """Ce que l'app doit savoir de la carte bancaire. Avec GeniusPay, tout se saisit sur sa page sécurisée
    (type de carte et titulaire compris) ; avec MaishaPay, l'app demande le type de carte et le titulaire."""
    provider = card_provider_name()
    maisha = provider == maishapay.PROVIDER
    return {
        "card": card_configured(),
        "card_provider": provider,
        "card_currency": maishapay.CURRENCY if maisha else settings.GENIUSPAY_CARD_CURRENCY.upper(),
        "card_providers": [{"code": k, "name": v} for k, v in maishapay.CARD_PROVIDERS.items()] if maisha else [],
        "card_details_required": maisha,
    }


class CountriesView(APIView):
    """Pays et opérateurs proposés au paiement (mis en cache, public)."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [CountriesThrottle]

    def get(self, request):
        data = cache.get(COUNTRIES_CACHE_KEY)
        if data is None:
            # Pays où le Mobile Money est ouvert chez le prestataire choisi (GeniusPay ou Monerails).
            countries = payable_countries().prefetch_related("operators")
            provider = mobile_money_provider_name()
            data = {
                "countries": CountrySerializer(countries, many=True, context={"request": request}).data,
                "provider": provider,
                # Devise réellement débitée en Mobile Money : fixe avec GeniusPay, celle du pays avec Monerails.
                "mobile_money_currency": (
                    None if provider == "monerails" else settings.GENIUSPAY_MOBILE_MONEY_CURRENCY.upper()
                ),
                # Carte bancaire : tous les pays, page sécurisée du prestataire carte (GeniusPay ou MaishaPay).
                **_card_options(),
            }
            cache.set(COUNTRIES_CACHE_KEY, data, 600)
        return Response(data)


class CheckoutView(APIView):
    """Lance un paiement. Le montant vient toujours de l'offre en base, jamais de l'app."""

    throttle_classes = [CheckoutBurstThrottle, CheckoutHourlyThrottle, CheckoutIPThrottle]

    def post(self, request):
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            tx = create_checkout(
                user=request.user,
                plan=data["plan"],
                country_code=data.get("country", ""),
                series=data.get("series"),
                client_reference=data.get("client_reference", ""),
                method=data.get("method", ""),
                card_provider=data.get("card_provider", ""),
                card_holder=(data.get("card_first_name", ""), data.get("card_last_name", "")),
                ip=client_ip(request),
                user_agent=request.headers.get("User-Agent", ""),
            )
        except PaymentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status)
        return Response(_payload(tx, request.user), status=status.HTTP_201_CREATED)


class TransactionStatusView(APIView):
    """Suivi d'une transaction par son propriétaire (revérifiée auprès de Monerails si ouverte)."""

    throttle_classes = [PaymentStatusThrottle]

    def get(self, request, public_id):
        tx = get_object_or_404(Transaction.objects.select_related("plan"), public_id=public_id, user=request.user)
        tx = refresh_from_provider(tx)
        return Response(_payload(tx, request.user))


SAFE_HEADERS = ("Monerail-Event-Id", "Monerail-Event-Type", "Monerail-Delivery-Attempt", "User-Agent", "Content-Type")
HANDLED_EVENTS = ("checkout.session.", "collection.")


@method_decorator(csrf_exempt, name="dispatch")
class MonerailsWebhookView(APIView):
    """Notifications Monerails : tout est enregistré, seules les signatures valides sont traitées.

    Monerails attend une réponse 2xx en moins de 10 s : le traitement (revérification auprès de l'API)
    se fait juste après la réponse. Un même événement peut arriver plusieurs fois : il n'est traité qu'une fois.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [WebhookThrottle]

    def post(self, request):
        ip = client_ip(request)
        length = int(request.META.get("CONTENT_LENGTH") or 0)
        if length > settings.PAYMENT_WEBHOOK_MAX_BYTES:
            logger.warning("Webhook trop volumineux (%s octets) depuis %s", length, ip)
            return Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        raw = request.body
        headers = {h: request.headers.get(h, "")[:200] for h in SAFE_HEADERS if request.headers.get(h)}
        try:
            payload = json.loads(raw.decode())
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            payload = None

        valid = monerails.verify_signature(raw, request.headers.get("Monerail-Signature", ""))
        if not valid or payload is None:
            # Trace de sécurité, contenu tronqué pour ne pas laisser remplir la base.
            WebhookEvent.objects.create(
                status=WebhookEvent.STATUS_REJECTED,
                signature_valid=valid,
                headers=headers,
                ip_address=ip,
                payload={"raw": raw[:2000].decode(errors="replace")},
                error="Signature invalide ou trop ancienne" if not valid else "Contenu illisible",
            )
            logger.warning("Webhook Monerails refusé depuis %s", ip)
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)

        event_type = str(payload.get("type") or request.headers.get("Monerail-Event-Type") or "")[:50]
        obj = (payload.get("data") or {}).get("object") if isinstance(payload.get("data"), dict) else None
        obj = obj if isinstance(obj, dict) else {}
        livemode = payload.get("livemode") is True
        environment = "live" if livemode else "test"
        event_id = str(payload.get("id") or request.headers.get("Monerail-Event-Id") or "")[:120] or None

        # Un événement de test n'agit jamais sur la production (et inversement).
        mismatch = environment != monerails.key_mode()
        tx = None if mismatch else find_transaction(obj)

        try:
            with db_transaction.atomic():
                webhook = WebhookEvent.objects.create(
                    event_id=event_id,
                    event_type=event_type,
                    environment=environment,
                    reference=str(obj.get("id") or "")[:64],
                    transaction=tx,
                    signature_valid=True,
                    status=WebhookEvent.STATUS_IGNORED if mismatch else WebhookEvent.STATUS_RECEIVED,
                    payload=payload,
                    headers=headers,
                    ip_address=ip,
                    error="Mode test/live différent" if mismatch else "",
                )
        except IntegrityError:
            return Response({"detail": "Déjà reçu"})  # renvoi de Monerails : déjà enregistré

        if not mismatch and event_type.startswith(HANDLED_EVENTS):
            run_in_background(process_webhook, webhook.pk)
        elif not mismatch:
            WebhookEvent.objects.filter(pk=webhook.pk).update(status=WebhookEvent.STATUS_IGNORED, error="Événement non géré")
        return Response({"detail": "OK"})


CALLBACK_SAFE_PARAMS = 20


class MaishaPayCallbackView(APIView):
    """Retour du client après la page carte MaishaPay (GET avec paramètres, ou POST).

    Rien de ce qui arrive ici n'est cru : on redemande toujours l'état réel à l'API MaishaPay
    avec notre propre référence, puis on renvoie le client vers la page de retour du site.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [WebhookThrottle]

    def _handle(self, request, reference):
        params = {k: str(v)[:120] for k, v in list(request.query_params.items())[:CALLBACK_SAFE_PARAMS]}
        tx = None
        if len(reference) == 32 and all(c in "0123456789abcdef" for c in reference):
            tx = Transaction.objects.filter(public_id=reference, gateway=maishapay.PROVIDER).first()
        if tx is not None:
            log_event(tx, TransactionEvent.WEBHOOK, "Retour de la page carte MaishaPay", params=params)
            if not tx.is_final or tx.status == Transaction.STATUS_EXPIRED:
                try:
                    tx = confirm_card_with_provider(tx, source="callback")
                except maishapay.MaishaPayError as exc:
                    logger.warning("Vérification MaishaPay impossible pour %s : %s", tx.public_id, exc)
        else:
            logger.warning("Retour MaishaPay pour une référence inconnue depuis %s", client_ip(request))

        target = settings.PAYMENT_SUCCESS_URL
        if tx is not None and tx.status in (Transaction.STATUS_FAILED, Transaction.STATUS_CANCELLED) and settings.PAYMENT_ERROR_URL:
            target = settings.PAYMENT_ERROR_URL
        if not target:
            return Response({"detail": "OK", "status": tx.status if tx else "unknown"})
        sep = "&" if "?" in target else "?"
        return HttpResponseRedirect(f"{target}{sep}tx={tx.public_id}" if tx else target)

    def get(self, request, reference):
        return self._handle(request, reference)

    def post(self, request, reference):
        return self._handle(request, reference)


GENIUSPAY_SAFE_HEADERS = ("X-Webhook-Event", "X-Webhook-Timestamp", "X-Webhook-Environment", "User-Agent", "Content-Type")


@method_decorator(csrf_exempt, name="dispatch")
class GeniusPayWebhookView(APIView):
    """Notifications GeniusPay (paiement par carte) : tout est enregistré, seules les signatures valides
    sont traitées, et l'état réel est toujours redemandé à l'API GeniusPay."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [WebhookThrottle]

    def post(self, request):
        ip = client_ip(request)
        length = int(request.META.get("CONTENT_LENGTH") or 0)
        if length > settings.PAYMENT_WEBHOOK_MAX_BYTES:
            logger.warning("Webhook GeniusPay trop volumineux (%s octets) depuis %s", length, ip)
            return Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        raw = request.body
        headers = {h: request.headers.get(h, "")[:200] for h in GENIUSPAY_SAFE_HEADERS if request.headers.get(h)}
        try:
            payload = json.loads(raw.decode())
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            payload = None

        valid = geniuspay.verify_signature(
            raw, request.headers.get("X-Webhook-Timestamp", ""), request.headers.get("X-Webhook-Signature", "")
        )
        if not valid or payload is None:
            WebhookEvent.objects.create(
                status=WebhookEvent.STATUS_REJECTED, signature_valid=valid, headers=headers, ip_address=ip,
                payload={"raw": raw[:2000].decode(errors="replace")},
                error="Signature invalide" if not valid else "Contenu illisible",
            )
            logger.warning("Webhook GeniusPay refusé depuis %s", ip)
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)

        event_type = str(payload.get("event") or request.headers.get("X-Webhook-Event") or "")[:50]
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        tx_data = data.get("transaction") if isinstance(data.get("transaction"), dict) else data
        environment = str(data.get("environment") or request.headers.get("X-Webhook-Environment") or "")[:10]
        reference = str(tx_data.get("reference") or "")[:64]
        event_id = str(
            payload.get("id") or f"gp:{event_type}:{reference or tx_data.get('id', '')}:{payload.get('timestamp', '')}"
        )[:120]
        # Une notification sandbox n'agit jamais sur la production (et inversement).
        mismatch = environment in ("sandbox", "live") and environment != geniuspay.key_environment()
        tx = None if mismatch else geniuspay_find_transaction(tx_data)
        try:
            with db_transaction.atomic():
                webhook = WebhookEvent.objects.create(
                    event_id=event_id, event_type=event_type, environment=environment, reference=reference,
                    transaction=tx, signature_valid=True,
                    status=WebhookEvent.STATUS_IGNORED if mismatch else WebhookEvent.STATUS_RECEIVED,
                    payload=payload, headers=headers, ip_address=ip,
                    error="Environnement différent" if mismatch else "",
                )
        except IntegrityError:
            return Response({"detail": "Déjà reçu"})
        if not mismatch and event_type.startswith("payment."):
            run_in_background(process_geniuspay_webhook, webhook.pk)
        elif not mismatch:
            WebhookEvent.objects.filter(pk=webhook.pk).update(status=WebhookEvent.STATUS_IGNORED, error="Événement non géré")
        return Response({"detail": "OK"})
