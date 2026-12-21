from django.conf import settings
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

import re

from . import bunny
from .access import AccessContext
from .recommendations import recommend, record_play
from .models import Banner, Category, Episode, EpisodeView, Series
from .serializers import BannerSerializer, CategorySerializer, SeriesDetailSerializer, SeriesListSerializer
from .views_counter import issue_view_token, record_view

READY_EPISODES = Q(episodes__is_published=True, episodes__status=Episode.STATUS_READY)


class SeriesPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 50


class CategoryListView(generics.ListAPIView):
    serializer_class = CategorySerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = None

    def get_queryset(self):
        return Category.objects.filter(is_active=True)


class BannerListView(generics.ListAPIView):
    serializer_class = BannerSerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = None

    def get_queryset(self):
        return Banner.objects.visible().select_related("series").filter(
            Q(series__isnull=True) | Q(series__is_published=True)
        )


def _published_series():
    return (
        Series.objects.published()
        .annotate(episodes_count=Count("episodes", filter=READY_EPISODES, distinct=True))
        .filter(episodes_count__gt=0)
        .prefetch_related("categories")
    )


class HomeView(APIView):
    """Tout l'écran d'accueil en un seul appel : bannières, catégories et rangées de séries."""

    permission_classes = [permissions.AllowAny]
    SECTION_SIZE = 12

    def get(self, request):
        context = {"request": request}
        base = _published_series()
        sections = []

        newest = list(base.order_by("-created_at")[: self.SECTION_SIZE])
        if newest:
            sections.append({
                "key": "new",
                "title": "Nouveautés",
                "category_slug": None,
                "series": SeriesListSerializer(newest, many=True, context=context).data,
            })

        trending = list(base.filter(play_count__gt=0).order_by("-play_count", "-created_at")[: self.SECTION_SIZE])
        if len(trending) >= 3:
            sections.append({
                "key": "trending",
                "title": "Tendances",
                "category_slug": None,
                "series": SeriesListSerializer(trending, many=True, context=context).data,
            })

        categories = list(Category.objects.filter(is_active=True))
        for category in categories:
            items = list(base.filter(categories=category).order_by("-created_at")[: self.SECTION_SIZE])
            if items:
                sections.append({
                    "key": f"category-{category.slug}",
                    "title": category.name,
                    "category_slug": category.slug,
                    "series": SeriesListSerializer(items, many=True, context=context).data,
                })

        banners = Banner.objects.visible().select_related("series").filter(
            Q(series__isnull=True) | Q(series__is_published=True)
        )
        return Response({
            "banners": BannerSerializer(banners, many=True, context=context).data,
            "categories": CategorySerializer(categories, many=True).data,
            "sections": sections,
        })


SLUG_RE = re.compile(r"^[-a-z0-9_]{1,170}$")


def _slugs_param(request, name, limit=50):
    raw = request.query_params.get(name, "")
    slugs = [s.strip() for s in raw.split(",") if s.strip()]
    return [s for s in slugs if SLUG_RE.match(s)][:limit]


class RecommendationsView(APIView):
    """« Recommandé pour toi ».

    Paramètres facultatifs (historique local de l'app, utile pour les visiteurs) :
    ?watched=slug1,slug2&liked=slug3
    """

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        series = recommend(
            user=request.user,
            watched_slugs=_slugs_param(request, "watched"),
            liked_slugs=_slugs_param(request, "liked"),
        )
        return Response({"results": SeriesListSerializer(series, many=True, context={"request": request}).data})


class SeriesListView(generics.ListAPIView):
    """Liste des séries publiées. Filtres : ?category=<slug>&search=<texte>"""

    serializer_class = SeriesListSerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = SeriesPagination

    def get_queryset(self):
        qs = (
            Series.objects.published()
            .annotate(episodes_count=Count("episodes", filter=READY_EPISODES, distinct=True))
            .filter(episodes_count__gt=0)
            .prefetch_related("categories")
        )
        category = (self.request.query_params.get("category") or "")[:80]
        if category:
            qs = qs.filter(categories__slug=category, categories__is_active=True)
        search = " ".join((self.request.query_params.get("search") or "").split())[:100]
        if search:
            qs = qs.filter(Q(title__icontains=search) | Q(synopsis__icontains=search))
        return qs.distinct().order_by("-created_at")


class SeriesDetailView(generics.RetrieveAPIView):
    """Détail d'une série avec ses épisodes et le cadenas de chacun (is_locked)."""

    serializer_class = SeriesDetailSerializer
    permission_classes = [permissions.AllowAny]
    lookup_field = "slug"

    def get_queryset(self):
        return (
            Series.objects.published()
            .annotate(episodes_count=Count("episodes", filter=READY_EPISODES, distinct=True))
            .prefetch_related("categories")
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["access"] = AccessContext(self.request.user)
        return context


class EpisodePlayBurstThrottle(ScopedRateThrottle):
    scope_attr = "throttle_scope_burst"


# Outils de téléchargement connus : jamais de lien de lecture pour eux.
DOWNLOADER_AGENTS = re.compile(
    r"yt-dlp|youtube-dl|ffmpeg|\blavf|aria2|\bwget\b|\bcurl/|python-requests|python-urllib|httpie|"
    r"go-http-client|streamlink|n_m3u8dl|internet download manager|\bidman|jdownloader|\bvlc/",
    re.IGNORECASE,
)


class EpisodePlayView(APIView):
    """Renvoie l'adresse de lecture si l'utilisateur y a droit.

    - 401 + code LOGIN_REQUIRED : épisode payant, utilisateur non connecté → écran de connexion
    - 403 + code SUBSCRIPTION_REQUIRED : connecté mais sans abonnement actif → écran d'abonnement
    Protection anti-téléchargement : lien signé qui expire, limite de fréquence, outils de
    téléchargement refusés.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle, EpisodePlayBurstThrottle]
    throttle_scope = "episode_play"
    throttle_scope_burst = "episode_play_burst"

    def get(self, request, pk):
        if DOWNLOADER_AGENTS.search(request.META.get("HTTP_USER_AGENT", "") or ""):
            return Response({"code": "FORBIDDEN_CLIENT", "detail": "Lecture possible uniquement sur MelDrama."},
                            status=status.HTTP_403_FORBIDDEN)
        episode = get_object_or_404(
            Episode.objects.playable().select_related("series"), pk=pk, series__is_published=True
        )
        access = AccessContext(request.user)
        reason = access.denial_reason(episode)
        if reason:
            http_status = status.HTTP_401_UNAUTHORIZED if reason == "LOGIN_REQUIRED" else status.HTTP_403_FORBIDDEN
            return Response(
                {"code": reason, "series_slug": episode.series.slug, "episode_number": episode.number},
                status=http_status,
            )
        record_play(request.user, episode)
        if episode.bunny_video_id and bunny.cdn_hostname():
            # Vidéo Bunny Stream : lien signé qui expire (playlist + segments du même dossier).
            hls_url = bunny.playlist_url(episode.bunny_video_id)
        else:
            path = episode.hls_path.strip()
            # Une URL complète (https://...) est utilisée telle quelle : pratique pour les tests.
            hls_url = path if path.startswith(("https://", "http://")) else f"{settings.VIDEO_CDN_BASE_URL}/{path.lstrip('/')}"
        return Response(
            {
                "episode_id": episode.id,
                "series_slug": episode.series.slug,
                "number": episode.number,
                "duration_seconds": episode.duration_seconds,
                "hls_url": hls_url,
                # Durée de validité du lien (secondes) : le lecteur redemande un lien avant expiration.
                "expires_in": settings.BUNNY_PLAY_TTL if episode.bunny_video_id else None,
                # Jeton à renvoyer après quelques secondes de visionnage pour compter une vue.
                "view_token": issue_view_token(request, episode),
            }
        )


class EpisodeViewCountView(APIView):
    """Signale qu'un épisode a été réellement regardé. Les robots et les abus ne sont jamais comptés."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "episode_view"

    def post(self, request, pk):
        episode = get_object_or_404(Episode.objects.playable(), pk=pk, series__is_published=True)
        token = request.data.get("token")
        platform = str(request.data.get("platform") or EpisodeView.PLATFORM_WEB)[:10]
        try:
            watched = int(request.data.get("watched_seconds") or 0)
        except (TypeError, ValueError):
            watched = 0
        counted = record_view(request, episode, token, platform=platform, watched_seconds=watched) if isinstance(token, str) else False
        episode.refresh_from_db(fields=["view_count"])
        # Toujours 200 : on ne donne aucun indice sur la raison d'un refus.
        return Response({"counted": counted, "views": episode.view_count})
