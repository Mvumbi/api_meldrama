"""Paiements MelDrama : pays, opérateurs, transactions et journal complet de tout ce qui se passe."""

import uuid

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models


class Country(models.Model):
    """Pays proposé au moment du paiement. Hors de cette liste, seule la carte bancaire est proposée."""

    GATEWAY_PAWAPAY = "pawapay"
    GATEWAY_PAIEMENTPRO = "paiementpro"
    GATEWAY_WAVE = "wave"
    GATEWAY_PAL = "pal"
    GATEWAY_PAYSTACK = "paystack"
    GATEWAY_CINETPAY = "cinetpay"
    GATEWAY_STRIPE = "stripe"
    GATEWAY_CHOICES = [
        (GATEWAY_PAWAPAY, "PawaPay"),
        (GATEWAY_PAIEMENTPRO, "PaiementPro"),
        (GATEWAY_WAVE, "Wave"),
        (GATEWAY_PAL, "PAL"),
        (GATEWAY_PAYSTACK, "Paystack"),
        (GATEWAY_CINETPAY, "CinetPay"),
        (GATEWAY_STRIPE, "Stripe"),
    ]

    code = models.CharField(
        "code ISO", max_length=2, unique=True, validators=[RegexValidator(r"^[A-Z]{2}$", "Deux lettres majuscules.")]
    )
    name = models.CharField("nom", max_length=80)
    dial_code = models.CharField("indicatif", max_length=5, validators=[RegexValidator(r"^\+\d{1,4}$")])
    currency = models.CharField("devise locale", max_length=3)
    phone_digits = models.PositiveSmallIntegerField(
        "chiffres après l'indicatif", default=9, help_text="Longueur du numéro national, sans l'indicatif ni le 0 initial."
    )
    mobile_money_enabled = models.BooleanField("Mobile Money actif", default=True)
    mobile_money_gateway = models.CharField(
        "passerelle Mobile Money", max_length=20, choices=GATEWAY_CHOICES, default=GATEWAY_PAWAPAY
    )
    card_enabled = models.BooleanField("carte bancaire active", default=True)
    is_active = models.BooleanField("affiché dans l'app", default=True)
    order = models.PositiveSmallIntegerField("ordre", default=100)

    class Meta:
        verbose_name = "pays"
        verbose_name_plural = "pays"
        ordering = ["order", "name"]

    def __str__(self):
        return f"{self.name} ({self.dial_code})"

    @property
    def flag(self):
        """Drapeau emoji calculé à partir du code ISO."""
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in self.code.upper())


def operator_logo_path(instance, filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    return f"operators/{instance.country.code.lower()}-{instance.code.lower()}.{ext}"


class Operator(models.Model):
    """Opérateur Mobile Money d'un pays, avec ses préfixes de numéros et son logo."""

    country = models.ForeignKey(Country, on_delete=models.CASCADE, related_name="operators", verbose_name="pays")
    code = models.SlugField("code", max_length=30, help_text="Identifiant interne, ex. mtn, airtel, orange.")
    name = models.CharField("nom affiché", max_length=60)
    provider_code = models.CharField(
        "code opérateur (ancien)",
        max_length=40,
        blank=True,
        help_text="Inutilisé : avec Monerails, le client choisit son opérateur sur la page de paiement.",
    )
    prefixes = models.CharField(
        "préfixes",
        max_length=200,
        blank=True,
        help_text="Débuts de numéro après l'indicatif, séparés par des virgules (ex. 06 ou 81,82,83). "
        "Vide : tous les numéros du pays sont acceptés pour cet opérateur.",
    )
    gateway = models.CharField(
        "passerelle", max_length=20, choices=Country.GATEWAY_CHOICES, blank=True,
        help_text="Vide : la passerelle Mobile Money du pays.",
    )
    logo = models.ImageField("logo", upload_to=operator_logo_path, blank=True)
    color = models.CharField(
        "couleur", max_length=7, default="#E0262B", validators=[RegexValidator(r"^#[0-9A-Fa-f]{6}$")],
        help_text="Couleur utilisée si aucun logo n'est chargé.",
    )
    is_active = models.BooleanField("actif", default=True)
    order = models.PositiveSmallIntegerField("ordre", default=100)

    class Meta:
        verbose_name = "opérateur"
        verbose_name_plural = "opérateurs"
        ordering = ["country", "order", "name"]
        constraints = [models.UniqueConstraint(fields=["country", "code"], name="unique_operator_per_country")]

    def __str__(self):
        return f"{self.name} — {self.country.name}"

    @property
    def prefix_list(self):
        return [p.strip() for p in self.prefixes.split(",") if p.strip().isdigit()]


# Devises enregistrées en centimes dans Transaction.amount / fees / net_amount (cartes en dollars).
CENT_CURRENCIES = {"USD"}


def major_amount(value, currency):
    """Montant enregistré → montant réel à afficher (0,82 pour 82 centimes de dollar)."""
    if value is None:
        return None
    if currency in CENT_CURRENCIES:
        return round(value / 100, 2)
    return value


class Transaction(models.Model):
    """Une tentative de paiement d'abonnement, du clic sur « Payer » jusqu'à l'activation."""

    METHOD_MOBILE_MONEY = "mobile_money"
    METHOD_CARD = "card"
    # Page de paiement du partenaire Chariow : le client y choisit lui-même Mobile Money ou carte.
    METHOD_PARTNER = "partner"
    METHOD_CHOICES = [
        (METHOD_MOBILE_MONEY, "Mobile Money"), (METHOD_CARD, "Carte bancaire"), (METHOD_PARTNER, "Paiement Chariow"),
    ]

    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_EXPIRED = "expired"
    STATUS_REFUNDED = "refunded"
    STATUS_CHOICES = [
        (STATUS_PENDING, "En attente"),
        (STATUS_PROCESSING, "En traitement"),
        (STATUS_COMPLETED, "Réussi"),
        (STATUS_FAILED, "Échoué"),
        (STATUS_CANCELLED, "Annulé"),
        (STATUS_EXPIRED, "Expiré"),
        (STATUS_REFUNDED, "Remboursé"),
    ]
    OPEN_STATUSES = {STATUS_PENDING, STATUS_PROCESSING}
    FINAL_STATUSES = {STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_REFUNDED}

    public_id = models.UUIDField("identifiant", default=uuid.uuid4, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="transactions", verbose_name="utilisateur"
    )
    plan = models.ForeignKey(
        "subscriptions.Plan", on_delete=models.PROTECT, related_name="transactions", verbose_name="offre"
    )
    series = models.ForeignKey(
        "catalog.Series", on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions",
        verbose_name="série d'origine", help_text="Série depuis laquelle l'utilisateur s'est abonné.",
    )
    method = models.CharField("moyen", max_length=20, choices=METHOD_CHOICES)
    country = models.ForeignKey(
        Country, on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions", verbose_name="pays"
    )
    country_code = models.CharField("code pays déclaré", max_length=2, blank=True)
    operator = models.ForeignKey(
        Operator, on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions", verbose_name="opérateur"
    )
    phone = models.CharField("téléphone", max_length=20, blank=True)
    gateway = models.CharField("passerelle demandée", max_length=20, blank=True)
    provider_gateway = models.CharField("passerelle utilisée", max_length=30, blank=True)

    amount = models.PositiveIntegerField("montant")  # unités entières ; centimes pour USD (carte)
    currency = models.CharField("devise", max_length=3, default="XAF")
    # Prix affiché au client et taux utilisé au moment du paiement (preuve du calcul du montant).
    amount_usd = models.DecimalField("prix en dollars", max_digits=7, decimal_places=2, null=True, blank=True)
    usd_rate = models.DecimalField("taux appliqué (1 $ = … F)", max_digits=8, decimal_places=2, null=True, blank=True)
    fees = models.PositiveIntegerField("frais", null=True, blank=True)
    net_amount = models.PositiveIntegerField("net encaissé", null=True, blank=True)
    amount_received = models.PositiveIntegerField("montant confirmé", null=True, blank=True)

    status = models.CharField("statut", max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    reference = models.CharField("référence du prestataire", max_length=64, blank=True, db_index=True)
    provider_status = models.CharField("statut chez le prestataire", max_length=30, blank=True)
    environment = models.CharField("environnement", max_length=10, blank=True)
    checkout_url = models.URLField("page de paiement", max_length=500, blank=True)
    failure_reason = models.CharField("motif d'échec", max_length=255, blank=True)
    client_reference = models.CharField("clé anti-doublon (app)", max_length=64, blank=True, db_index=True)

    subscription = models.OneToOneField(
        "subscriptions.Subscription", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="transaction", verbose_name="période d'abonnement",
    )
    ip_address = models.GenericIPAddressField("adresse IP", null=True, blank=True)
    user_agent = models.CharField("appareil", max_length=255, blank=True)

    created_at = models.DateTimeField("créée le", auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField("mise à jour", auto_now=True)
    completed_at = models.DateTimeField("payée le", null=True, blank=True, db_index=True)
    last_checked_at = models.DateTimeField("dernière vérification", null=True, blank=True)

    class Meta:
        verbose_name = "transaction"
        verbose_name_plural = "transactions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["status", "-created_at"]),
        ]
        constraints = [
            # Un paiement du prestataire ne peut correspondre qu'à une seule transaction MelDrama
            # (aucun accès Premium ouvert deux fois avec le même paiement).
            models.UniqueConstraint(
                fields=["gateway", "reference"], condition=~models.Q(reference=""), name="unique_provider_payment",
            ),
        ]

    def __str__(self):
        return f"{self.reference or self.public_id} — {major_amount(self.amount, self.currency)} {self.currency} ({self.get_status_display()})"

    @property
    def is_final(self):
        return self.status in self.FINAL_STATUSES

    @property
    def masked_phone(self):
        if len(self.phone) < 6:
            return self.phone
        return f"{self.phone[:5]}•••{self.phone[-2:]}"


class TransactionEvent(models.Model):
    """Historique horodaté d'une transaction : chaque étape est tracée."""

    CREATED = "created"
    SENT = "sent"
    PROVIDER_ERROR = "provider_error"
    STATUS_CHANGED = "status_changed"
    CHECKED = "checked"
    WEBHOOK = "webhook"
    SUBSCRIPTION_GRANTED = "subscription_granted"
    SUBSCRIPTION_REVOKED = "subscription_revoked"
    AMOUNT_MISMATCH = "amount_mismatch"
    VERIFICATION_FAILED = "verification_failed"
    EXPIRED = "expired"
    TYPE_CHOICES = [
        (CREATED, "Créée"),
        (SENT, "Envoyée au prestataire"),
        (PROVIDER_ERROR, "Erreur du prestataire"),
        (STATUS_CHANGED, "Changement de statut"),
        (CHECKED, "Vérifiée auprès du prestataire"),
        (WEBHOOK, "Notification reçue"),
        (SUBSCRIPTION_GRANTED, "Abonnement activé"),
        (SUBSCRIPTION_REVOKED, "Abonnement retiré"),
        (AMOUNT_MISMATCH, "Montant incorrect"),
        (VERIFICATION_FAILED, "Vérification refusée"),
        (EXPIRED, "Expirée"),
    ]

    transaction = models.ForeignKey(Transaction, on_delete=models.CASCADE, related_name="events")
    type = models.CharField("type", max_length=30, choices=TYPE_CHOICES)
    message = models.CharField("détail", max_length=255, blank=True)
    data = models.JSONField("données", default=dict, blank=True)
    created_at = models.DateTimeField("le", auto_now_add=True)

    class Meta:
        verbose_name = "événement de transaction"
        verbose_name_plural = "événements de transaction"
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.get_type_display()} — {self.created_at:%d/%m/%Y %H:%M:%S}"


class ProviderCall(models.Model):
    """Chaque appel à l'API d'un prestataire de paiement (Chariow, MaishaPay), sans jamais stocker les clés."""

    transaction = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name="provider_calls"
    )
    method = models.CharField("méthode", max_length=8)
    endpoint = models.CharField("adresse", max_length=200)
    status_code = models.PositiveSmallIntegerField("code HTTP", null=True, blank=True)
    success = models.BooleanField("réussi", default=False)
    duration_ms = models.PositiveIntegerField("durée (ms)", default=0)
    request_body = models.JSONField("requête", default=dict, blank=True)
    response_body = models.JSONField("réponse", default=dict, blank=True)
    error = models.CharField("erreur", max_length=255, blank=True)
    created_at = models.DateTimeField("le", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "appel au prestataire"
        verbose_name_plural = "appels au prestataire"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.method} {self.endpoint} → {self.status_code or 'erreur'}"


class WebhookEvent(models.Model):
    """Notifications valides reçues des prestataires (Chariow), et anciennes notifications (historique)."""

    STATUS_RECEIVED = "received"
    STATUS_PROCESSED = "processed"
    STATUS_IGNORED = "ignored"
    STATUS_REJECTED = "rejected"
    STATUS_ERROR = "error"
    STATUS_CHOICES = [
        (STATUS_RECEIVED, "Reçue"),
        (STATUS_PROCESSED, "Traitée"),
        (STATUS_IGNORED, "Ignorée"),
        (STATUS_REJECTED, "Refusée (signature)"),
        (STATUS_ERROR, "Erreur de traitement"),
    ]

    event_id = models.CharField("identifiant", max_length=120, null=True, blank=True, unique=True)
    event_type = models.CharField("événement", max_length=50, blank=True)
    environment = models.CharField("environnement", max_length=10, blank=True)
    reference = models.CharField("référence", max_length=64, blank=True, db_index=True)
    transaction = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name="webhooks"
    )
    signature_valid = models.BooleanField("signature valide", default=False)
    status = models.CharField("statut", max_length=20, choices=STATUS_CHOICES, default=STATUS_RECEIVED)
    payload = models.JSONField("contenu", default=dict, blank=True)
    headers = models.JSONField("en-têtes", default=dict, blank=True)
    ip_address = models.GenericIPAddressField("adresse IP", null=True, blank=True)
    error = models.CharField("erreur", max_length=255, blank=True)
    received_at = models.DateTimeField("reçue le", auto_now_add=True, db_index=True)
    processed_at = models.DateTimeField("traitée le", null=True, blank=True)

    class Meta:
        verbose_name = "notification de paiement"
        verbose_name_plural = "notifications de paiement"
        ordering = ["-received_at"]

    def __str__(self):
        return f"{self.event_type or 'inconnu'} — {self.get_status_display()}"


class RevenueReport(Transaction):
    """Vue « Revenus » de l'admin (aucune table : basée sur les transactions)."""

    class Meta:
        proxy = True
        verbose_name = "revenus"
        verbose_name_plural = "revenus"
