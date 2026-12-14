from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify


class PlatformSettings(models.Model):
    """Réglages globaux (une seule ligne en base)."""

    free_episodes_count = models.PositiveSmallIntegerField(
        "épisodes gratuits par série",
        default=2,
        help_text="Les épisodes numérotés jusqu'à cette valeur sont visibles sans compte ni abonnement.",
    )

    class Meta:
        verbose_name = "réglages de la plateforme"
        verbose_name_plural = "réglages de la plateforme"

    def __str__(self):
        return "Réglages de la plateforme"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Category(models.Model):
    name = models.CharField("nom", max_length=80, unique=True)
    slug = models.SlugField(max_length=90, unique=True, blank=True)
    order = models.PositiveSmallIntegerField("ordre d'affichage", default=0)
    is_active = models.BooleanField("visible", default=True)

    class Meta:
        verbose_name = "catégorie"
        verbose_name_plural = "catégories"
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class SeriesQuerySet(models.QuerySet):
    def published(self):
        return self.filter(is_published=True)

    def with_ready_episodes(self):
        """Ajoute episodes_count (épisodes publiés et prêts) et ne garde que les séries qui en ont."""
        ready = Q(episodes__is_published=True, episodes__status="ready")
        return self.annotate(episodes_count=models.Count("episodes", filter=ready, distinct=True)).filter(
            episodes_count__gt=0
        )


class Series(models.Model):
    title = models.CharField("titre", max_length=150)
    slug = models.SlugField(max_length=170, unique=True, blank=True)
    synopsis = models.TextField("résumé", blank=True)
    cover_vertical = models.ImageField(
        "affiche (verticale)",
        upload_to="series/covers/",
        help_text="Format portrait 2:3, ex. 720 × 1080 px. Affichée dans les listes et les rangées.",
    )
    cover_horizontal = models.ImageField(
        "image de couverture (horizontale)",
        upload_to="series/banners/",
        blank=True,
        help_text="Format paysage 16:9, ex. 1280 × 720 px. Affichée en haut de la page de la série.",
    )
    categories = models.ManyToManyField(Category, related_name="series", blank=True, verbose_name="catégories")
    is_published = models.BooleanField("publiée", default=False)
    play_count = models.PositiveIntegerField(
        "lectures", default=0, db_index=True, editable=False,
        help_text="Nombre de lectures d'épisodes : sert au classement « Tendances » et aux recommandations.",
    )
    view_count = models.PositiveBigIntegerField(
        "vues", default=0, db_index=True, editable=False,
        help_text="Vues réelles (regardées quelques secondes, robots exclus, une par personne et par jour).",
    )
    created_at = models.DateTimeField("créée le", auto_now_add=True)
    updated_at = models.DateTimeField("modifiée le", auto_now=True)

    objects = SeriesQuerySet.as_manager()

    class Meta:
        verbose_name = "série"
        verbose_name_plural = "séries"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or "serie"
            slug, i = base, 2
            while Series.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, i = f"{base}-{i}", i + 1
            self.slug = slug
        super().save(*args, **kwargs)


class EpisodeQuerySet(models.QuerySet):
    def playable(self):
        """Épisodes visibles dans l'app : publiés et vidéo prête."""
        return self.filter(is_published=True, status=Episode.STATUS_READY)


class Episode(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_UPLOADING = "uploading"
    STATUS_ENCODING = "encoding"
    STATUS_READY = "ready"
    STATUS_ERROR = "error"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Brouillon"),
        (STATUS_UPLOADING, "Envoi en cours"),
        (STATUS_ENCODING, "En encodage"),
        (STATUS_READY, "Prêt"),
        (STATUS_ERROR, "Erreur d'encodage"),
    ]

    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name="episodes", verbose_name="série")
    number = models.PositiveSmallIntegerField("numéro")
    title = models.CharField("titre", max_length=150, blank=True)
    duration_seconds = models.PositiveIntegerField("durée (secondes)", default=0)
    thumbnail = models.ImageField("miniature", upload_to="episodes/thumbnails/", blank=True)
    hls_path = models.CharField(
        "chemin HLS",
        max_length=255,
        blank=True,
        help_text="Chemin du master.m3u8 sur le CDN, ex. series/12/episodes/34/hls/master.m3u8",
    )
    status = models.CharField("statut vidéo", max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    # Vidéo hébergée sur Bunny Stream (prioritaire sur hls_path quand elle est renseignée)
    bunny_video_id = models.CharField(
        "ID vidéo Bunny", max_length=64, blank=True, db_index=True,
        help_text="Renseigné automatiquement lors de l'envoi depuis le tableau de bord.",
    )
    bunny_thumbnail = models.CharField("miniature Bunny", max_length=120, blank=True, editable=False)
    encode_progress = models.PositiveSmallIntegerField("progression de l'encodage (%)", default=0, editable=False)
    source_filename = models.CharField("fichier envoyé", max_length=255, blank=True, editable=False)
    video_updated_at = models.DateTimeField("vidéo mise à jour le", null=True, blank=True, editable=False)
    is_published = models.BooleanField("publié", default=False)
    view_count = models.PositiveBigIntegerField("vues", default=0, editable=False)
    created_at = models.DateTimeField("créé le", auto_now_add=True)

    objects = EpisodeQuerySet.as_manager()

    class Meta:
        verbose_name = "épisode"
        verbose_name_plural = "épisodes"
        ordering = ["series", "number"]
        constraints = [models.UniqueConstraint(fields=["series", "number"], name="unique_episode_number_per_series")]

    def __str__(self):
        return f"{self.series.title} — épisode {self.number}"


class BannerQuerySet(models.QuerySet):
    def visible(self, at=None):
        at = at or timezone.now()
        return self.filter(is_active=True).filter(
            Q(starts_at__isnull=True) | Q(starts_at__lte=at),
            Q(ends_at__isnull=True) | Q(ends_at__gt=at),
        )


class Banner(models.Model):
    title = models.CharField("titre", max_length=120)
    subtitle = models.CharField("sous-titre", max_length=200, blank=True)
    image = models.ImageField("image", upload_to="banners/")
    series = models.ForeignKey(
        Series, on_delete=models.SET_NULL, null=True, blank=True, related_name="banners",
        verbose_name="série liée", help_text="Un clic sur la bannière ouvre cette série.",
    )
    order = models.PositiveSmallIntegerField("ordre d'affichage", default=0)
    is_active = models.BooleanField("active", default=True)
    starts_at = models.DateTimeField("début d'affichage", null=True, blank=True)
    ends_at = models.DateTimeField("fin d'affichage", null=True, blank=True)

    objects = BannerQuerySet.as_manager()

    class Meta:
        verbose_name = "bannière"
        verbose_name_plural = "bannières"
        ordering = ["order", "-id"]

    def __str__(self):
        return self.title


class WatchProgress(models.Model):
    """Dernier épisode lu par un utilisateur connecté, pour chaque série (base des recommandations)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="watch_progress")
    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name="watch_progress")
    last_episode = models.PositiveSmallIntegerField("dernier épisode lu", default=1)
    completed = models.BooleanField("série terminée", default=False)
    updated_at = models.DateTimeField("mis à jour le", auto_now=True)

    class Meta:
        verbose_name = "progression de visionnage"
        verbose_name_plural = "progressions de visionnage"
        ordering = ["-updated_at"]
        constraints = [models.UniqueConstraint(fields=["user", "series"], name="unique_progress_per_series")]

    def __str__(self):
        return f"{self.user} — {self.series} (ép. {self.last_episode})"


class EpisodeView(models.Model):
    """Une vue réelle d'un épisode : regardé assez longtemps, par un humain, comptée une fois par jour.

    Aucune adresse IP n'est stockée : le visiteur est identifié par une empreinte irréversible.
    """

    PLATFORM_WEB = "web"
    PLATFORM_APP = "app"
    PLATFORM_CHOICES = [(PLATFORM_WEB, "Site web"), (PLATFORM_APP, "Application")]

    episode = models.ForeignKey(Episode, on_delete=models.CASCADE, related_name="views", verbose_name="épisode")
    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name="views", verbose_name="série")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="episode_views", verbose_name="utilisateur",
    )
    viewer = models.CharField("empreinte visiteur", max_length=64, db_index=True)
    platform = models.CharField("plateforme", max_length=10, choices=PLATFORM_CHOICES, default=PLATFORM_WEB)
    watched_seconds = models.PositiveIntegerField("secondes regardées", default=0)
    created_at = models.DateTimeField("le", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "vue"
        verbose_name_plural = "vues"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["episode", "viewer", "-created_at"])]

    def __str__(self):
        return f"{self.series} · ép. {self.episode.number}"
