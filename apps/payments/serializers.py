from django.conf import settings
from rest_framework import serializers

from apps.catalog.models import Series
from apps.subscriptions.models import Plan

from . import maishapay
from .models import Country, Operator, Transaction, major_amount


class OperatorSerializer(serializers.ModelSerializer):
    logo = serializers.SerializerMethodField()
    prefixes = serializers.SerializerMethodField()

    class Meta:
        model = Operator
        fields = ["code", "name", "logo", "color", "prefixes"]

    def get_logo(self, obj):
        if not obj.logo:
            return None
        request = self.context.get("request")
        url = obj.logo.url
        return request.build_absolute_uri(url) if request else url

    def get_prefixes(self, obj):
        return obj.prefix_list


class CountrySerializer(serializers.ModelSerializer):
    flag = serializers.CharField(read_only=True)
    mobile_money = serializers.SerializerMethodField()
    # Carte bancaire (MaishaPay) : ouverte à tous les pays dès que les clés sont configurées.
    card = serializers.SerializerMethodField()
    operators = serializers.SerializerMethodField()

    class Meta:
        model = Country
        fields = ["code", "name", "flag", "dial_code", "currency", "phone_digits", "mobile_money", "card", "operators"]

    def get_card(self, obj):
        from .services import card_configured

        return card_configured()

    def get_mobile_money(self, obj):
        from .services import mobile_money_operators

        return obj.mobile_money_enabled and bool(mobile_money_operators(obj))

    def get_operators(self, obj):
        from .services import mobile_money_operators

        if not obj.mobile_money_enabled:
            return []
        # Seuls les opérateurs réellement payables chez le prestataire Mobile Money (Reeserva).
        return OperatorSerializer(mobile_money_operators(obj), many=True, context=self.context).data


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.SlugRelatedField(slug_field="code", queryset=Plan.objects.filter(is_active=True))
    # Mobile Money (Reeserva) ou carte bancaire (page sécurisée MaishaPay).
    method = serializers.ChoiceField(choices=[c for c, _ in Transaction.METHOD_CHOICES], required=False)
    card_provider = serializers.ChoiceField(choices=list(maishapay.CARD_PROVIDERS), required=False)
    # Nom du titulaire, tel qu'écrit sur la carte (transmis à MaishaPay, jamais de numéro de carte).
    card_first_name = serializers.RegexField(
        r"^[^\W\d_](?:[^\W\d_]|[ '’.-]){0,59}$", required=False, allow_blank=True,
        error_messages={"invalid": "Prénom invalide : lettres, espaces, tirets et apostrophes uniquement."},
    )
    card_last_name = serializers.RegexField(
        r"^[^\W\d_](?:[^\W\d_]|[ '’.-]){0,59}$", required=False, allow_blank=True,
        error_messages={"invalid": "Nom invalide : lettres, espaces, tirets et apostrophes uniquement."},
    )
    country = serializers.RegexField(r"^[A-Za-z]{2}$", required=False, allow_blank=True)
    operator = serializers.SlugField(max_length=30, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=24, required=False, allow_blank=True)
    series = serializers.SlugField(max_length=200, required=False, allow_blank=True)
    client_reference = serializers.RegexField(r"^[A-Za-z0-9_-]{8,64}$", required=False, allow_blank=True)

    def validate_series(self, value):
        if not value:
            return None
        return Series.objects.filter(slug=value, is_published=True).first()

    def validate(self, attrs):
        from .services import partner_checkout_enabled

        method = attrs.get("method")
        direct_mobile_money = settings.DIRECT_MOBILE_MONEY_ENABLED and (
            method == Transaction.METHOD_MOBILE_MONEY or (not method and not partner_checkout_enabled())
        )
        if method != Transaction.METHOD_CARD and not direct_mobile_money:
            # Page Chariow : seule l'offre est demandée (pays + numéro uniquement si le profil n'en a pas).
            if attrs.get("phone") and not attrs.get("country"):
                raise serializers.ValidationError({"country": "Choisis le pays de ton numéro."})
            attrs["method"] = Transaction.METHOD_PARTNER
            return attrs
        if method == Transaction.METHOD_CARD:
            # MaishaPay : type de carte et nom du titulaire demandés dans l'app.
            errors = {}
            if not attrs.get("card_provider"):
                errors["card_provider"] = "Choisis le type de ta carte."
            if not (attrs.get("card_first_name") or "").strip():
                errors["card_first_name"] = "Saisis le prénom écrit sur la carte."
            if not (attrs.get("card_last_name") or "").strip():
                errors["card_last_name"] = "Saisis le nom écrit sur la carte."
            if errors:
                raise serializers.ValidationError(errors)
            return attrs
        if not attrs.get("country"):
            raise serializers.ValidationError({"country": "Choisis ton pays."})
        # Reeserva : opérateur et numéro choisis dans l'app (avec Monerails, sur sa page sécurisée).
        if settings.MOBILE_MONEY_PROVIDER != "monerails":
            errors = {}
            if not attrs.get("operator"):
                errors["operator"] = "Choisis ton opérateur Mobile Money."
            if not attrs.get("phone"):
                errors["phone"] = "Saisis ton numéro Mobile Money."
            if errors:
                raise serializers.ValidationError(errors)
        return attrs


def validation_seconds_left(tx):
    """Mobile Money par push USSD : secondes restantes pour valider sur le téléphone (compte à rebours).
    Calculé par le serveur pour ne pas dépendre de l'heure du téléphone. None hors attente USSD."""
    from datetime import timedelta

    from django.conf import settings
    from django.utils import timezone

    if tx.gateway != "reeserva" or tx.status not in tx.OPEN_STATUSES or not tx.created_at:
        return None
    deadline = tx.created_at + timedelta(seconds=settings.PAYMENT_PUSH_WAIT_SECONDS)
    return max(0, int((deadline - timezone.now()).total_seconds()))


def transaction_payload(tx, subscription=None):
    from django.conf import settings

    return {
        "id": str(tx.public_id),
        "status": tx.status,
        "method": tx.method,
        "amount": major_amount(tx.amount, tx.currency),
        "currency": tx.currency,
        "amount_usd": float(tx.amount_usd) if tx.amount_usd is not None else None,
        "plan": tx.plan.code,
        "redirect_url": tx.checkout_url or None,
        # "ussd" : le client valide sur son téléphone (aucune page à ouvrir) ; "redirect" : page sécurisée.
        "flow": "ussd" if tx.gateway == "reeserva" else "redirect",
        # Page de paiement du partenaire (Chariow) : Mobile Money ou carte, au choix du client.
        "partner": "Chariow" if tx.gateway == "chariow" else None,
        "phone": tx.masked_phone if tx.gateway == "reeserva" else None,
        "operator": tx.operator.name if tx.gateway == "reeserva" and tx.operator_id else None,
        "subscription": subscription,
        "sandbox": tx.environment in ("test", "sandbox"),
        "validation_seconds": validation_seconds_left(tx),
        "validation_window": settings.PAYMENT_PUSH_WAIT_SECONDS if tx.gateway == "reeserva" else None,
        # Une nouvelle demande peut être renvoyée pour ce paiement Mobile Money (échoué, expiré ou annulé).
        "can_retry": tx.gateway == "reeserva" and tx.status in (tx.STATUS_FAILED, tx.STATUS_EXPIRED, tx.STATUS_CANCELLED),
    }
