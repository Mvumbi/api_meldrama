from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import serializers

from . import bunny
from .models import Banner, Category, Episode, Series


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "slug"]


NEW_SERIES_DAYS = 14


class SeriesListSerializer(serializers.ModelSerializer):
    categories = CategorySerializer(many=True, read_only=True)
    episodes_count = serializers.IntegerField(read_only=True)
    is_new = serializers.SerializerMethodField()

    class Meta:
        model = Series
        fields = ["id", "title", "slug", "cover_vertical", "cover_horizontal", "categories", "episodes_count", "is_new", "view_count"]

    def get_is_new(self, series):
        return series.created_at >= timezone.now() - timedelta(days=NEW_SERIES_DAYS)


def episode_thumbnail(episode, request=None):
    """Miniature de l'épisode : image envoyée à la main en priorité, sinon celle générée par Bunny."""
    if episode.thumbnail:
        url = episode.thumbnail.url
        return request.build_absolute_uri(url) if request else url
    if episode.bunny_video_id and bunny.cdn_hostname():
        return bunny.thumbnail_url(episode.bunny_video_id, episode.bunny_thumbnail)
    return None


class EpisodeSerializer(serializers.ModelSerializer):
    is_free = serializers.SerializerMethodField()
    is_locked = serializers.SerializerMethodField()
    thumbnail = serializers.SerializerMethodField()

    class Meta:
        model = Episode
        fields = ["id", "number", "title", "duration_seconds", "thumbnail", "is_free", "is_locked", "view_count"]

    def get_thumbnail(self, episode):
        return episode_thumbnail(episode, self.context.get("request"))

    def get_is_free(self, episode):
        return self.context["access"].is_free(episode)

    def get_is_locked(self, episode):
        return self.context["access"].is_locked(episode)


class SeriesDetailSerializer(SeriesListSerializer):
    RELATED_LIMIT = 12

    episodes = serializers.SerializerMethodField()
    related = serializers.SerializerMethodField()

    class Meta(SeriesListSerializer.Meta):
        fields = SeriesListSerializer.Meta.fields + ["synopsis", "episodes", "related"]

    def get_episodes(self, series):
        episodes = series.episodes.playable()
        return EpisodeSerializer(episodes, many=True, context=self.context).data

    def get_related(self, series):
        """Séries publiées qui partagent des catégories avec celle-ci.

        Classement : nombre de catégories en commun, puis popularité, puis nouveauté.
        """
        category_ids = list(series.categories.filter(is_active=True).values_list("id", flat=True))
        if not category_ids:
            return []
        related = (
            Series.objects.published()
            .with_ready_episodes()
            .filter(categories__in=category_ids)
            .exclude(pk=series.pk)
            .annotate(shared=Count("categories", filter=Q(categories__in=category_ids), distinct=True))
            .prefetch_related("categories")
            .distinct()
            .order_by("-shared", "-play_count", "-created_at")[: self.RELATED_LIMIT]
        )
        return SeriesListSerializer(related, many=True, context=self.context).data


class BannerSerializer(serializers.ModelSerializer):
    series_slug = serializers.SlugRelatedField(source="series", slug_field="slug", read_only=True)

    class Meta:
        model = Banner
        fields = ["id", "title", "subtitle", "image", "series_slug"]
