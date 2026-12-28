import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from . import google_auth, lockout
from .antibot import HONEYPOT_FIELD, RegisterDailyIPThrottle, RegisterIPThrottle, ResendIPThrottle, honeypot_filled
from .emails import (
    code_allowed,
    send_welcome_email,
    send_account_exists_notice,
    send_password_changed_notice,
    send_password_reset_code,
    send_verification_code,
)
from .models import PasswordResetCode, SocialAccount
from .sessions import revoke_all_sessions
from .serializers import (
    ChangePasswordSerializer,
    EmailTokenObtainPairSerializer,
    GoogleAuthSerializer,
    LogoutSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PasswordResetVerifySerializer,
    RegisterSerializer,
    ResendCodeSerializer,
    UserSerializer,
    VerifyEmailSerializer,
    EmailNotVerified,
    tokens_for,
)

logger = logging.getLogger("apps.accounts")

User = get_user_model()

INVALID_CODE_MESSAGE = "Code invalide ou expiré."
RESET_REQUEST_MESSAGE = (
    "Si un compte existe avec cette adresse, un code de réinitialisation vient d'y être envoyé."
)
VERIFY_SENT_MESSAGE = "Un code de confirmation vient d'être envoyé à ton adresse email."
RESEND_COOLDOWN_SECONDS = 60


def logout_everywhere(user):
    """Révoque tous les refresh tokens de l'utilisateur (déconnexion de tous les appareils)."""
    revoke_all_sessions(user)


class AuthThrottleMixin:
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"


def _verification_pending(email):
    """Réponse unique après une inscription : identique que l'adresse soit libre ou déjà inscrite."""
    return Response(
        {"verification_required": True, "email": email, "detail": VERIFY_SENT_MESSAGE},
        status=status.HTTP_201_CREATED,
    )


def _cooldown(kind, email, seconds=RESEND_COOLDOWN_SECONDS):
    """Vrai si un envoi du même type vient déjà d'avoir lieu pour cette adresse (anti-spam d'emails)."""
    return not cache.add(f"accounts:{kind}:{lockout._key('mail', email)}", 1, timeout=seconds)


def _send_verification(user):
    if _cooldown("verify", user.email):
        return
    _, raw_code = PasswordResetCode.issue_for(user, PasswordResetCode.PURPOSE_VERIFY)
    send_verification_code(user, raw_code)


class RegisterThrottleMixin:
    throttle_classes = [ScopedRateThrottle, RegisterIPThrottle, RegisterDailyIPThrottle]
    throttle_scope = "auth"


class RegisterView(RegisterThrottleMixin, generics.GenericAPIView):
    """Inscription. Avec la confirmation par email (production) : un code est envoyé, aucun jeton
    n'est délivré tant que l'adresse n'est pas confirmée, et la réponse ne révèle jamais si
    l'adresse était déjà inscrite."""

    serializer_class = RegisterSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        email = data["email"]

        if honeypot_filled(request.data):
            # Robot : même réponse qu'un humain, mais rien n'est créé ni envoyé.
            logger.warning("Inscription robot ignorée (champ piège « %s » rempli)", HONEYPOT_FIELD)
            if settings.EMAIL_VERIFICATION_REQUIRED:
                return _verification_pending(email)
            return Response({"detail": "Inscription impossible."}, status=status.HTTP_400_BAD_REQUEST)

        if not settings.EMAIL_VERIFICATION_REQUIRED:
            user = serializer.save()
            User.objects.filter(pk=user.pk).update(last_login=timezone.now())
            send_welcome_email(user)
            return Response({**tokens_for(user), "user": UserSerializer(user).data}, status=status.HTTP_201_CREATED)

        existing = User.objects.filter(email__iexact=email).first()
        if existing and (existing.email_verified_at or existing.is_staff or existing.is_superuser):
            # Adresse déjà confirmée : on prévient son titulaire, sans rien dire à l'auteur de la demande.
            if not _cooldown("exists", email, seconds=3600):
                send_account_exists_notice(existing)
            return _verification_pending(email)
        with transaction.atomic():
            if existing:
                # Inscription jamais confirmée : on la reprend (nouveau mot de passe, nouveau code).
                user = existing
                user.full_name = data.get("full_name", "") or user.full_name
                user.set_password(data["password"])
                user.save(update_fields=["full_name", "password"])
            else:
                user = serializer.save()
        _send_verification(user)
        return _verification_pending(email)


class VerifyEmailView(AuthThrottleMixin, generics.GenericAPIView):
    """Confirme l'adresse avec le code reçu, puis connecte l'utilisateur (jetons + profil)."""

    serializer_class = VerifyEmailSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        blocked = lockout.code_blocked("verify", email)
        if blocked:
            return _code_blocked_response(blocked)
        user = User.objects.filter(email__iexact=email, is_active=True, email_verified_at__isnull=True).first()
        code = (PasswordResetCode.objects.filter(user=user, purpose=PasswordResetCode.PURPOSE_VERIFY, used_at__isnull=True).first()
                if user else None)
        if not code or not code.check_code(serializer.validated_data["code"]):
            blocked = lockout.code_failure("verify", email)
            if blocked:
                return _code_blocked_response(blocked)
            return Response({"detail": INVALID_CODE_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)
        lockout.code_success("verify", email)
        now = timezone.now()
        with transaction.atomic():
            code.mark_used()
            # Filtre sur « non confirmé » : deux validations simultanées n'envoient qu'un seul mail de bienvenue.
            first_time = User.objects.filter(pk=user.pk, email_verified_at__isnull=True).update(
                email_verified_at=now, last_login=now,
            )
        user.refresh_from_db()
        if first_time:
            send_welcome_email(user)
        return Response({**tokens_for(user), "user": UserSerializer(user).data})


class ResendVerificationView(generics.GenericAPIView):
    """Renvoie un code de confirmation. Réponse toujours identique (n'indique pas si l'adresse existe)."""

    serializer_class = ResendCodeSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [ResendIPThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = User.objects.filter(
            email__iexact=serializer.validated_data["email"], is_active=True, email_verified_at__isnull=True,
        ).first()
        if user and settings.EMAIL_VERIFICATION_REQUIRED:
            _send_verification(user)
        return Response({"detail": "Si une inscription attend une confirmation pour cette adresse, un nouveau code vient d'y être envoyé."})


LOCKED_HARD_MESSAGE = (
    "Ce compte est verrouillé après plusieurs tentatives de connexion. Pour le débloquer, utilise "
    "« Mot de passe oublié » : tu recevras un code par email. Tu peux aussi contacter le support."
)


def _locked_response(kind, seconds=0):
    """Réponse identique que l'adresse existe ou non (rien n'est révélé)."""
    if kind == lockout.HARD:
        return Response({"code": "ACCOUNT_LOCKED_HARD", "detail": LOCKED_HARD_MESSAGE}, status=status.HTTP_403_FORBIDDEN)
    minutes = max(1, -(-seconds // 60))
    response = Response(
        {
            "code": "ACCOUNT_LOCKED",
            "detail": f"Trop de tentatives. Par sécurité, réessaie dans {minutes} minute(s).",
            "retry_after": seconds,
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    response["Retry-After"] = str(seconds)
    return response


def _code_blocked_response(seconds):
    return _locked_response(lockout.TEMP, seconds)


class LoginView(AuthThrottleMixin, TokenObtainPairView):
    """Connexion. Les échecs sont comptés par le backend d'authentification (signal user_login_failed)."""

    serializer_class = EmailTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        email = str(request.data.get("email", "")).strip().lower()
        ip = lockout.request_ip(request)
        kind, remaining = lockout.status(email, ip)
        if kind:
            return _locked_response(kind, remaining)
        try:
            response = super().post(request, *args, **kwargs)
        except EmailNotVerified as exc:
            # Mot de passe correct, adresse jamais confirmée : on renvoie un code, sans jeton.
            lockout.reset(email, ip)
            _send_verification(exc.user)
            return Response(
                {"code": "EMAIL_NOT_VERIFIED", "verification_required": True, "email": exc.user.email,
                 "detail": "Confirme d'abord ton adresse email : un code vient de t'être envoyé."},
                status=status.HTTP_403_FORBIDDEN,
            )
        except AuthenticationFailed:
            kind, remaining = lockout.status(email, ip)
            if kind:
                return _locked_response(kind, remaining)
            raise
        lockout.reset(email, ip)
        return response


GOOGLE_FAILED_MESSAGE = "La connexion avec Google n'a pas abouti. Réessaie."


class GoogleAuthView(AuthThrottleMixin, generics.GenericAPIView):
    """Connexion ou inscription avec Google.

    Le jeton d'identité est vérifié ici (signature, destinataire, expiration, email confirmé).
    - Compte Google déjà relié : connexion.
    - Email déjà inscrit : le compte Google lui est relié. Si l'adresse n'avait jamais été confirmée,
      l'ancien mot de passe est supprimé (il a pu être choisi par quelqu'un d'autre) et les sessions fermées.
    - Email inconnu : compte créé, adresse confirmée, sans mot de passe (« Mot de passe oublié » pour en définir un).
    Un compte verrouillé ou désactivé reste refusé, comme pour la connexion classique.
    """

    serializer_class = GoogleAuthSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        if not google_auth.enabled():
            return Response({"detail": "La connexion avec Google n'est pas encore disponible."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response({"detail": GOOGLE_FAILED_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)
        try:
            info = google_auth.verify_id_token(serializer.validated_data["credential"])
        except google_auth.GoogleTokenError as exc:
            logger.warning("Connexion Google refusée : %s", exc)
            return Response({"detail": GOOGLE_FAILED_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        created = False
        welcome = False  # mail de bienvenue : nouveau compte, ou première confirmation de l'adresse
        with transaction.atomic():
            social = (SocialAccount.objects.select_for_update().select_related("user")
                      .filter(provider=SocialAccount.PROVIDER_GOOGLE, uid=info["sub"]).first())
            if social:
                user = social.user
            else:
                user = User.objects.select_for_update().filter(email__iexact=info["email"]).first()
                if user is not None and (not user.is_active or user.is_locked):
                    return self._refused(user)  # rien n'est relié à un compte désactivé ou verrouillé
                if user is None:
                    user = User(email=info["email"], full_name=info["name"], email_verified_at=now)
                    user.set_unusable_password()
                    user.save()
                    created = True
                elif user.email_verified_at is None and not (user.is_staff or user.is_superuser):
                    # Inscription jamais confirmée : Google prouve que la personne possède l'adresse.
                    user.set_unusable_password()
                    user.email_verified_at = now
                    if not user.full_name:
                        user.full_name = info["name"]
                    user.save(update_fields=["password", "email_verified_at", "full_name"])
                    logout_everywhere(user)
                    welcome = True
                elif user.email_verified_at is None:
                    user.email_verified_at = now
                    user.save(update_fields=["email_verified_at"])
                social = SocialAccount.objects.create(
                    user=user, provider=SocialAccount.PROVIDER_GOOGLE, uid=info["sub"], email=info["email"],
                )

        if not user.is_active or user.is_locked:
            return self._refused(user)

        SocialAccount.objects.filter(pk=social.pk).update(last_login_at=now, email=info["email"])
        User.objects.filter(pk=user.pk).update(last_login=now)
        # Identité prouvée par Google : les échecs de mot de passe en cours sont effacés.
        lockout.reset(user.email, lockout.request_ip(request))
        user.refresh_from_db()
        logger.info("Connexion Google réussie (utilisateur %s, nouveau=%s)", user.pk, created)
        if created or welcome:
            send_welcome_email(user)
        return Response(
            {**tokens_for(user), "user": UserSerializer(user).data, "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @staticmethod
    def _refused(user):
        if user.is_locked:
            return _locked_response(lockout.HARD)
        return Response({"detail": "Ce compte est désactivé. Contacte le support."}, status=status.HTTP_403_FORBIDDEN)


class RefreshView(AuthThrottleMixin, TokenRefreshView):
    """Renouvelle les jetons et met à jour la « dernière connexion » (au plus une fois par heure).

    Un compte désactivé ou verrouillé ne peut plus renouveler ses jetons : le jeton présenté est révoqué."""

    @staticmethod
    def _refuse_blocked_account(request):
        raw = request.data.get("refresh") if hasattr(request.data, "get") else None
        if not isinstance(raw, str) or not raw:
            return None  # la vue standard renverra l'erreur habituelle
        try:
            token = RefreshToken(raw)
        except TokenError:
            return None
        user = User.objects.filter(pk=token.get("user_id")).only("is_active", "locked_at").first()
        if user is not None and user.is_active and not user.locked_at:
            return None
        try:
            token.blacklist()
        except Exception:  # déjà révoqué
            pass
        return Response({"detail": "Session expirée. Reconnecte-toi.", "code": "token_not_valid"},
                        status=status.HTTP_401_UNAUTHORIZED)

    def post(self, request, *args, **kwargs):
        refused = self._refuse_blocked_account(request)
        if refused is not None:
            return refused
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200 and response.data.get("access"):
            try:
                user_id = AccessToken(response.data["access"]).get("user_id")
            except TokenError:
                user_id = None
            if user_id:
                limit = timezone.now() - timedelta(hours=1)
                User.objects.filter(pk=user_id).exclude(last_login__gte=limit).update(last_login=timezone.now())
        return response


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


class ProfileUpdateThrottle(ScopedRateThrottle):
    """Modification du profil limitée par compte (la lecture de /auth/me/ n'est pas concernée)."""

    def allow_request(self, request, view):
        if request.method != "PATCH":
            return True
        return super().allow_request(request, view)


class MeView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer
    http_method_names = ["get", "patch"]
    throttle_classes = [ProfileUpdateThrottle]
    throttle_scope = "profile_update"

    def get_object(self):
        return self.request.user


class ChangePasswordView(generics.GenericAPIView):
    serializer_class = ChangePasswordSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        user = request.user
        ip = lockout.request_ip(request)
        kind, remaining = lockout.status(user.email, ip)
        if kind:
            return _locked_response(kind, remaining)
        if not user.has_usable_password():
            # Compte créé avec Google : pas d'ancien mot de passe à vérifier (et aucun échec compté).
            return Response(
                {"code": "NO_PASSWORD", "detail": "Ton compte utilise Google. Pour définir un mot de passe, "
                 "utilise « Mot de passe oublié » depuis la page de connexion."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            if "old_password" in serializer.errors:
                kind, remaining = lockout.register_failure(user.email, reason="changement de mot de passe", ip=ip)
                if kind:
                    # Trop de mauvais « ancien mot de passe » depuis une session ouverte : elle a peut-être été
                    # volée. Tous les appareils sont déconnectés (le titulaire se reconnecte normalement).
                    logout_everywhere(user)
                    return _locked_response(kind, remaining)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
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
        # Au plus un code par minute et 6 par heure pour une même adresse (anti-bombardement de boîte mail) ;
        # la réponse reste identique dans tous les cas.
        if user and code_allowed("reset", user.email):
            _, raw_code = PasswordResetCode.issue_for(user, PasswordResetCode.PURPOSE_RESET)
            send_password_reset_code(user, raw_code)
        return Response({"detail": RESET_REQUEST_MESSAGE})


def _find_usable_code(email):
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if not user:
        return None, None
    code = PasswordResetCode.objects.filter(user=user, purpose=PasswordResetCode.PURPOSE_RESET, used_at__isnull=True).first()
    return user, code


class PasswordResetVerifyView(AuthThrottleMixin, generics.GenericAPIView):
    """Étape 2 (facultative côté app) : vérifie le code avant d'afficher le champ nouveau mot de passe."""

    serializer_class = PasswordResetVerifySerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        blocked = lockout.code_blocked("reset", email)
        if blocked:
            return _code_blocked_response(blocked)
        _, code = _find_usable_code(email)
        if not code or not code.check_code(serializer.validated_data["code"]):
            blocked = lockout.code_failure("reset", email)
            if blocked:
                return _code_blocked_response(blocked)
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
        blocked = lockout.code_blocked("reset", data["email"])
        if blocked:
            return _code_blocked_response(blocked)
        user, code = _find_usable_code(data["email"])
        if not code or not code.check_code(data["code"]):
            blocked = lockout.code_failure("reset", data["email"])
            if blocked:
                return _code_blocked_response(blocked)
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
            # Le titulaire a prouvé qu'il reçoit les emails du compte : blocage et verrouillage levés.
            lockout.unlock(user)
        lockout.code_success("reset", data["email"])
        send_password_changed_notice(user)
        return Response({"detail": "Mot de passe réinitialisé. Tu peux te connecter avec ton nouveau mot de passe."})
