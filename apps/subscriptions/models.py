from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

# Montant minimum accepté par GeniusPay
MIN_PAYMENT_AMOUNT = 200


class Plan(models.Model):
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    CODE_CHOICES = [(WEEKLY, "Hebdomadaire"), (MONTHLY, "Mensuel")]

    code = models.CharField("code", max_length=20, choices=CODE_CHOICES, unique=True)
    name = models.CharField("nom affiché", max_length=60)
    price = models.PositiveIntegerField("prix", validators=[MinValueValidator(MIN_PAYMENT_AMOUNT)])
    currency = models.CharField("devise", max_length=3, default="XAF")
    duration_days = models.PositiveSmallIntegerField("durée (jours)", validators=[MinValueValidator(1)])
    is_active = models.BooleanField("proposé à la vente", default=True)
    order = models.PositiveSmallIntegerField("ordre d'affichage", default=0)

    class Meta:
        verbose_name = "offre"
        verbose_name_plural = "offres"
        ordering = ["order", "duration_days"]

    def __str__(self):
        return f"{self.name} — {self.price} {self.currency}"


class SubscriptionQuerySet(models.QuerySet):
    def active(self, at=None):
        at = at or timezone.now()
        return self.filter(start_at__lte=at, end_at__gt=at)


class Subscription(models.Model):
    """Une période d'abonnement payée (ou offerte).

    Chaque paiement crée une nouvelle période. Un utilisateur est abonné
    tant qu'une période couvre l'instant présent : la coupure à l'heure
    exacte de fin est donc automatique.
    """

    SOURCE_PAYMENT = "payment"
    SOURCE_ADMIN = "admin"
    SOURCE_CHOICES = [(SOURCE_PAYMENT, "Paiement"), (SOURCE_ADMIN, "Offert par l'administration")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="subscriptions")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions", verbose_name="offre")
    start_at = models.DateTimeField("début")
    end_at = models.DateTimeField("fin")
    amount_paid = models.PositiveIntegerField("montant payé", default=0)
    source = models.CharField("origine", max_length=20, choices=SOURCE_CHOICES, default=SOURCE_PAYMENT)
    created_at = models.DateTimeField("créé le", auto_now_add=True)

    objects = SubscriptionQuerySet.as_manager()

    class Meta:
        verbose_name = "période d'abonnement"
        verbose_name_plural = "périodes d'abonnement"
        ordering = ["-end_at"]
        indexes = [models.Index(fields=["user", "end_at"])]

    def __str__(self):
        return f"{self.user} — {self.plan.name} jusqu'au {timezone.localtime(self.end_at):%d/%m/%Y %H:%M}"

    @property
    def is_current(self):
        now = timezone.now()
        return self.start_at <= now < self.end_at
