from rest_framework import serializers

from apps.catalog.models import Series
from apps.subscriptions.models import Plan

from . import maishapay
from .models import Country, Transaction, major_amount


class CountrySerializer(serializers.ModelSerializer):
    """Pays proposés pour le numéro de téléphone (page Chariow) et la carte bancaire."""

    flag = serializers.CharField(read_only=True)
    mobile_money = serializers.SerializerMethodField()
    # Carte bancaire (MaishaPay) : ouverte à tous les pays dès que les clés sont configurées.
    card = serializers.SerializerMethodField()
    # Plus d'opérateur à choisir dans MelDrama : le client le choisit sur la page sécurisée Chariow.
    operators = serializers.SerializerMethodField()

    class Meta:
        model = Country
        fields = ["code", "name", "flag", "dial_code", "currency", "phone_digits", "mobile_money", "card", "operators"]

    def get_card(self, obj):
        from .services import card_configured

        return card_configured()

    def get_mobile_money(self, obj):
        from .services import partner_checkout_enabled

        return obj.mobile_money_enabled and partner_checkout_enabled()

    def get_operators(self, obj):
        return []


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.SlugRelatedField(slug_field="code", queryset=Plan.objects.filter(is_active=True))
    # Carte bancaire (page sécurisée MaishaPay) ; sinon page sécurisée Chariow (Mobile Money).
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
    phone = serializers.CharField(max_length=24, required=False, allow_blank=True)
    series = serializers.SlugField(max_length=200, required=False, allow_blank=True)
    client_reference = serializers.RegexField(r"^[A-Za-z0-9_-]{8,64}$", required=False, allow_blank=True)

    def validate_series(self, value):
        if not value:
            return None
        return Series.objects.filter(slug=value, is_published=True).first()

    def validate(self, attrs):
        if attrs.get("method") == Transaction.METHOD_CARD:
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
        # Page Chariow : seule l'offre est demandée (pays + numéro uniquement si le profil n'en a pas).
        if attrs.get("phone") and not attrs.get("country"):
            raise serializers.ValidationError({"country": "Choisis le pays de ton numéro."})
        attrs["method"] = Transaction.METHOD_PARTNER
        return attrs


def transaction_payload(tx, subscription=None):
    """État d'un paiement pour le site et l'app. Les anciens champs du Mobile Money direct (USSD) restent
    présents avec des valeurs neutres pour ne pas casser les anciennes versions de l'app."""
    return {
        "id": str(tx.public_id),
        "status": tx.status,
        "method": tx.method,
        "amount": major_amount(tx.amount, tx.currency),
        "currency": tx.currency,
        "amount_usd": float(tx.amount_usd) if tx.amount_usd is not None else None,
        "plan": tx.plan.code,
        "redirect_url": tx.checkout_url or None,
        "flow": "redirect",
        # Page de paiement du partenaire (Chariow) : Mobile Money ou carte, au choix du client.
        "partner": "Chariow" if tx.gateway == "chariow" else None,
        "phone": None,
        "operator": None,
        "subscription": subscription,
        "sandbox": tx.environment in ("test", "sandbox"),
        "validation_seconds": None,
        "validation_window": None,
        "can_retry": False,
    }
