"""Envoi des notifications Web Push (nouvelle série publiée).

- Clés VAPID dans le .env (commande generate_vapid_keys) : la clé privée ne quitte jamais le serveur.
- Une série n'est annoncée qu'UNE fois (SeriesBroadcast), après confirmation dans le tableau de bord,
  et seulement quand elle est réellement visible (au moins un épisode publié et prêt).
- L'envoi se fait dans un fil séparé : le tableau de bord répond tout de suite.
- Les abonnements expirés (navigateur désinstallé, permission retirée) sont désactivés automatiquement.
"""

import json
import logging
import threading

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from .models import PushSubscription, SeriesBroadcast

logger = logging.getLogger("apps.push")

MAX_FAILURES = 3


def is_configured() -> bool:
    return bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY)


def _site_url() -> str:
    return settings.PUSH_SITE_URL.rstrip("/")


def send_one(sub: PushSubscription, payload: dict) -> bool:
    """Envoie une notification à un navigateur. Vrai si elle a été acceptée par le service push."""
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info=sub.as_webpush_info(),
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_claims={"sub": settings.VAPID_SUBJECT},
            ttl=24 * 3600,
            timeout=10,
        )
    except WebPushException as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if code in (404, 410):  # abonnement expiré ou retiré : on ne réessaiera plus
            PushSubscription.objects.filter(pk=sub.pk).update(is_active=False)
        else:
            failures = sub.failures + 1
            PushSubscription.objects.filter(pk=sub.pk).update(failures=failures, is_active=failures < MAX_FAILURES)
            logger.warning("Push refusé (HTTP %s) pour l'abonnement %s", code, sub.pk)
        return False
    except Exception as exc:  # noqa: BLE001 - réseau, clé invalide… : journalisé, jamais bloquant
        logger.warning("Push impossible pour l'abonnement %s : %s", sub.pk, exc.__class__.__name__)
        return False
    PushSubscription.objects.filter(pk=sub.pk).update(failures=0, last_success_at=timezone.now())
    return True


def broadcast(payload: dict) -> tuple[int, int]:
    sent = failed = 0
    for sub in PushSubscription.objects.filter(is_active=True).iterator(chunk_size=200):
        if send_one(sub, payload):
            sent += 1
        else:
            failed += 1
    return sent, failed


def series_payload(series) -> dict:
    synopsis = " ".join((series.synopsis or "").split())
    if len(synopsis) > 120:
        synopsis = synopsis[:117].rstrip() + "…"
    payload = {
        "title": f"Nouvelle série : {series.title}"[:80],
        "body": synopsis or "Les premiers épisodes sont disponibles. Viens regarder !",
        "url": f"/serie/{series.slug}",
        "tag": f"series-{series.pk}",
        "icon": "/icon-192.png",
        "badge": "/favicon-32.png",
    }
    if series.cover_horizontal or series.cover_vertical:
        cover = series.cover_horizontal or series.cover_vertical
        payload["image"] = f"{settings.PUSH_MEDIA_BASE_URL.rstrip('/')}{cover.url}"
    return payload


def series_visible(series) -> bool:
    from apps.catalog.models import Series

    return Series.objects.published().with_ready_episodes().filter(pk=series.pk).exists()


def _send_broadcast(broadcast_id):
    close_old_connections()
    try:
        record = SeriesBroadcast.objects.select_related("series").get(pk=broadcast_id)
        sent, failed = broadcast(series_payload(record.series))
        SeriesBroadcast.objects.filter(pk=broadcast_id).update(
            status=SeriesBroadcast.STATUS_SENT, sent_at=timezone.now(), sent_count=sent, failed_count=failed,
        )
        logger.info("Annonce de la série %s envoyée : %s réussies, %s échecs", record.series_id, sent, failed)
    finally:
        close_old_connections()


def _start(record):
    """Passe l'annonce en « envoi » (une seule fois, même en cas d'appels simultanés) puis l'envoie en fond."""
    updated = SeriesBroadcast.objects.filter(
        pk=record.pk, status=SeriesBroadcast.STATUS_PENDING,
    ).update(status=SeriesBroadcast.STATUS_SENDING)
    if not updated:
        return False
    if getattr(settings, "PUSH_ASYNC", True):
        transaction.on_commit(lambda: threading.Thread(target=_send_broadcast, args=(record.pk,), daemon=True).start())
    else:
        transaction.on_commit(lambda: _send_broadcast(record.pk))
    return True


def request_series_announcement(series, user=None) -> str:
    """Demandée depuis le tableau de bord (après confirmation). Renvoie l'état de l'annonce :
    'disabled' (clés absentes), 'already_sent', 'sending' ou 'pending' (envoyée dès qu'un épisode est visible)."""
    if not is_configured():
        return "disabled"
    record, _ = SeriesBroadcast.objects.get_or_create(series=series, defaults={"requested_by": user})
    if record.status != SeriesBroadcast.STATUS_PENDING:
        return "already_sent"
    if series.is_published and series_visible(series):
        return "sending" if _start(record) else "already_sent"
    return "pending"


def flush_pending(series) -> None:
    """Appelée quand un épisode devient visible : envoie l'annonce en attente de cette série, s'il y en a une."""
    if not is_configured() or not series.is_published:
        return
    record = SeriesBroadcast.objects.filter(series=series, status=SeriesBroadcast.STATUS_PENDING).first()
    if record and series_visible(series):
        _start(record)


def announcement_state(series) -> str:
    record = SeriesBroadcast.objects.filter(series=series).only("status").first()
    return record.status if record else ""
