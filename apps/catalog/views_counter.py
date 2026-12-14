"""Comptage des vues réelles des épisodes.

Une vue n'est comptée que si toutes ces conditions sont réunies :

1. Ce n'est pas un robot : user-agent vide ou connu (moteurs de recherche, aperçus de liens,
   navigateurs automatisés, scripts curl/python…) → ignoré.
2. La lecture a vraiment été autorisée : le serveur remet un « jeton de vue » signé avec l'adresse
   de lecture. Sans ce jeton (appel direct à l'API), rien n'est compté.
3. La personne a regardé un minimum : le jeton n'est accepté qu'après VIEW_MIN_SECONDS
   (ou la moitié de l'épisode s'il est très court), et il expire après quelques heures.
4. Le jeton est lié au visiteur qui l'a reçu : impossible de le rejouer depuis ailleurs.
5. Une seule vue par personne, par épisode et par période (VIEW_DEDUP_HOURS, 24 h par défaut).
6. Limite de fréquence par adresse IP sur l'envoi des vues.

Aucune adresse IP n'est stockée : seulement une empreinte irréversible (HMAC).
"""

import hashlib
import hmac
import re
import time
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import Episode, EpisodeView, Series

TOKEN_SALT = "meldrama.episode-view"

BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|archiver|scrap|fetch|preview|monitor|checker|validator|"
    r"facebookexternalhit|facebot|whatsapp|telegram|twitterbot|linkedin|discord|skype|slack|"
    r"embedly|pinterest|vkshare|qwant|yandex|baidu|bingpreview|duckduck|applebot|petalbot|semrush|ahrefs|mj12|"
    r"headless|phantomjs|selenium|puppeteer|playwright|webdriver|lighthouse|pagespeed|gtmetrix|"
    r"python-requests|python-urllib|aiohttp|httpx|curl|wget|libwww|go-http-client|java/|okhttp/[0-2]\.|"
    r"node-fetch|axios/|postman|insomnia|scrapy|httpclient",
    re.IGNORECASE,
)


def is_bot(request) -> bool:
    ua = request.headers.get("User-Agent", "").strip()
    if len(ua) < 12:
        return True
    return bool(BOT_RE.search(ua))


def _client_ip(request):
    proxies = settings.REST_FRAMEWORK.get("NUM_PROXIES")
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if proxies and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-min(proxies, len(parts))]
    return request.META.get("REMOTE_ADDR", "")


def viewer_key(request) -> str:
    """Empreinte du visiteur : son compte s'il est connecté, sinon IP + navigateur (hachés)."""
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        raw = f"user:{user.pk}"
    else:
        raw = f"anon:{_client_ip(request)}:{request.headers.get('User-Agent', '')[:300]}"
    return hmac.new(settings.SECRET_KEY.encode(), raw.encode(), hashlib.sha256).hexdigest()[:64]


def issue_view_token(request, episode) -> str:
    """Remis avec l'adresse de lecture : seule preuve acceptée qu'une lecture a commencé."""
    return signing.dumps({"e": episode.pk, "v": viewer_key(request), "t": int(time.time())}, salt=TOKEN_SALT, compress=True)


def min_watch_seconds(episode) -> int:
    minimum = settings.VIEW_MIN_SECONDS
    if episode.duration_seconds:
        minimum = min(minimum, max(3, episode.duration_seconds // 2))
    return minimum


def record_view(request, episode, token, platform=EpisodeView.PLATFORM_WEB, watched_seconds=0):
    """Enregistre une vue si elle est légitime. Renvoie True si elle a été comptée."""
    if is_bot(request):
        return False
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=settings.VIEW_TOKEN_MAX_AGE)
    except (signing.BadSignature, signing.SignatureExpired, TypeError):
        return False
    if not isinstance(data, dict) or data.get("e") != episode.pk:
        return False
    viewer = viewer_key(request)
    if not hmac.compare_digest(str(data.get("v", "")), viewer):
        return False
    elapsed = time.time() - int(data.get("t", 0))
    if elapsed < min_watch_seconds(episode):
        return False

    # Une vue par personne et par épisode sur la période (verrou rapide + vérification en base).
    window = settings.VIEW_DEDUP_HOURS * 3600
    if not cache.add(f"episode-view:{episode.pk}:{viewer}", 1, timeout=window):
        return False
    since = timezone.now() - timedelta(seconds=window)
    with transaction.atomic():
        if EpisodeView.objects.filter(episode=episode, viewer=viewer, created_at__gte=since).exists():
            return False
        user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
        EpisodeView.objects.create(
            episode=episode,
            series_id=episode.series_id,
            user=user,
            viewer=viewer,
            platform=platform if platform in dict(EpisodeView.PLATFORM_CHOICES) else EpisodeView.PLATFORM_WEB,
            watched_seconds=max(0, min(int(watched_seconds or 0), 24 * 3600)),
        )
        Episode.objects.filter(pk=episode.pk).update(view_count=F("view_count") + 1)
        Series.objects.filter(pk=episode.series_id).update(view_count=F("view_count") + 1)
    return True
