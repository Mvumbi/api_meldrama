from django.conf import settings
from django.db import models

from .permissions_catalog import ALL_CODES, clean_codes


class Role(models.Model):
    """Rôle de l'équipe (ex. Comptable, Gestionnaire de contenu) avec ses permissions."""

    name = models.CharField("nom", max_length=60, unique=True)
    description = models.CharField("description", max_length=255, blank=True)
    permissions = models.JSONField("permissions", default=list, blank=True)
    is_system = models.BooleanField(
        "rôle système", default=False,
        help_text="Rôle créé par MelDrama : il ne peut pas être supprimé.",
    )
    created_at = models.DateTimeField("créé le", auto_now_add=True)
    updated_at = models.DateTimeField("modifié le", auto_now=True)

    class Meta:
        verbose_name = "rôle"
        verbose_name_plural = "rôles"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.permissions = clean_codes(self.permissions)
        super().save(*args, **kwargs)

    @property
    def permission_set(self) -> frozenset:
        return frozenset(self.permissions or []) & ALL_CODES


class StaffMember(models.Model):
    """Membre de l'équipe : un compte utilisateur + un rôle."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="staff_profile", verbose_name="compte",
    )
    role = models.ForeignKey(Role, on_delete=models.PROTECT, related_name="members", verbose_name="rôle")
    is_active = models.BooleanField("accès actif", default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        verbose_name="ajouté par",
    )
    created_at = models.DateTimeField("ajouté le", auto_now_add=True)
    updated_at = models.DateTimeField("modifié le", auto_now=True)

    class Meta:
        verbose_name = "membre de l'équipe"
        verbose_name_plural = "équipe"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} — {self.role}"


class AdminActionLog(models.Model):
    """Journal de toutes les actions sensibles faites depuis le tableau de bord."""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        verbose_name="auteur",
    )
    action = models.CharField("action", max_length=60, db_index=True)
    target_type = models.CharField("type de cible", max_length=40, blank=True)
    target_id = models.CharField("identifiant de la cible", max_length=64, blank=True)
    target_repr = models.CharField("cible", max_length=200, blank=True)
    details = models.JSONField("détails", default=dict, blank=True)
    ip_address = models.GenericIPAddressField("adresse IP", null=True, blank=True)
    created_at = models.DateTimeField("le", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "action de l'équipe"
        verbose_name_plural = "journal des actions"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.created_at:%d/%m/%Y %H:%M} — {self.action} — {self.target_repr}"


class Visit(models.Model):
    """Visite d'un visiteur (site ou application) : une ligne par visiteur, par jour et par plateforme.

    Aucune adresse IP n'est stockée : le visiteur est identifié par une empreinte irréversible (HMAC).
    """

    PLATFORM_WEB = "web"
    PLATFORM_APP = "app"
    PLATFORM_CHOICES = [(PLATFORM_WEB, "Site web"), (PLATFORM_APP, "Application")]

    DEVICE_CHOICES = [
        ("mobile", "Mobile"), ("tablet", "Tablette"), ("desktop", "Ordinateur"), ("other", "Autre"),
    ]

    visitor = models.CharField("empreinte visiteur", max_length=64)
    day = models.DateField("jour", db_index=True)
    platform = models.CharField("plateforme", max_length=10, choices=PLATFORM_CHOICES, default=PLATFORM_WEB)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="visits",
        verbose_name="utilisateur",
    )
    pageviews = models.PositiveIntegerField("pages vues", default=1)
    country_code = models.CharField("pays (code)", max_length=2, blank=True, db_index=True)
    region = models.CharField("région", max_length=100, blank=True)
    city = models.CharField("ville", max_length=100, blank=True)
    device_type = models.CharField("appareil", max_length=10, choices=DEVICE_CHOICES, default="other")
    os = models.CharField("système", max_length=30, blank=True)
    browser = models.CharField("navigateur", max_length=30, blank=True)
    referrer = models.CharField("provenance (site)", max_length=120, blank=True)
    landing_path = models.CharField("page d'arrivée", max_length=200, blank=True)
    first_seen = models.DateTimeField("première visite", auto_now_add=True)
    last_seen = models.DateTimeField("dernière visite", auto_now=True)

    class Meta:
        verbose_name = "visite"
        verbose_name_plural = "visites"
        ordering = ["-day", "-last_seen"]
        constraints = [
            models.UniqueConstraint(fields=["visitor", "day", "platform"], name="unique_visit_per_day"),
        ]
        indexes = [
            models.Index(fields=["day", "platform"]),
            models.Index(fields=["day", "country_code"]),
        ]

    def __str__(self):
        return f"{self.day} — {self.country_code or '??'} {self.city} — {self.get_device_type_display()}"


class NotificationState(models.Model):
    """Dernière fois qu'un membre de l'équipe a ouvert ses notifications (le reste est calculé)."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="admin_notification_state",
        verbose_name="compte",
    )
    seen_at = models.DateTimeField("notifications lues jusqu'au", null=True, blank=True)
    # Notifications ouvertes une à une après seen_at (identifiants, les plus récents en dernier).
    read_ids = models.JSONField("notifications lues", default=list, blank=True)

    class Meta:
        verbose_name = "état des notifications"
        verbose_name_plural = "états des notifications"

    def __str__(self):
        return f"{self.user} — {self.seen_at or 'jamais'}"
