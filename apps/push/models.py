from django.conf import settings
from django.db import models


class PushSubscription(models.Model):
    """Navigateur abonné aux notifications (Web Push). Aucune donnée personnelle obligatoire."""

    endpoint = models.URLField("adresse du service push", max_length=600, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="push_subscriptions",
    )
    user_agent = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    failures = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    last_success_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "abonnement push"
        verbose_name_plural = "abonnements push"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Push #{self.pk}"

    def as_webpush_info(self):
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


class SeriesBroadcast(models.Model):
    """Annonce d'une nouvelle série : envoyée une seule fois, même si la série est republiée."""

    STATUS_PENDING = "pending"  # demandée, en attente d'un épisode visible
    STATUS_SENDING = "sending"
    STATUS_SENT = "sent"
    STATUS_CHOICES = [(STATUS_PENDING, "En attente"), (STATUS_SENDING, "Envoi en cours"), (STATUS_SENT, "Envoyée")]

    series = models.OneToOneField("catalog.Series", on_delete=models.CASCADE, related_name="push_broadcast")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    requested_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "annonce de série"
        verbose_name_plural = "annonces de séries"

    def __str__(self):
        return f"Annonce « {self.series} » ({self.get_status_display()})"
