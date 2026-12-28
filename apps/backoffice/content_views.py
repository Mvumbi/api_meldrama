"""Gestion du contenu depuis le tableau de bord : séries, épisodes et envoi des vidéos vers Bunny Stream.

Parcours d'un envoi de vidéo :
1. POST episodes/<id>/upload/  → Django crée la vidéo chez Bunny et renvoie une autorisation TUS
   signée, valable pour CETTE vidéo uniquement (la clé API ne quitte jamais le serveur) ;
2. le navigateur envoie le fichier directement à Bunny (reprise automatique si coupure) ;
3. Bunny encode puis prévient Django (webhook) ; le tableau de bord peut aussi appeler
   POST episodes/<id>/refresh/ pour suivre l'avancement.
"""

import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Max
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image, UnidentifiedImageError
from rest_framework import status
from rest_framework.response import Response

from apps.catalog import bunny
from apps.catalog.models import Category, Episode, Series
from apps.catalog.serializers import episode_thumbnail
from apps.catalog.video_status import refresh_from_bunny
from apps.push import services as push

from .access import log_action
from .views import AdminAPIView, SeriesListView

MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
IMAGE_EXTENSIONS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
VIDEO_TYPES = ("video/mp4", "video/quicktime", "video/x-matroska", "video/webm", "video/x-msvideo", "video/mpeg")
TRUE_VALUES = {"1", "true", "on", "yes", "oui"}


# ---------------------------------------------------------------- utilitaires
def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in TRUE_VALUES


def _abs(request, url):
    return request.build_absolute_uri(url) if url and url.startswith("/") else url


def _image_url(request, field):
    try:
        return _abs(request, field.url) if field else None
    except ValueError:
        return None


def _check_image(upload, label):
    """Refuse tout ce qui n'est pas une vraie image JPEG, PNG ou WebP de taille raisonnable.

    Une image acceptée est renommée (nom aléatoire + extension de son VRAI format) : le nom choisi par
    l'expéditeur n'est jamais gardé, donc aucun fichier ne peut être servi comme une page web (x.html…)."""
    if upload.size > MAX_IMAGE_BYTES:
        return f"{label} : image trop lourde (8 Mo maximum)."
    try:
        img = Image.open(upload)
        img.verify()
        fmt = img.format
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        return f"{label} : fichier image illisible."
    finally:
        upload.seek(0)
    if fmt not in IMAGE_FORMATS:
        return f"{label} : formats acceptés JPEG, PNG ou WebP."
    upload.name = f"{uuid.uuid4().hex}.{IMAGE_EXTENSIONS[fmt]}"
    return None


def _category_ids(data):
    raw = data.getlist("categories") if hasattr(data, "getlist") else data.get("categories")
    if raw is None:
        return None
    if isinstance(raw, (str, int)):
        raw = [raw]
    ids = []
    for item in raw:
        for part in str(item).split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    return ids


def episode_dict(request, ep: Episode):
    return {
        "id": ep.pk,
        "number": ep.number,
        "title": ep.title,
        "status": ep.status,
        "status_label": ep.get_status_display(),
        "is_published": ep.is_published,
        "duration_seconds": ep.duration_seconds,
        "encode_progress": ep.encode_progress,
        "has_video": bool(ep.bunny_video_id or ep.hls_path),
        "video_source": "bunny" if ep.bunny_video_id else ("hls" if ep.hls_path else None),
        "source_filename": ep.source_filename,
        "thumbnail": episode_thumbnail(ep, request),
        "view_count": ep.view_count,
        "video_updated_at": ep.video_updated_at.isoformat() if ep.video_updated_at else None,
        "created_at": ep.created_at.isoformat(),
    }


def series_dict(request, s: Series, with_episodes=False):
    data = {
        "id": s.pk,
        "title": s.title,
        "slug": s.slug,
        "synopsis": s.synopsis,
        "is_published": s.is_published,
        "cover_vertical": _image_url(request, s.cover_vertical),
        "cover_horizontal": _image_url(request, s.cover_horizontal),
        "categories": [{"id": c.pk, "name": c.name} for c in s.categories.all()],
        "view_count": s.view_count,
        "created_at": s.created_at.isoformat(),
        "updated_at": s.updated_at.isoformat(),
    }
    if with_episodes:
        data["episodes"] = [episode_dict(request, ep) for ep in s.episodes.order_by("number")]
        # Annonce par notification push : "" (jamais demandée), pending, sending ou sent
        data["announcement"] = push.announcement_state(s)
        data["push_enabled"] = push.is_configured()
    return data


def _apply_series_fields(request, series: Series, creating: bool):
    """Valide et copie les champs envoyés. Renvoie (erreurs, catégories ou None)."""
    data, files = request.data, request.FILES
    errors = {}

    if creating or "title" in data:
        title = str(data.get("title") or "").strip()
        if not title:
            errors["title"] = "Le titre est obligatoire."
        elif len(title) > 150:
            errors["title"] = "150 caractères maximum."
        else:
            series.title = title
    if "synopsis" in data:
        synopsis = str(data.get("synopsis") or "").strip()
        if len(synopsis) > 5000:
            errors["synopsis"] = "5000 caractères maximum."
        else:
            series.synopsis = synopsis
    if "is_published" in data:
        series.is_published = _bool(data.get("is_published"))

    for field, label in (("cover_vertical", "Affiche verticale"), ("cover_horizontal", "Image horizontale")):
        upload = files.get(field)
        if upload:
            error = _check_image(upload, label)
            if error:
                errors[field] = error
            else:
                setattr(series, field, upload)
        elif field == "cover_horizontal" and _bool(data.get("remove_cover_horizontal", "")):
            series.cover_horizontal = None
    if creating and not files.get("cover_vertical"):
        errors.setdefault("cover_vertical", "L'affiche verticale est obligatoire.")

    categories = _category_ids(data)
    if categories is not None:
        found = set(Category.objects.filter(pk__in=categories).values_list("pk", flat=True))
        if len(found) != len(set(categories)):
            errors["categories"] = "Catégorie inconnue."
        categories = sorted(found)
    return errors, categories


# ---------------------------------------------------------------- catégories
class CategoryListView(AdminAPIView):
    required_permission = "series.view"

    def get(self, request):
        rows = Category.objects.annotate(n=Count("series")).order_by("order", "name")
        return Response([
            {"id": c.pk, "name": c.name, "slug": c.slug, "is_active": c.is_active, "series_count": c.n}
            for c in rows
        ])


# ---------------------------------------------------------------- séries
def _announce_if_requested(request, series):
    """Notification push « nouvelle série » : uniquement si l'admin l'a confirmée (notify=true) et que
    la série est publiée. Envoyée une seule fois ; mise en attente si aucun épisode n'est encore visible."""
    if not _bool(request.data.get("notify")) or not series.is_published:
        return None
    state = push.request_series_announcement(series, request.user)
    if state in ("sending", "pending"):
        log_action(request, "series.announce", series, details={"push": state})
    return state


class SeriesCollectionView(SeriesListView):
    """GET : liste avec statistiques (inchangée). POST : création d'une série (multipart)."""

    required_permission = {"GET": "series.view", "POST": "series.manage"}

    def post(self, request):
        series = Series()
        errors, categories = _apply_series_fields(request, series, creating=True)
        if errors:
            return Response({"detail": "Formulaire incomplet.", "errors": errors}, status=400)
        with transaction.atomic():
            series.save()
            if categories is not None:
                series.categories.set(categories)
        log_action(request, "series.create", series)
        _announce_if_requested(request, series)
        return Response(series_dict(request, series, with_episodes=True), status=201)


class SeriesDetailView(AdminAPIView):
    required_permission = {"GET": "series.view", "PATCH": "series.manage", "DELETE": "series.manage"}

    def _get(self, pk):
        return get_object_or_404(Series.objects.prefetch_related("categories"), pk=pk)

    def get(self, request, pk):
        return Response(series_dict(request, self._get(pk), with_episodes=True))

    def patch(self, request, pk):
        series = self._get(pk)
        was_published = series.is_published
        errors, categories = _apply_series_fields(request, series, creating=False)
        if errors:
            return Response({"detail": "Certaines informations sont invalides.", "errors": errors}, status=400)
        with transaction.atomic():
            series.save()
            if categories is not None:
                series.categories.set(categories)
        if series.is_published != was_published:
            log_action(request, "series.publish" if series.is_published else "series.unpublish", series)
        if set(request.data.keys()) - {"is_published", "notify"} or request.FILES:
            log_action(request, "series.update", series)
        push_state = _announce_if_requested(request, series)
        series.refresh_from_db()
        return Response({**series_dict(request, series, with_episodes=True), "push": push_state})

    def delete(self, request, pk):
        series = self._get(pk)
        if series.is_published:
            return Response({"detail": "Dépubliez la série avant de la supprimer."}, status=400)
        if str(request.data.get("confirm_title") or "").strip() != series.title:
            return Response({"detail": "Tapez le titre exact de la série pour confirmer."}, status=400)
        guids = [g for g in series.episodes.values_list("bunny_video_id", flat=True) if g]
        title = series.title
        log_action(request, "series.delete", series, details={"episodes": series.episodes.count()})
        series.delete()
        failed = [g for g in guids if not bunny.delete_video(g)]
        return Response({"deleted": True, "title": title, "videos_not_deleted": len(failed)})


# ---------------------------------------------------------------- épisodes
class EpisodeCollectionView(AdminAPIView):
    """POST series/<id>/episodes/ : ajoute un épisode (numéro suivant par défaut)."""

    required_permission = "series.manage"

    def post(self, request, pk):
        series = get_object_or_404(Series, pk=pk)
        number = request.data.get("number")
        if number in (None, ""):
            number = (series.episodes.aggregate(m=Max("number"))["m"] or 0) + 1
        try:
            number = int(number)
            if not 1 <= number <= 9999:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"detail": "Numéro d'épisode invalide."}, status=400)
        title = str(request.data.get("title") or "").strip()[:150]
        try:
            with transaction.atomic():
                episode = Episode.objects.create(
                    series=series, number=number, title=title,
                    is_published=_bool(request.data.get("is_published", True)),
                )
        except IntegrityError:
            return Response({"detail": f"L'épisode {number} existe déjà dans cette série."}, status=400)
        log_action(request, "episode.create", episode)
        return Response(episode_dict(request, episode), status=201)


class EpisodeDetailView(AdminAPIView):
    required_permission = {"GET": "series.view", "PATCH": "series.manage", "DELETE": "series.manage"}

    def _get(self, pk):
        return get_object_or_404(Episode.objects.select_related("series"), pk=pk)

    def get(self, request, pk):
        return Response(episode_dict(request, self._get(pk)))

    def patch(self, request, pk):
        episode = self._get(pk)
        fields = []
        if "title" in request.data:
            episode.title = str(request.data.get("title") or "").strip()[:150]
            fields.append("title")
        if "number" in request.data:
            try:
                number = int(request.data.get("number"))
                if not 1 <= number <= 9999:
                    raise ValueError
            except (TypeError, ValueError):
                return Response({"detail": "Numéro d'épisode invalide."}, status=400)
            if Episode.objects.filter(series=episode.series, number=number).exclude(pk=episode.pk).exists():
                return Response({"detail": f"L'épisode {number} existe déjà dans cette série."}, status=400)
            episode.number = number
            fields.append("number")
        published_before = episode.is_published
        if "is_published" in request.data:
            episode.is_published = _bool(request.data.get("is_published"))
            fields.append("is_published")
        if not fields:
            return Response({"detail": "Rien à modifier."}, status=400)
        episode.save(update_fields=fields)
        if episode.is_published != published_before:
            log_action(request, "episode.publish" if episode.is_published else "episode.unpublish", episode)
            if episode.is_published:
                push.flush_pending(episode.series)  # annonce de la série en attente d'un épisode visible
        if set(fields) - {"is_published"}:
            log_action(request, "episode.update", episode)
        return Response(episode_dict(request, episode))

    def delete(self, request, pk):
        episode = self._get(pk)
        guid = episode.bunny_video_id
        log_action(request, "episode.delete", episode)
        episode.delete()
        video_deleted = bunny.delete_video(guid) if guid else True
        return Response({"deleted": True, "video_deleted": video_deleted})


class EpisodeUploadView(AdminAPIView):
    """Prépare l'envoi d'une vidéo : crée la vidéo chez Bunny et renvoie l'autorisation TUS.

    Si l'épisode avait déjà une vidéo, elle est remplacée (l'ancienne est supprimée chez Bunny)."""

    required_permission = "series.manage"

    def post(self, request, pk):
        episode = get_object_or_404(Episode.objects.select_related("series"), pk=pk)
        if not bunny.is_configured():
            return Response({"detail": "Bunny Stream n'est pas encore configuré sur le serveur."}, status=503)

        filename = str(request.data.get("filename") or "").strip()[:255]
        content_type = str(request.data.get("content_type") or "").strip().lower()
        try:
            size = int(request.data.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            return Response({"detail": "Fichier vide ou taille inconnue."}, status=400)
        if size > settings.BUNNY_MAX_UPLOAD_BYTES:
            limit = settings.BUNNY_MAX_UPLOAD_BYTES // 1024 ** 3
            return Response({"detail": f"Vidéo trop lourde ({limit} Go maximum)."}, status=400)
        if content_type and not content_type.startswith(VIDEO_TYPES):
            return Response({"detail": "Ce fichier n'est pas une vidéo (MP4 recommandé)."}, status=400)

        title = f"{episode.series.title} — Épisode {episode.number}"
        try:
            guid = bunny.create_video(title)
        except bunny.BunnyError as exc:
            return Response({"detail": str(exc)}, status=503)

        old_guid = episode.bunny_video_id
        episode.bunny_video_id = guid
        episode.status = Episode.STATUS_UPLOADING
        episode.encode_progress = 0
        episode.bunny_thumbnail = ""
        episode.source_filename = filename
        episode.video_updated_at = timezone.now()
        episode.save(update_fields=[
            "bunny_video_id", "status", "encode_progress", "bunny_thumbnail", "source_filename", "video_updated_at",
        ])
        if old_guid and old_guid != guid:
            bunny.delete_video(old_guid)
        log_action(
            request, "episode.video_upload", episode,
            details={"file": filename, "size": size, "replaced": bool(old_guid)},
        )
        return Response({
            "episode": episode_dict(request, episode),
            "upload": {**bunny.upload_credentials(guid), "title": title},
        })


class EpisodeRefreshView(AdminAPIView):
    """Demande l'état de la vidéo à Bunny (encodage, durée, miniature)."""

    required_permission = "series.manage"

    def post(self, request, pk):
        episode = get_object_or_404(Episode, pk=pk)
        if not episode.bunny_video_id:
            return Response(episode_dict(request, episode))
        try:
            found = refresh_from_bunny(episode)
        except bunny.BunnyError as exc:
            return Response({"detail": str(exc)}, status=503)
        if not found:
            episode.status = Episode.STATUS_ERROR
            episode.save(update_fields=["status"])
        return Response(episode_dict(request, episode))


class EpisodeUploadFailedView(AdminAPIView):
    """Le navigateur signale un envoi annulé ou échoué : l'épisode repasse en brouillon."""

    required_permission = "series.manage"

    def post(self, request, pk):
        episode = get_object_or_404(Episode, pk=pk)
        if episode.status == Episode.STATUS_UPLOADING:
            guid = episode.bunny_video_id
            episode.bunny_video_id = ""
            episode.status = Episode.STATUS_DRAFT
            episode.source_filename = ""
            episode.save(update_fields=["bunny_video_id", "status", "source_filename"])
            if guid:
                bunny.delete_video(guid)
        return Response(episode_dict(request, episode))


class VideoConfigView(AdminAPIView):
    """Indique au tableau de bord si Bunny est prêt (sans jamais exposer de clé)."""

    required_permission = "series.view"

    def get(self, request):
        return Response({
            "configured": bunny.is_configured(),
            "webhook_ready": bool(settings.BUNNY_STREAM_READONLY_KEY),
            "signed_playback": bool(settings.BUNNY_STREAM_TOKEN_KEY),
            "max_upload_bytes": settings.BUNNY_MAX_UPLOAD_BYTES,
            "pending": Episode.objects.filter(
                status__in=[Episode.STATUS_UPLOADING, Episode.STATUS_ENCODING]
            ).count(),
        })
