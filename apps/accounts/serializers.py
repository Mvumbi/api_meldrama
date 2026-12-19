from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from apps.subscriptions.services import subscription_status

User = get_user_model()


def tokens_for(user):
    from .sessions import enforce_session_limit

    refresh = RefreshToken.for_user(user)
    enforce_session_limit(user)  # au-delà de la limite, les appareils les plus anciens sont déconnectés
    return {"refresh": str(refresh), "access": str(refresh.access_token)}


class UserSerializer(serializers.ModelSerializer):
    subscription = serializers.SerializerMethodField()
    has_dashboard = serializers.SerializerMethodField()
    has_password = serializers.SerializerMethodField()
    auth_providers = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id", "email", "full_name", "phone", "date_joined", "subscription", "has_dashboard",
            "has_password", "auth_providers",
        ]
        read_only_fields = [
            "id", "email", "date_joined", "subscription", "has_dashboard", "has_password", "auth_providers",
        ]

    def validate_phone(self, value):
        from .validators import normalize_phone

        return normalize_phone(value)

    def get_has_password(self, user):
        """Faux pour un compte créé avec Google : « Mot de passe oublié » permet d'en définir un."""
        return user.has_usable_password()

    def get_auth_providers(self, user):
        """Comptes externes reliés (ex. ["google"])."""
        return sorted({acc.provider for acc in user.social_accounts.all()})

    def get_has_dashboard(self, user):
        """Vrai pour les membres de l'équipe : le site affiche alors le lien « Tableau de bord »."""
        from apps.backoffice.access import has_dashboard_access

        return has_dashboard_access(user)

    def get_subscription(self, user):
        return subscription_status(user)


class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    full_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=128)
    # Champ piège : invisible pour un humain, rempli par les robots (voir antibot.py).
    website = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def validate_email(self, value):
        from .antibot import disposable_email

        value = value.strip().lower()
        if disposable_email(value):
            raise serializers.ValidationError(
                "Utilise ton adresse email habituelle : les adresses temporaires ne sont pas acceptées."
            )
        # Avec la confirmation par email, on ne révèle jamais si une adresse est déjà inscrite.
        if not settings.EMAIL_VERIFICATION_REQUIRED and User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Un compte existe déjà avec cette adresse email.")
        return value

    def validate_full_name(self, value):
        from .antibot import spam_name

        value = " ".join(value.split())
        if any(c in value for c in "<>{}[]\\/@:;=`$") or spam_name(value):
            raise serializers.ValidationError("Nom invalide : saisis ton prénom et ton nom.")
        return value

    def validate(self, attrs):
        candidate = User(email=attrs["email"], full_name=attrs.get("full_name", ""))
        validate_password(attrs["password"], user=candidate)
        return attrs

    def create(self, validated_data):
        return User.objects.create_user(
            email=validated_data["email"],
            password=validated_data["password"],
            full_name=validated_data.get("full_name", ""),
        )


class EmailNotVerified(Exception):
    """Mot de passe correct mais adresse jamais confirmée : aucun jeton n'est délivré."""

    def __init__(self, user):
        super().__init__("Adresse email non confirmée")
        self.user = user


class EmailTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Connexion par email + mot de passe. Retourne aussi le profil."""

    default_error_messages = {
        "no_active_account": "Email ou mot de passe incorrect.",
    }

    def validate(self, attrs):
        attrs[self.username_field] = attrs.get(self.username_field, "").strip().lower()
        previous_login = User.objects.filter(email__iexact=attrs[self.username_field]).values_list("last_login", flat=True).first()
        data = super().validate(attrs)
        from .sessions import active_sessions, enforce_session_limit

        if settings.EMAIL_VERIFICATION_REQUIRED and self.user.email_verified_at is None:
            # Pas de jetons : on annule la « connexion » enregistrée par SimpleJWT et le jeton créé.
            User.objects.filter(pk=self.user.pk).update(last_login=previous_login)
            from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

            newest = active_sessions(self.user).first()
            if newest:
                BlacklistedToken.objects.get_or_create(token=newest)
            raise EmailNotVerified(self.user)
        enforce_session_limit(self.user)  # au-delà de la limite, les appareils les plus anciens sont déconnectés
        data["user"] = UserSerializer(self.user).data
        return data


class VerifyEmailSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    code = serializers.RegexField(r"^\d{6}$", error_messages={"invalid": "Le code doit contenir 6 chiffres."})

    def validate_email(self, value):
        return value.strip().lower()


class ResendCodeSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)

    def validate_email(self, value):
        return value.strip().lower()


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_old_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Mot de passe actuel incorrect.")
        return value

    def validate(self, attrs):
        validate_password(attrs["new_password"], user=self.context["request"].user)
        return attrs


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetVerifySerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.RegexField(r"^\d{6}$", error_messages={"invalid": "Le code doit contenir 6 chiffres."})

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetConfirmSerializer(PasswordResetVerifySerializer):
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)


class GoogleAuthSerializer(serializers.Serializer):
    # Jeton d'identité renvoyé par Google au site ou à l'application (JWT signé par Google).
    credential = serializers.CharField(max_length=4096, trim_whitespace=True)
