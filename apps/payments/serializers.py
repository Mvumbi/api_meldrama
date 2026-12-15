from django.conf import settings
from rest_framework import serializers

from apps.catalog.models import Series
from apps.subscriptions.models import Plan

from .models import Country, Operator, Transaction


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
    # Monerails n'accepte pas encore les cartes : seul le Mobile Money est proposé.
    card = serializers.SerializerMethodField()
    operators = serializers.SerializerMethodField()

    class Meta:
        model = Country
        fields = ["code", "name", "flag", "dial_code", "currency", "phone_digits", "mobile_money", "card", "operators"]

    def get_card(self, obj):
        return False

    def get_mobile_money(self, obj):
        return obj.mobile_money_enabled and any(op.is_active for op in obj.operators.all())

    def get_operators(self, obj):
        if not obj.mobile_money_enabled:
            return []
        ops = [op for op in obj.operators.all() if op.is_active]
        return OperatorSerializer(ops, many=True, context=self.context).data


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.SlugRelatedField(slug_field="code", queryset=Plan.objects.filter(is_active=True))
    # Ancien champ envoyé par les applications : seul le Mobile Money existe désormais.
    method = serializers.ChoiceField(choices=[c for c, _ in Transaction.METHOD_CHOICES], required=False)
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
        # L'opérateur et le numéro se choisissent sur la page sécurisée Monerails : seul le pays est requis.
        if not attrs.get("country"):
            raise serializers.ValidationError({"country": "Choisis ton pays."})
        return attrs


def transaction_payload(tx, subscription=None):
    return {
        "id": str(tx.public_id),
        "status": tx.status,
        "method": tx.method,
        "amount": tx.amount,
        "currency": tx.currency,
        "amount_usd": float(tx.amount_usd) if tx.amount_usd is not None else None,
        "plan": tx.plan.code,
        "redirect_url": tx.checkout_url or None,
        "subscription": subscription,
        "sandbox": tx.environment == "test" if tx.environment else not str(settings.MONERAILS_API_KEY).startswith("mr_live_"),
    }
