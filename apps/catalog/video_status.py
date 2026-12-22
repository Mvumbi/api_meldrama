"""Mise à jour d'un épisode à partir de l'état de sa vidéo chez Bunny Stream.

Utilisé par le webhook Bunny et par le bouton « Actualiser » du tableau de bord
(utile si le webhook n'est pas encore configuré ou a été manqué).
"""

from django.utils import timezone

from . import bunny
from .models import Episode

ENCODING_STATES = {bunny.QUEUED, bunny.PROCESSING, bunny.ENCODING, bunny.UPLOAD_FINISHED}
READY_STATES = {bunny.FINISHED, bunny.RESOLUTION_FINISHED}


def status_for(bunny_status: int, current: str) -> str:
    if bunny_status in READY_STATES:
        return Episode.STATUS_READY
    if bunny_status == bunny.FAILED:
        return Episode.STATUS_ERROR
    if bunny_status == bunny.UPLOAD_STARTED:
        return Episode.STATUS_UPLOADING
    if bunny_status in ENCODING_STATES:
        # Un épisode déjà prêt ne repasse pas en encodage (les notifications arrivent dans le désordre).
        return current if current == Episode.STATUS_READY else Episode.STATUS_ENCODING
    return current


def apply_video_data(episode: Episode, data: dict) -> list[str]:
    """Copie l'état Bunny (statut, durée, progression, miniature) sur l'épisode. Renvoie les champs modifiés."""
    changed = []
    try:
        state = int(data.get("status"))
    except (TypeError, ValueError):
        state = None
    if state is not None:
        new_status = status_for(state, episode.status)
        if new_status != episode.status:
            episode.status = new_status
            changed.append("status")

    try:
        length = int(round(float(data.get("length") or 0)))
    except (TypeError, ValueError):
        length = 0
    if length > 0 and length != episode.duration_seconds:
        episode.duration_seconds = length
        changed.append("duration_seconds")

    try:
        progress = max(0, min(100, int(data.get("encodeProgress") or 0)))
    except (TypeError, ValueError):
        progress = episode.encode_progress
    if episode.status == Episode.STATUS_READY and state == bunny.FINISHED:
        progress = 100
    if progress != episode.encode_progress:
        episode.encode_progress = progress
        changed.append("encode_progress")

    thumb = str(data.get("thumbnailFileName") or "")[:120]
    if thumb and thumb != episode.bunny_thumbnail:
        episode.bunny_thumbnail = thumb
        changed.append("bunny_thumbnail")

    if changed:
        episode.video_updated_at = timezone.now()
        changed.append("video_updated_at")
        episode.save(update_fields=changed)
        if "status" in changed and episode.status == Episode.STATUS_READY and episode.is_published:
            # Premier épisode visible : envoie l'annonce « nouvelle série » si elle attendait.
            from apps.push.services import flush_pending

            flush_pending(episode.series)
    return changed


def refresh_from_bunny(episode: Episode) -> bool:
    """Interroge Bunny et met l'épisode à jour. False si la vidéo n'existe plus chez Bunny."""
    if not episode.bunny_video_id:
        return False
    data = bunny.get_video(episode.bunny_video_id)
    if data is None:
        return False
    apply_video_data(episode, data)
    return True
