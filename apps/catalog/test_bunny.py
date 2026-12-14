"""Bunny Stream : signatures, webhook, lecture signée et gestion des vidéos depuis le tableau de bord."""

import base64
import hashlib
import hmac
import io
import json
import shutil
import tempfile
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from apps.backoffice.models import Role, StaffMember
from apps.catalog import bunny
from apps.catalog.models import Episode, PlatformSettings, Series

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp()

BUNNY = dict(
    BUNNY_STREAM_LIBRARY_ID="842276",
    BUNNY_STREAM_API_KEY="api-key-test",
    BUNNY_STREAM_READONLY_KEY="readonly-key-test",
    BUNNY_STREAM_CDN_HOSTNAME="vz-test.b-cdn.net",
    BUNNY_STREAM_TOKEN_KEY="token-key-test",
)


def image_file(name="cover.png", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (20, 30), (200, 30, 40)).save(buf, fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=f"image/{fmt.lower()}")


def expected_token(key, message):
    digest = hmac.new(key.encode(), message.encode(), hashlib.sha256).digest()
    return "HS256-" + base64.urlsafe_b64encode(digest).decode().rstrip("=")


@override_settings(**BUNNY)
class SigningTests(TestCase):
    def test_directory_token_for_hls(self):
        url = bunny.sign_url("/abc/playlist.m3u8", 1900000000, directory="/abc/")
        token = expected_token("token-key-test", "/abc/1900000000token_path=/abc/")
        self.assertEqual(
            url, f"https://vz-test.b-cdn.net/bcdn_token={token}&token_path=%2Fabc%2F&expires=1900000000/abc/playlist.m3u8"
        )

    def test_file_token_for_thumbnail(self):
        url = bunny.sign_url("/abc/thumbnail.jpg", 1900000000)
        token = expected_token("token-key-test", "/abc/thumbnail.jpg1900000000")
        self.assertEqual(url, f"https://vz-test.b-cdn.net/abc/thumbnail.jpg?token={token}&expires=1900000000")

    def test_thumbnail_url_is_stable_during_the_day(self):
        self.assertEqual(bunny.thumbnail_url("abc"), bunny.thumbnail_url("abc"))

    def test_upload_signature(self):
        creds = bunny.upload_credentials("guid-1")
        raw = f"842276api-key-test{creds['expires']}guid-1"
        self.assertEqual(creds["signature"], hashlib.sha256(raw.encode()).hexdigest())
        self.assertNotIn("api-key-test", json.dumps(creds))

    @override_settings(BUNNY_STREAM_TOKEN_KEY="")
    def test_without_token_key_url_is_plain(self):
        self.assertEqual(bunny.sign_url("/abc/playlist.m3u8", 1, directory="/abc/"), "https://vz-test.b-cdn.net/abc/playlist.m3u8")


@override_settings(**BUNNY)
class WebhookTests(TestCase):
    def setUp(self):
        self.series = Series.objects.create(title="Série", is_published=True, cover_vertical="x.jpg")
        self.episode = Episode.objects.create(
            series=self.series, number=1, is_published=True,
            status=Episode.STATUS_UPLOADING, bunny_video_id="guid-1",
        )
        self.client = APIClient()
        self.url = reverse("bunny-webhook")

    def post(self, payload, key="readonly-key-test"):
        body = json.dumps(payload).encode()
        sig = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post(self.url, data=body, content_type="application/json", HTTP_X_BUNNYSTREAM_SIGNATURE=sig)

    def test_bad_signature_is_refused(self):
        res = self.post({"VideoLibraryId": 842276, "VideoGuid": "guid-1", "Status": 3}, key="wrong")
        self.assertEqual(res.status_code, 401)
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.status, Episode.STATUS_UPLOADING)

    def test_encoding_then_finished(self):
        self.post({"VideoLibraryId": 842276, "VideoGuid": "guid-1", "Status": 2})
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.status, Episode.STATUS_ENCODING)

        details = {"status": 3, "length": 92.4, "encodeProgress": 100, "thumbnailFileName": "thumbnail.jpg"}
        with mock.patch("apps.catalog.bunny.get_video", return_value=details):
            res = self.post({"VideoLibraryId": 842276, "VideoGuid": "guid-1", "Status": 3})
        self.assertEqual(res.status_code, 200)
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.status, Episode.STATUS_READY)
        self.assertEqual(self.episode.duration_seconds, 92)
        self.assertEqual(self.episode.encode_progress, 100)

    def test_late_encoding_event_does_not_unpublish_ready_video(self):
        self.episode.status = Episode.STATUS_READY
        self.episode.save()
        self.post({"VideoLibraryId": 842276, "VideoGuid": "guid-1", "Status": 2})
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.status, Episode.STATUS_READY)

    def test_failed(self):
        with mock.patch("apps.catalog.bunny.get_video", return_value={"status": 5}):
            self.post({"VideoLibraryId": 842276, "VideoGuid": "guid-1", "Status": 5})
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.status, Episode.STATUS_ERROR)

    def test_other_library_is_ignored(self):
        res = self.post({"VideoLibraryId": 1, "VideoGuid": "guid-1", "Status": 3})
        self.assertTrue(res.json().get("ignored"))
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.status, Episode.STATUS_UPLOADING)


@override_settings(**BUNNY)
class PlaybackTests(TestCase):
    def setUp(self):
        PlatformSettings.objects.update_or_create(pk=1, defaults={"free_episodes_count": 2})
        self.series = Series.objects.create(title="Série", is_published=True, cover_vertical="x.jpg")
        self.free = Episode.objects.create(
            series=self.series, number=1, is_published=True, status=Episode.STATUS_READY, bunny_video_id="guid-free",
        )
        self.paid = Episode.objects.create(
            series=self.series, number=5, is_published=True, status=Episode.STATUS_READY, bunny_video_id="guid-paid",
        )
        self.client = APIClient()

    def test_free_episode_gets_signed_hls(self):
        res = self.client.get(reverse("catalog-episode-play", args=[self.free.pk]))
        self.assertEqual(res.status_code, 200)
        url = res.json()["hls_url"]
        self.assertTrue(url.startswith("https://vz-test.b-cdn.net/bcdn_token=HS256-"))
        self.assertTrue(url.endswith("/guid-free/playlist.m3u8"))
        self.assertIn("token_path=%2Fguid-free%2F", url)
        self.assertGreater(res.json()["expires_in"], 0)

    def test_locked_episode_gets_no_url(self):
        res = self.client.get(reverse("catalog-episode-play", args=[self.paid.pk]))
        self.assertEqual(res.status_code, 401)
        self.assertNotIn("hls_url", res.json())
        self.assertNotIn("guid-paid", json.dumps(res.json()))

    def test_encoding_episode_is_not_playable(self):
        self.free.status = Episode.STATUS_ENCODING
        self.free.save()
        res = self.client.get(reverse("catalog-episode-play", args=[self.free.pk]))
        self.assertEqual(res.status_code, 404)

    def test_series_detail_thumbnail_is_signed(self):
        res = self.client.get(reverse("catalog-series-detail", args=[self.series.slug]))
        thumb = res.json()["episodes"][0]["thumbnail"]
        query = parse_qs(urlparse(thumb).query)
        self.assertTrue(query["token"][0].startswith("HS256-"))


@override_settings(**BUNNY, MEDIA_ROOT=TMP_MEDIA)
class ContentAdminTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.manager = User.objects.create_user(email="contenu@test.local", password="Pass-12345!")
        role = Role.objects.create(name="Contenu test", permissions=["series.view", "series.manage"])
        StaffMember.objects.create(user=self.manager, role=role)
        self.viewer = User.objects.create_user(email="lecteur@test.local", password="Pass-12345!")
        role_v = Role.objects.create(name="Lecture test", permissions=["series.view"])
        StaffMember.objects.create(user=self.viewer, role=role_v)
        self.client = APIClient()
        self.client.force_authenticate(self.manager)

    def create_series(self, **extra):
        data = {"title": "La promesse", "synopsis": "Une histoire", "cover_vertical": image_file(), **extra}
        return self.client.post(reverse("backoffice:series"), data, format="multipart")

    def test_create_series_and_episodes(self):
        res = self.create_series()
        self.assertEqual(res.status_code, 201, res.content)
        sid = res.json()["id"]
        self.assertFalse(res.json()["is_published"])

        first = self.client.post(reverse("backoffice:series-episodes", args=[sid]), {"title": "Début"}, format="json")
        second = self.client.post(reverse("backoffice:series-episodes", args=[sid]), {}, format="json")
        self.assertEqual(first.json()["number"], 1)
        self.assertEqual(second.json()["number"], 2)
        dup = self.client.post(reverse("backoffice:series-episodes", args=[sid]), {"number": 1}, format="json")
        self.assertEqual(dup.status_code, 400)

        detail = self.client.get(reverse("backoffice:series-detail", args=[sid])).json()
        self.assertEqual([e["number"] for e in detail["episodes"]], [1, 2])

    def test_cover_required_and_must_be_an_image(self):
        res = self.client.post(reverse("backoffice:series"), {"title": "Sans affiche"}, format="multipart")
        self.assertEqual(res.status_code, 400)
        fake = SimpleUploadedFile("cover.png", b"not an image", content_type="image/png")
        res = self.create_series(cover_vertical=fake)
        self.assertEqual(res.status_code, 400)
        self.assertIn("cover_vertical", res.json()["errors"])

    def test_viewer_cannot_create_or_upload(self):
        self.client.force_authenticate(self.viewer)
        self.assertEqual(self.create_series().status_code, 403)
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        ep = Episode.objects.create(series=series, number=1)
        res = self.client.post(reverse("backoffice:episode-upload", args=[ep.pk]), {"size": 10}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_upload_init_returns_credentials_without_api_key(self):
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        ep = Episode.objects.create(series=series, number=1)
        with mock.patch("apps.catalog.bunny.create_video", return_value="new-guid") as create:
            res = self.client.post(
                reverse("backoffice:episode-upload", args=[ep.pk]),
                {"filename": "ep01.mp4", "size": 50_000_000, "content_type": "video/mp4"}, format="json",
            )
        self.assertEqual(res.status_code, 200, res.content)
        create.assert_called_once()
        body = res.json()
        self.assertEqual(body["upload"]["video_id"], "new-guid")
        self.assertEqual(body["upload"]["library_id"], "842276")
        self.assertNotIn("api-key-test", json.dumps(body))
        ep.refresh_from_db()
        self.assertEqual(ep.status, Episode.STATUS_UPLOADING)
        self.assertEqual(ep.bunny_video_id, "new-guid")

    def test_replacing_video_deletes_old_one(self):
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        ep = Episode.objects.create(series=series, number=1, bunny_video_id="old-guid", status=Episode.STATUS_READY)
        with mock.patch("apps.catalog.bunny.create_video", return_value="new-guid"), \
                mock.patch("apps.catalog.bunny.delete_video", return_value=True) as delete:
            self.client.post(reverse("backoffice:episode-upload", args=[ep.pk]), {"size": 10}, format="json")
        delete.assert_called_once_with("old-guid")

    def test_upload_rejects_non_video_and_too_big(self):
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        ep = Episode.objects.create(series=series, number=1)
        url = reverse("backoffice:episode-upload", args=[ep.pk])
        res = self.client.post(url, {"size": 10, "content_type": "application/pdf"}, format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.post(url, {"size": 10 ** 13, "content_type": "video/mp4"}, format="json")
        self.assertEqual(res.status_code, 400)

    @override_settings(BUNNY_STREAM_API_KEY="")
    def test_upload_without_configuration(self):
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        ep = Episode.objects.create(series=series, number=1)
        res = self.client.post(reverse("backoffice:episode-upload", args=[ep.pk]), {"size": 10}, format="json")
        self.assertEqual(res.status_code, 503)

    def test_refresh_and_upload_failed(self):
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        ep = Episode.objects.create(series=series, number=1, bunny_video_id="g", status=Episode.STATUS_UPLOADING)
        with mock.patch("apps.catalog.bunny.get_video", return_value={"status": 2, "encodeProgress": 40}):
            res = self.client.post(reverse("backoffice:episode-refresh", args=[ep.pk]))
        self.assertEqual(res.json()["status"], "encoding")
        self.assertEqual(res.json()["encode_progress"], 40)

        ep.status = Episode.STATUS_UPLOADING
        ep.save()
        with mock.patch("apps.catalog.bunny.delete_video", return_value=True) as delete:
            res = self.client.post(reverse("backoffice:episode-upload-failed", args=[ep.pk]))
        self.assertEqual(res.json()["status"], "draft")
        delete.assert_called_once_with("g")

    def test_delete_series_requires_unpublished_and_title(self):
        series = Series.objects.create(title="À supprimer", cover_vertical="x.jpg", is_published=True)
        Episode.objects.create(series=series, number=1, bunny_video_id="g1")
        url = reverse("backoffice:series-detail", args=[series.pk])
        self.assertEqual(self.client.delete(url, {"confirm_title": "À supprimer"}, format="json").status_code, 400)
        series.is_published = False
        series.save()
        self.assertEqual(self.client.delete(url, {"confirm_title": "faux"}, format="json").status_code, 400)
        with mock.patch("apps.catalog.bunny.delete_video", return_value=True) as delete:
            res = self.client.delete(url, {"confirm_title": "À supprimer"}, format="json")
        self.assertEqual(res.status_code, 200)
        delete.assert_called_once_with("g1")
        self.assertFalse(Series.objects.filter(pk=series.pk).exists())

    def test_publish_toggle_still_works(self):
        series = Series.objects.create(title="S", cover_vertical="x.jpg")
        res = self.client.patch(reverse("backoffice:series-detail", args=[series.pk]), {"is_published": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["is_published"])

    def test_video_config_never_exposes_keys(self):
        res = self.client.get(reverse("backoffice:video-config"))
        self.assertTrue(res.json()["configured"])
        for secret in ("api-key-test", "readonly-key-test", "token-key-test"):
            self.assertNotIn(secret, json.dumps(res.json()))
