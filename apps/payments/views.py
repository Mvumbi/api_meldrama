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

from . import chariow, maishapay, monerails, reeserva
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
    expire_unvalidated_push,
    retry_push,
    card_configured,
    card_provider_name,
    chariow_find_transaction,
    log_event,
    partner_checkout_enabled,
    process_chariow_webhook,
    mobile_money_provider_name,
    find_transaction,
    payable_countries,
    process_reeserva_webhook,
    process_webhook,
    reeserva_find_transaction,
    refresh_from_provider,
    run_in_background,
)

logger = logging.getLogger("apps.payments")
COUNTRIES_CACHE_KEY = "payments:countries:v8"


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
    """Pays et opérateurs proposés au paiement (mis en cache, public)."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [CountriesThrottle]

    def get(self, request):
        data = cache.get(COUNTRIES_CACHE_KEY)
        if data is None:
            # Pays où le Mobile Money est ouvert chez le prestataire choisi (Reeserva ou Monerails).
            countries = payable_countries().prefetch_related("operators")
            provider = mobile_money_provider_name()
            data = {
                "countries": CountrySerializer(countries, many=True, context={"request": request}).data,
                "provider": provider,
                # Débit dans la devise de chaque pays (XAF, XOF ou CDF).
                "mobile_money_currency": None,
                # Mobile Money : page Chariow ; l'ancien parcours direct (Reeserva) seulement s'il est réactivé.
                "mobile_money_flow": (
                    ("ussd" if provider == reeserva.PROVIDER else "redirect")
                    if settings.DIRECT_MOBILE_MONEY_ENABLED else "partner"
                ),
                # Carte bancaire : tous les pays, page sécurisée MaishaPay (CyberSource).
                **_card_options(),
                # "partner" : un clic sur l'offre suffit, le client paie sur la page sécurisée Chariow
                # (Mobile Money ou carte) puis revient sur MelDrama. Sinon : parcours Mobile Money / carte ci-dessus.
                "checkout_flow": "partner" if partner_checkout_enabled() or not settings.DIRECT_MOBILE_MONEY_ENABLED else "direct",
                "partner_name": "Chariow" if partner_checkout_enabled() else None,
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
                operator=data.get("operator", ""),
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
        # Mobile Money : vérification plus fréquente pour confirmer l'accès dès la validation sur le téléphone.
        tx = refresh_from_provider(tx, min_interval_seconds=2 if tx.gateway == "reeserva" else 4)
        # Délai de validation dépassé sans confirmation : échec (une validation tardive reste prise en compte).
        tx = expire_unvalidated_push(tx)
        return Response(_payload(tx, request.user))


class TransactionCancelView(APIView):
    """Le client abandonne une demande Mobile Money en attente (bouton « Annuler »)."""

    throttle_classes = [PaymentStatusThrottle]

    def post(self, request, public_id):
        tx = get_object_or_404(Transaction.objects.select_related("plan"), public_id=public_id, user=request.user)
        # Dernière vérification : si le paiement vient d'être validé, on ne l'annule surtout pas.
        tx = refresh_from_provider(tx, min_interval_seconds=0)
        tx = expire_unvalidated_push(tx, cancelled=True)
        return Response(_payload(tx, request.user))


class TransactionRetryView(APIView):
    """« Renvoyer la demande » : nouvelle demande Mobile Money avec les mêmes offre, opérateur et numéro."""

    throttle_classes = [CheckoutBurstThrottle, CheckoutHourlyThrottle, CheckoutIPThrottle]

    def post(self, request, public_id):
        tx = get_object_or_404(
            Transaction.objects.select_related("plan", "operator", "series", "user"), public_id=public_id, user=request.user,
        )
        try:
            new_tx = retry_push(tx, ip=client_ip(request), user_agent=request.headers.get("User-Agent", ""))
        except PaymentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status)
        return Response(_payload(new_tx, request.user), status=status.HTTP_201_CREATED)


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


REESERVA_SAFE_HEADERS = ("X-Riserva-Event", "X-Riserva-Company", "X-Riserva-Mode", "User-Agent", "Content-Type")
REESERVA_HANDLED_EVENTS = ("payment.collected", "payment.succeeded", "payment.failed")


@method_decorator(csrf_exempt, name="dispatch")
class ReeservaWebhookView(APIView):
    """Notifications Reeserva (Mobile Money) : tout est enregistré, seules les signatures valides sont
    traitées, et l'état réel est toujours redemandé à l'API Reeserva (GET /payments/{id}).

    Reeserva traite une réponse 4xx comme un refus définitif (aucun renvoi) et réessaie sur 5xx.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [WebhookThrottle]

    def post(self, request):
        ip = client_ip(request)
        length = int(request.META.get("CONTENT_LENGTH") or 0)
        if length > settings.PAYMENT_WEBHOOK_MAX_BYTES:
            logger.warning("Webhook Reeserva trop volumineux (%s octets) depuis %s", length, ip)
            return Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        raw = request.body
        headers = {h: request.headers.get(h, "")[:200] for h in REESERVA_SAFE_HEADERS if request.headers.get(h)}
        try:
            payload = json.loads(raw.decode())
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            payload = None

        valid = reeserva.verify_signature(raw, request.headers.get("X-Riserva-Signature", ""))
        if not valid or payload is None:
            WebhookEvent.objects.create(
                status=WebhookEvent.STATUS_REJECTED, signature_valid=valid, headers=headers, ip_address=ip,
                payload={"raw": raw[:2000].decode(errors="replace")},
                error="Signature invalide ou trop ancienne" if not valid else "Contenu illisible",
            )
            logger.warning("Webhook Reeserva refusé depuis %s", ip)
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)

        event_type = str(payload.get("event") or request.headers.get("X-Riserva-Event") or "")[:50]
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        reference = str(data.get("transactionId") or data.get("id") or "")[:64]
        environment = "test" if request.headers.get("X-Riserva-Mode", "").upper() == "SANDBOX" else "live"
        # Un même événement peut arriver deux fois (webhook global + notify_url, renvois) : traité une fois.
        event_id = f"rs:{event_type}:{reference or payload.get('sentAt', '')}"[:120]
        # Un événement du bac à sable n'agit jamais sur la production (et inversement).
        mismatch = environment != reeserva.key_mode()
        tx = None if mismatch else reeserva_find_transaction(data)
        try:
            with db_transaction.atomic():
                webhook = WebhookEvent.objects.create(
                    event_id=event_id, event_type=event_type, environment=environment, reference=reference,
                    transaction=tx, signature_valid=True,
                    status=WebhookEvent.STATUS_IGNORED if mismatch else WebhookEvent.STATUS_RECEIVED,
                    payload=payload, headers=headers, ip_address=ip,
                    error="Mode bac à sable/production différent" if mismatch else "",
                )
        except IntegrityError:
            return Response({"detail": "Déjà reçu"})
        if not mismatch and event_type in REESERVA_HANDLED_EVENTS:
            run_in_background(process_reeserva_webhook, webhook.pk)
        elif not mismatch:
            WebhookEvent.objects.filter(pk=webhook.pk).update(status=WebhookEvent.STATUS_IGNORED, error="Événement non géré")
        return Response({"detail": "OK"})


CHARIOW_SAFE_HEADERS = ("X-Pulse-Delivery-Id", "X-Pulse-Event", "User-Agent", "Content-Type")


@method_decorator(csrf_exempt, name="dispatch")
class ChariowWebhookView(APIView):
    """Pulses Chariow (successful.sale, failed.sale, abandoned.sale) : signature HMAC vérifiée, chaque
    livraison traitée une seule fois, et l'état réel de la vente toujours redemandé à l'API Chariow.

    Chariow attend une réponse 2xx en moins de 30 s et désactive la Pulse après 5 échecs : on répond
    tout de suite et on traite juste après.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [WebhookThrottle]

    def post(self, request):
        ip = client_ip(request)
        length = int(request.META.get("CONTENT_LENGTH") or 0)
        if length > settings.PAYMENT_WEBHOOK_MAX_BYTES:
            logger.warning("Pulse Chariow trop volumineuse (%s octets) depuis %s", length, ip)
            return Response({"detail": "Payload too large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        raw = request.body
        headers = {h: request.headers.get(h, "")[:200] for h in CHARIOW_SAFE_HEADERS if request.headers.get(h)}
        try:
            payload = json.loads(raw.decode())
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            payload = None

        valid = chariow.verify_signature(raw, request.headers.get("X-Chariow-Signature", ""))
        if not valid or payload is None:
            WebhookEvent.objects.create(
                status=WebhookEvent.STATUS_REJECTED, signature_valid=valid, headers=headers, ip_address=ip,
                payload={"raw": raw[:500].decode(errors="replace")} if valid else {},
                error="Signature invalide" if not valid else "Contenu illisible",
            )
            logger.warning("Pulse Chariow refusée depuis %s", ip)
            return Response({"detail": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)

        event_type = str(payload.get("event") or request.headers.get("X-Pulse-Event") or "")[:50]
        sale = payload.get("sale") if isinstance(payload.get("sale"), dict) else {}
        reference = str(sale.get("id") or "")[:64]
        delivery = str(request.headers.get("X-Pulse-Delivery-Id") or "")[:100]
        event_id = f"ch:{delivery or event_type + ':' + reference}"[:120]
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
