"""Politique de recommandation MelDrama.

Chaque série candidate reçoit un score, puis on garde les meilleures :

    score = 3 × affinité de catégories   (0 à 1 : ce que l'utilisateur regarde et aime)
          + 2 × popularité               (0 à 1 : lectures, comparées à la série la plus vue)
          + 1 × nouveauté                (1 si la série a moins de 14 jours)

Règles :
1. Affinité : chaque série commencée compte 2 points pour ses catégories, chaque série terminée 3,
   chaque favori 3. Plus une catégorie revient, plus ses séries remontent.
2. On ne recommande jamais une série déjà commencée ou terminée (elle est dans « Continuer à regarder »).
3. Sans historique (nouvel utilisateur ou visiteur), on recommande les séries populaires et récentes.
4. Les visiteurs envoient leur historique local (slugs) ; les utilisateurs connectés ont en plus
   leur historique enregistré sur le serveur.
5. Seules les séries publiées avec au moins un épisode prêt sont proposées.
"""

from collections import Counter
from datetime import timedelta

from django.db.models import F, Max
from django.utils import timezone

from .models import Series, WatchProgress

W_AFFINITY = 3.0
W_POPULARITY = 2.0
W_FRESHNESS = 1.0
NEW_DAYS = 14
CANDIDATE_POOL = 300


def _affinity(user, watched_slugs, liked_slugs):
    weights = Counter()
    seen_ids = set()

    def add(series_qs, weight):
        for series in series_qs.prefetch_related("categories"):
            seen_ids.add(series.id)
            for category in series.categories.all():
                weights[category.id] += weight

    if user is not None and user.is_authenticated:
        progress_qs = (
            WatchProgress.objects.filter(user=user)
            .select_related("series")
            .prefetch_related("series__categories")[:100]
        )
        for progress in progress_qs:
            seen_ids.add(progress.series_id)
            for category in progress.series.categories.all():
                weights[category.id] += 3 if progress.completed else 2
    if watched_slugs:
        add(Series.objects.filter(slug__in=watched_slugs), 2)
    if liked_slugs:
        liked = Series.objects.filter(slug__in=liked_slugs).prefetch_related("categories")
        for series in liked:
            for category in series.categories.all():
                weights[category.id] += 3
    return weights, seen_ids


def recommend(user=None, watched_slugs=(), liked_slugs=(), limit=12):
    weights, seen_ids = _affinity(user, list(watched_slugs), list(liked_slugs))

    candidates = list(
        Series.objects.published()
        .with_ready_episodes()
        .exclude(id__in=seen_ids)
        .prefetch_related("categories")
        .order_by("-play_count", "-created_at")[:CANDIDATE_POOL]
    )
    if not candidates:
        return []

    max_plays = max((s.play_count for s in candidates), default=0) or 1
    max_weight = max(weights.values(), default=0) or 1
    now = timezone.now()

    def score(series):
        categories = [c.id for c in series.categories.all()]
        affinity = max((weights.get(c, 0) for c in categories), default=0) / max_weight
        popularity = series.play_count / max_plays
        freshness = 1.0 if series.created_at >= now - timedelta(days=NEW_DAYS) else 0.0
        return W_AFFINITY * affinity + W_POPULARITY * popularity + W_FRESHNESS * freshness

    candidates.sort(key=lambda s: (score(s), s.created_at), reverse=True)
    return candidates[:limit]


def record_play(user, episode):
    """Appelé à chaque lecture autorisée : popularité + progression de l'utilisateur."""
    Series.objects.filter(pk=episode.series_id).update(play_count=F("play_count") + 1)
    if user is None or not user.is_authenticated:
        return
    last_number = (
        episode.series.episodes.playable().aggregate(m=Max("number"))["m"] or episode.number
    )
    progress, created = WatchProgress.objects.get_or_create(
        user=user, series_id=episode.series_id, defaults={"last_episode": episode.number}
    )
    if not created:
        progress.last_episode = episode.number
    progress.completed = progress.completed or episode.number >= last_number
    progress.save(update_fields=["last_episode", "completed", "updated_at"])

