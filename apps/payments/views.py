import hashlib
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

from . import chariow, maishapay
from .models import Country, Transaction, TransactionEvent, WebhookEvent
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
    card_configured,
    card_provider_name,
    chariow_find_transaction,
    confirm_card_with_provider,
    create_checkout,
    log_event,
    partner_checkout_enabled,
    process_chariow_webhook,
    refresh_from_provider,
    run_in_background,
)

logger = logging.getLogger("apps.payments")
COUNTRIES_CACHE_KEY = "payments:countries:v9"


def _payload(tx, user):
    sub = subscription_status(user) if tx.status == Transaction.STATUS_COMPLETED else None
    return transaction_payload(tx, sub)


def _card_options():
    """Carte bancaire (MaishaPay) : l'app demande le type de carte et le nom du titulaire, puis le client
    saisit sa carte sur la page sécurisée CyberSource. Montant en dollars."""
    return {
        "card": card_configured(),
        "card_provider": card_provider_name(),
        "card_currency": maishapay.CURRENCY,
        "card_providers": [{"code": k, "name": v} for k, v in maishapay.CARD_PROVIDERS.items()],
        "card_details_required": True,
    }


class CountriesView(APIView):
    """Pays proposés au paiement (indicatif du numéro pour Chariow) et moyens de paiement (mis en cache, public)."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [CountriesThrottle]

    def get(self, request):
        data = cache.get(COUNTRIES_CACHE_KEY)
        if data is None:
            countries = Country.objects.filter(is_active=True).order_by("order", "name")
            partner = partner_checkout_enabled()
            data = {
                "countries": CountrySerializer(countries, many=True, context={"request": request}).data,
                # Mobile Money : uniquement par la page sécurisée Chariow.
                "provider": chariow.PROVIDER if partner else None,
                "mobile_money_currency": None,
                "mobile_money_flow": "partner",
                # Carte bancaire : tous les pays, page sécurisée MaishaPay (CyberSource).
                **_card_options(),
                # Un clic sur l'offre suffit : le client paie sur la page Chariow puis revient sur MelDrama.
                "checkout_flow": "partner",
                "partner_name": "Chariow" if partner else None,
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
                phone=data.get("phone", ""),
                ip=client_ip(request),
                user_agent=request.headers.get("User-Agent", ""),
            )
        except PaymentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status)
        return Response(_payload(tx, request.user), status=status.HTTP_201_CREATED)


class TransactionStatusView(APIView):
    """Suivi d'une transaction par son propriétaire (revérifiée auprès du prestataire si ouverte)."""

    throttle_classes = [PaymentStatusThrottle]

    def get(self, request, public_id):
        tx = get_object_or_404(Transaction.objects.select_related("plan"), public_id=public_id, user=request.user)
        tx = refresh_from_provider(tx, min_interval_seconds=4)
        return Response(_payload(tx, request.user))


def _read_body(request, label):
    """Corps brut d'une notification, refusé s'il est trop volumineux. Renvoie (corps, réponse d'erreur)."""
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > settings.PAYMENT_WEBHOOK_MAX_BYTES:
        logger.warning("%s trop volumineuse (%s octets) depuis %s", label, length, client_ip(request))
        return None, Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
    raw = request.body
    if len(raw) > settings.PAYMENT_WEBHOOK_MAX_BYTES:
        return None, Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
    return raw, None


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


CHARIOW_SAFE_HEADERS = ("X-Pulse-Delivery-Id", "X-Pulse-Event", "User-Agent", "Content-Type")


@method_decorator(csrf_exempt, name="dispatch")
class ChariowWebhookView(APIView):
    """Pulses Chariow (successful.sale, failed.sale, abandoned.sale) : signature HMAC vérifiée, chaque
    livraison traitée une seule fois, et l'état réel de la vente toujours redemandé à l'API Chariow.

    - Signature invalide : refusée (401) et seulement notée dans les journaux, jamais écrite en base
      (un inconnu ne peut pas remplir la base avec de fausses notifications).
    - Anti-rejeu : une même notification (même contenu signé) n'est enregistrée et traitée qu'une fois,
      quel que soit l'identifiant de livraison envoyé avec elle.

    Chariow attend une réponse 2xx en moins de 30 s et désactive la Pulse après 5 échecs : on répond
    tout de suite et on traite juste après.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [WebhookThrottle]

    def post(self, request):
        ip = client_ip(request)
        raw, error = _read_body(request, "Pulse Chariow")
        if error is not None:
            return error
        if not chariow.verify_signature(raw, request.headers.get("X-Chariow-Signature", "")):
            logger.warning("Pulse Chariow refusée (signature invalide) depuis %s", ip)
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            payload = json.loads(raw.decode())
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            logger.warning("Pulse Chariow signée mais illisible depuis %s", ip)
            return Response({"detail": "Invalid payload"}, status=status.HTTP_400_BAD_REQUEST)

        headers = {h: request.headers.get(h, "")[:200] for h in CHARIOW_SAFE_HEADERS if request.headers.get(h)}
        event_type = str(payload.get("event") or request.headers.get("X-Pulse-Event") or "")[:50]
        sale = payload.get("sale") if isinstance(payload.get("sale"), dict) else {}
        reference = str(sale.get("id") or "")[:64]
        # Empreinte du contenu signé : un rejeu (même corps, autre identifiant de livraison) est reconnu.
        event_id = f"ch:{hashlib.sha256(raw).hexdigest()[:64]}"
        tx = chariow_find_transaction(payload)
        try:
            with db_transaction.atomic():
                webhook = WebhookEvent.objects.create(
                    event_id=event_id, event_type=event_type, environment=chariow.key_mode(), reference=reference,
                    transaction=tx, signature_valid=True, status=WebhookEvent.STATUS_RECEIVED,
                    payload=chariow.scrub(payload), headers=headers, ip_address=ip,
                )
        except IntegrityError:
            return Response({"detail": "Déjà reçu"})
        if event_type in chariow.HANDLED_EVENTS:
            run_in_background(process_chariow_webhook, webhook.pk)
        else:
            WebhookEvent.objects.filter(pk=webhook.pk).update(status=WebhookEvent.STATUS_IGNORED, error="Événement non géré")
        return Response({"detail": "OK"})
