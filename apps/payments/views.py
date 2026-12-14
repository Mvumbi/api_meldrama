import json
import logging

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction as db_transaction
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.subscriptions.services import subscription_status

from . import geniuspay
from .models import Country, Transaction, WebhookEvent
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
    create_checkout,
    extract_transaction_data,
    find_transaction,
    process_webhook,
    refresh_from_provider,
    run_in_background,
)

logger = logging.getLogger("apps.payments")
COUNTRIES_CACHE_KEY = "payments:countries:v1"


def _payload(tx, user):
    sub = subscription_status(user) if tx.status == Transaction.STATUS_COMPLETED else None
    return transaction_payload(tx, sub)


class CountriesView(APIView):
    """Pays et opérateurs proposés au paiement (mis en cache, public)."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [CountriesThrottle]

    def get(self, request):
        data = cache.get(COUNTRIES_CACHE_KEY)
        if data is None:
            countries = Country.objects.filter(is_active=True).prefetch_related("operators")
            data = {
                "countries": CountrySerializer(countries, many=True, context={"request": request}).data,
                "card_gateway": settings.GENIUSPAY_CARD_GATEWAY or "card",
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
                method=data["method"],
                country_code=data.get("country", ""),
                operator_code=data.get("operator", ""),
                phone=data.get("phone", ""),
                series=data.get("series"),
                client_reference=data.get("client_reference", ""),
                ip=client_ip(request),
                user_agent=request.headers.get("User-Agent", ""),
            )
        except PaymentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status)
        return Response(_payload(tx, request.user), status=status.HTTP_201_CREATED)


class TransactionStatusView(APIView):
    """Suivi d'une transaction par son propriétaire (revérifiée auprès de GeniusPay si ouverte)."""

    throttle_classes = [PaymentStatusThrottle]

    def get(self, request, public_id):
        tx = get_object_or_404(Transaction.objects.select_related("plan"), public_id=public_id, user=request.user)
        tx = refresh_from_provider(tx)
        return Response(_payload(tx, request.user))


SAFE_HEADERS = ("X-Webhook-Event", "X-Webhook-Timestamp", "X-Webhook-Environment", "User-Agent", "Content-Type")


@method_decorator(csrf_exempt, name="dispatch")
class GeniusPayWebhookView(APIView):
    """Notifications GeniusPay : tout est enregistré, seules les signatures valides sont traitées."""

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

        valid = geniuspay.verify_signature(
            raw, request.headers.get("X-Webhook-Timestamp", ""), request.headers.get("X-Webhook-Signature", "")
        )
        if not valid or payload is None:
            # Trace de sécurité, contenu tronqué pour ne pas laisser remplir la base.
            WebhookEvent.objects.create(
                status=WebhookEvent.STATUS_REJECTED,
                signature_valid=valid,
                headers=headers,
                ip_address=ip,
                payload={"raw": raw[:2000].decode(errors="replace")},
                error="Signature invalide" if not valid else "Contenu illisible",
            )
            logger.warning("Webhook GeniusPay refusé depuis %s", ip)
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)

        event_type = str(payload.get("event") or request.headers.get("X-Webhook-Event") or "")[:50]
        data, tx_data = extract_transaction_data(payload)
        environment = str(data.get("environment") or request.headers.get("X-Webhook-Environment") or "")[:10]
        reference = str(tx_data.get("reference") or "")[:64]
        event_id = str(
            payload.get("id") or f"{event_type}:{reference or tx_data.get('id', '')}:{payload.get('timestamp', '')}"
        )[:120]

        # Une notification sandbox n'agit jamais sur la production (et inversement).
        expected_env = geniuspay.key_environment()
        mismatch = environment in ("sandbox", "live") and environment != expected_env
        tx = None if mismatch else find_transaction(tx_data)

        try:
            with db_transaction.atomic():
                webhook = WebhookEvent.objects.create(
                    event_id=event_id,
                    event_type=event_type,
                    environment=environment,
                    reference=reference,
                    transaction=tx,
                    signature_valid=True,
                    status=WebhookEvent.STATUS_IGNORED if mismatch else WebhookEvent.STATUS_RECEIVED,
                    payload=payload,
                    headers=headers,
                    ip_address=ip,
                    error="Environnement différent" if mismatch else "",
                )
        except IntegrityError:
            return Response({"detail": "Déjà reçu"})  # renvoi de GeniusPay : déjà enregistré

        if not mismatch and event_type.startswith("payment."):
            run_in_background(process_webhook, webhook.pk)
        elif not mismatch:
            WebhookEvent.objects.filter(pk=webhook.pk).update(status=WebhookEvent.STATUS_IGNORED, error="Événement non géré")
        return Response({"detail": "OK"})
