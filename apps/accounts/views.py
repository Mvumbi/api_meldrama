from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from rest_framework import generics, permissions, status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from . import lockout
from .emails import send_password_changed_notice, send_password_reset_code
from .models import PasswordResetCode
from .serializers import (
    ChangePasswordSerializer,
    EmailTokenObtainPairSerializer,
    LogoutSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PasswordResetVerifySerializer,
    RegisterSerializer,
    UserSerializer,
    tokens_for,
)

User = get_user_model()

INVALID_CODE_MESSAGE = "Code invalide ou expiré."
RESET_REQUEST_MESSAGE = (
    "Si un compte existe avec cette adresse, un code de réinitialisation vient d'y être envoyé."
)


def logout_everywhere(user):
    """Révoque tous les refresh tokens de l'utilisateur (déconnexion de tous les appareils)."""
    for token in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=token)


class AuthThrottleMixin:
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"


class RegisterView(AuthThrottleMixin, generics.GenericAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(
            {**tokens_for(user), "user": UserSerializer(user).data},
            status=status.HTTP_201_CREATED,
        )


def _locked_response(seconds):
    minutes = max(1, -(-seconds // 60))
    response = Response(
        {
            "code": "ACCOUNT_LOCKED",
            "detail": f"Trop de tentatives de connexion. Réessaie dans {minutes} minute(s).",
            "retry_after": seconds,
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    response["Retry-After"] = str(seconds)
    return response


class LoginView(AuthThrottleMixin, TokenObtainPairView):
    serializer_class = EmailTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        email = str(request.data.get("email", "")).strip().lower()
        remaining = lockout.seconds_remaining(email)
        if remaining:
            return _locked_response(remaining)
        try:
            response = super().post(request, *args, **kwargs)
        except AuthenticationFailed:
            locked_for = lockout.register_failure(email)
            if locked_for:
                return _locked_response(locked_for)
            raise
        lockout.reset(email)
        return response


class RefreshView(AuthThrottleMixin, TokenRefreshView):
    pass


class LogoutView(generics.GenericAPIView):
    serializer_class = LogoutSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            token = RefreshToken(serializer.validated_data["refresh"])
            if str(token.get("user_id")) != str(request.user.id):
                return Response({"detail": "Jeton invalide."}, status=status.HTTP_400_BAD_REQUEST)
            token.blacklist()
        except TokenError:
            # Jeton déjà expiré ou révoqué : l'utilisateur est de toute façon déconnecté.
            pass
        return Response(status=status.HTTP_205_RESET_CONTENT)


class MeView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer
    http_method_names = ["get", "patch"]

    def get_object(self):
        return self.request.user


class ChangePasswordView(generics.GenericAPIView):
    serializer_class = ChangePasswordSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        with transaction.atomic():
            user.set_password(serializer.validated_data["new_password"])
            user.save(update_fields=["password"])
            logout_everywhere(user)
        send_password_changed_notice(user)
        # Nouveaux jetons pour rester connecté sur l'appareil actuel
        return Response({**tokens_for(user), "detail": "Mot de passe modifié."})


class PasswordResetRequestView(generics.GenericAPIView):
    """Étape 1 : envoie un code à 6 chiffres par email.

    La réponse est toujours identique, que le compte existe ou non,
    pour ne pas révéler quelles adresses sont inscrites.
    """

    serializer_class = PasswordResetRequestSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = User.objects.filter(email__iexact=serializer.validated_data["email"], is_active=True).first()
        if user:
            _, raw_code = PasswordResetCode.issue_for(user)
            send_password_reset_code(user, raw_code)
        return Response({"detail": RESET_REQUEST_MESSAGE})


def _find_usable_code(email):
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if not user:
        return None, None
    code = PasswordResetCode.objects.filter(user=user, used_at__isnull=True).first()
    return user, code


class PasswordResetVerifyView(AuthThrottleMixin, generics.GenericAPIView):
    """Étape 2 (facultative côté app) : vérifie le code avant d'afficher le champ nouveau mot de passe."""

    serializer_class = PasswordResetVerifySerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        _, code = _find_usable_code(serializer.validated_data["email"])
        if not code or not code.check_code(serializer.validated_data["code"]):
            return Response({"detail": INVALID_CODE_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Code valide."})


class PasswordResetConfirmView(AuthThrottleMixin, generics.GenericAPIView):
    """Étape 3 : code + nouveau mot de passe. Déconnecte tous les appareils."""

    serializer_class = PasswordResetConfirmSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user, code = _find_usable_code(data["email"])
        if not code or not code.check_code(data["code"]):
            return Response({"detail": INVALID_CODE_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(data["new_password"], user=user)
        except Exception as exc:  # ValidationError de Django
            return Response({"new_password": list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            user.set_password(data["new_password"])
            user.save(update_fields=["password"])
            code.mark_used()
            logout_everywhere(user)
        send_password_changed_notice(user)
        return Response({"detail": "Mot de passe réinitialisé. Tu peux te connecter avec ton nouveau mot de passe."})
