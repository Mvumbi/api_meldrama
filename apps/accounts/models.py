import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.utils import timezone

from .managers import UserManager


class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField("adresse email", unique=True)
    full_name = models.CharField("nom complet", max_length=150, blank=True)
    phone = models.CharField(
        "téléphone",
        max_length=20,
        blank=True,
        help_text="Format international, ex. +242061234567. Utilisé pour le paiement Mobile Money.",
    )
    is_active = models.BooleanField("actif", default=True)
    is_staff = models.BooleanField("accès à l'administration", default=False)
    date_joined = models.DateTimeField("date d'inscription", default=timezone.now)
    # Adresse confirmée par un code envoyé par email. Sans confirmation : aucun jeton, compte supprimé après 48 h.
    email_verified_at = models.DateTimeField("email vérifié le", null=True, blank=True)

    # Protection contre la force brute (voir lockout.py) : 5 échecs → 30 min de blocage ;
    # un 2e blocage d'affilée verrouille le compte jusqu'au déblocage (admin ou code « mot de passe oublié »).
    failed_login_attempts = models.PositiveSmallIntegerField("échecs de connexion", default=0)
    login_locked_until = models.DateTimeField("bloqué jusqu'au", null=True, blank=True)
    lockout_count = models.PositiveSmallIntegerField("blocages d'affilée", default=0)
    locked_at = models.DateTimeField("compte verrouillé le", null=True, blank=True, db_index=True)
    lock_reason = models.CharField("motif du verrouillage", max_length=200, blank=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        verbose_name = "utilisateur"
        verbose_name_plural = "utilisateurs"
        ordering = ["-date_joined"]

    def __str__(self):
        return self.email

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    @property
    def email_verified(self):
        return self.email_verified_at is not None

    @property
    def is_locked(self):
        """Compte verrouillé (déblocage par un admin ou par le code « mot de passe oublié »)."""
        return self.locked_at is not None

    @property
    def lock_seconds_remaining(self):
        if not self.login_locked_until:
            return 0
        return max(0, int((self.login_locked_until - timezone.now()).total_seconds()))


class PasswordResetCode(models.Model):
    """Code à 6 chiffres envoyé par email (mot de passe oublié ou confirmation de l'adresse).

    Seule une empreinte (hash) est stockée.
    """

    PURPOSE_RESET = "reset"
    PURPOSE_VERIFY = "verify"
    PURPOSE_CHOICES = [(PURPOSE_RESET, "Mot de passe oublié"), (PURPOSE_VERIFY, "Confirmation de l'email")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="password_reset_codes")
    purpose = models.CharField("usage", max_length=10, choices=PURPOSE_CHOICES, default=PURPOSE_RESET, db_index=True)
    code_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "code de réinitialisation"
        verbose_name_plural = "codes de réinitialisation"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Code pour {self.user} ({self.created_at:%d/%m/%Y %H:%M})"

    @classmethod
    def issue_for(cls, user, purpose=PURPOSE_RESET):
        """Invalide les anciens codes du même usage et en crée un nouveau. Retourne (objet, code en clair)."""
        now = timezone.now()
        cls.objects.filter(user=user, purpose=purpose, used_at__isnull=True).update(used_at=now)
        raw_code = f"{secrets.randbelow(1_000_000):06d}"
        ttl = settings.EMAIL_VERIFICATION_CODE_TTL_MINUTES if purpose == cls.PURPOSE_VERIFY else settings.PASSWORD_RESET_CODE_TTL_MINUTES
        obj = cls.objects.create(
            user=user,
            purpose=purpose,
            code_hash=make_password(raw_code),
            expires_at=now + timedelta(minutes=ttl),
        )
        return obj, raw_code

    @property
    def is_usable(self):
        return (
            self.used_at is None
            and self.expires_at > timezone.now()
            and self.attempts < settings.PASSWORD_RESET_MAX_ATTEMPTS
        )

    def check_code(self, raw_code):
        """Vérifie le code et compte la tentative en cas d'échec."""
        if not self.is_usable:
            return False
        if check_password(raw_code, self.code_hash):
            return True
        self.attempts += 1
        self.save(update_fields=["attempts"])
        return False

    def mark_used(self):
        self.used_at = timezone.now()
        self.save(update_fields=["used_at"])


class SocialAccount(models.Model):
    """Compte externe (Google…) relié à un utilisateur MelDrama.

    L'identifiant [uid] est celui que le fournisseur garantit stable (« sub » chez Google) :
    c'est lui, et non l'email, qui retrouve le compte aux connexions suivantes.
    """

    PROVIDER_GOOGLE = "google"
    PROVIDER_CHOICES = [(PROVIDER_GOOGLE, "Google")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="social_accounts")
    provider = models.CharField("fournisseur", max_length=20, choices=PROVIDER_CHOICES)
    uid = models.CharField("identifiant chez le fournisseur", max_length=255)
    email = models.EmailField("email chez le fournisseur", blank=True)
    created_at = models.DateTimeField("relié le", auto_now_add=True)
    last_login_at = models.DateTimeField("dernière connexion", null=True, blank=True)

    class Meta:
        verbose_name = "compte relié"
        verbose_name_plural = "comptes reliés"
        constraints = [models.UniqueConstraint(fields=["provider", "uid"], name="unique_social_account")]

    def __str__(self):
        return f"{self.get_provider_display()} · {self.email or self.uid}"
