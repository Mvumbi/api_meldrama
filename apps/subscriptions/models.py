from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

# Montant minimum d'un abonnement (en francs CFA, et en francs congolais pour la RD Congo)
MIN_PAYMENT_AMOUNT = 200
MIN_PAYMENT_CDF = 500
# Devise de référence des montants en francs CFA. XAF et XOF ont exactement la même valeur
# (655,957 F pour 1 €) : le même montant est débité en XAF (Afrique centrale) ou en XOF (Afrique de l'Ouest),
# selon le pays du client. La RD Congo est débitée en CDF.
CHARGE_CURRENCY = "XOF"


class PricingSettings(models.Model):
    """Réglage unique : taux de change du dollar vers le franc CFA, fixé par l'administration.

    Les prix sont définis en dollars ; le montant débité en francs CFA est calculé avec ce taux
    puis arrondi (prix ronds et stables, qui ne bougent que lorsque l'administration change le taux).
    """

    STEP_CHOICES = [(5, "5 F"), (10, "10 F"), (25, "25 F"), (50, "50 F"), (100, "100 F")]

    usd_rate = models.DecimalField(
        "taux : 1 $ = … F CFA", max_digits=8, decimal_places=2, default=Decimal("610"),
        validators=[MinValueValidator(Decimal("100")), MaxValueValidator(Decimal("2000"))],
        help_text="Même valeur pour XAF et XOF. Exemple : 610.",
    )
    rounding_step = models.PositiveSmallIntegerField("arrondi des prix en F CFA", choices=STEP_CHOICES, default=50)
    # RD Congo : débit en francs congolais (Monerails n'accepte pas encore l'USD en RDC).
    CDF_STEP_CHOICES = [(10, "10 FC"), (50, "50 FC"), (100, "100 FC"), (500, "500 FC")]
    cdf_rate = models.DecimalField(
        "taux : 1 $ = … FC (RD Congo)", max_digits=10, decimal_places=2, default=Decimal("2300"),
        validators=[MinValueValidator(Decimal("500")), MaxValueValidator(Decimal("20000"))],
        help_text="Francs congolais pour 1 dollar. Exemple : 2300.",
    )
    cdf_rounding_step = models.PositiveSmallIntegerField("arrondi des prix en FC", choices=CDF_STEP_CHOICES, default=100)
    updated_at = models.DateTimeField("mis à jour le", auto_now=True)

    class Meta:
        verbose_name = "taux de change"
        verbose_name_plural = "taux de change"

    def __str__(self):
        return f"1 $ = {self.usd_rate} F CFA · {self.cdf_rate} FC"

    def save(self, *args, **kwargs):
        self.pk = 1  # une seule ligne
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Plan(models.Model):
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    YEARLY = "yearly"
    CODE_CHOICES = [(WEEKLY, "Hebdomadaire"), (MONTHLY, "Mensuel"), (YEARLY, "Annuel")]

    code = models.CharField("code", max_length=20, choices=CODE_CHOICES, unique=True)
    name = models.CharField("nom affiché", max_length=60)
    price_usd = models.DecimalField(
        "prix en dollars", max_digits=7, decimal_places=2, default=Decimal("0.99"),
        validators=[MinValueValidator(Decimal("0.10"))],
        help_text="Prix affiché aux clients. Le montant en F CFA est calculé avec le taux de change.",
    )
    # Montant débité, calculé automatiquement depuis le prix en dollars et le taux (voir pricing.py).
    price = models.PositiveIntegerField(
        "montant débité (F CFA)", validators=[MinValueValidator(MIN_PAYMENT_AMOUNT)], editable=False,
    )
    currency = models.CharField("devise débitée", max_length=3, default=CHARGE_CURRENCY, editable=False)
    duration_days = models.PositiveSmallIntegerField("durée (jours)", validators=[MinValueValidator(1)])
    is_active = models.BooleanField("proposé à la vente", default=True)
    order = models.PositiveSmallIntegerField("ordre d'affichage", default=0)

    class Meta:
        verbose_name = "offre"
        verbose_name_plural = "offres"
        ordering = ["order", "duration_days"]

    def __str__(self):
        return f"{self.name} — {self.price_usd} $ ({self.price} F CFA)"

    def save(self, *args, **kwargs):
        from .pricing import local_amount

        self.price = local_amount(self.price_usd)
        self.currency = CHARGE_CURRENCY
        super().save(*args, **kwargs)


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
