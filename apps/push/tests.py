import shutil
import tempfile
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from apps.backoffice.tests import BaseAdminTest
from apps.catalog.models import Episode, Series

from .models import PushSubscription, SeriesBroadcast

GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
MEDIA = tempfile.mkdtemp()
KEYS = {"VAPID_PUBLIC_KEY": "BPublicKey", "VAPID_PRIVATE_KEY": "privkey", "PUSH_ASYNC": False, "MEDIA_ROOT": MEDIA}
ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


@override_settings(**KEYS)
class SubscribeTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.api = APIClient()

    def test_public_key(self):
        res = self.api.get(reverse("push-key"))
        self.assertEqual(res.json(), {"enabled": True, "public_key": "BPublicKey"})

    def test_subscribe_and_unsubscribe(self):
        body = {"endpoint": ENDPOINT, "keys": {"p256dh": "BKey-abc_123", "auth": "auth_456"}}
        self.assertEqual(self.api.post(reverse("push-subscribe"), body, format="json").status_code, 201)
        self.assertEqual(self.api.post(reverse("push-subscribe"), body, format="json").status_code, 200)
        self.assertEqual(PushSubscription.objects.count(), 1)
        self.api.post(reverse("push-unsubscribe"), {"endpoint": ENDPOINT}, format="json")
        self.assertFalse(PushSubscription.objects.get().is_active)

    def test_rejects_unknown_push_service(self):
        for endpoint in ("https://evil.example.com/x", "http://fcm.googleapis.com/x", "https://fcm.googleapis.com.evil.io/x"):
            body = {"endpoint": endpoint, "keys": {"p256dh": "BKey", "auth": "auth"}}
            self.assertEqual(self.api.post(reverse("push-subscribe"), body, format="json").status_code, 400)
        self.assertEqual(PushSubscription.objects.count(), 0)

    @override_settings(VAPID_PRIVATE_KEY="")
    def test_disabled_without_keys(self):
        self.assertFalse(self.api.get(reverse("push-key")).json()["enabled"])
        body = {"endpoint": ENDPOINT, "keys": {"p256dh": "BKey", "auth": "auth"}}
        self.assertEqual(self.api.post(reverse("push-subscribe"), body, format="json").status_code, 503)


@override_settings(**KEYS)
class AnnouncementTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.login(self.superuser)
        self.series = Series.objects.create(
            title="Le secret", synopsis="Un drame.", cover_vertical=SimpleUploadedFile("c.gif", GIF, content_type="image/gif"),
        )
        PushSubscription.objects.create(endpoint=ENDPOINT, p256dh="k", auth="a")
        PushSubscription.objects.create(endpoint=ENDPOINT + "2", p256dh="k", auth="a")

    def publish(self, notify=True):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(reverse("backoffice:series-detail", args=[self.series.pk]),
                                     {"is_published": True, "notify": notify}, format="json")

    def add_ready_episode(self, published=True):
        return Episode.objects.create(series=self.series, number=1, is_published=published, status=Episode.STATUS_READY)

    @mock.patch("pywebpush.webpush")
    def test_announces_once_when_visible(self, webpush):
        self.add_ready_episode()
        res = self.publish()
        self.assertEqual(res.json()["push"], "sending")
        self.assertEqual(webpush.call_count, 2)
        record = SeriesBroadcast.objects.get()
        self.assertEqual((record.status, record.sent_count), (SeriesBroadcast.STATUS_SENT, 2))
        # Republier (même avec notify) ne renvoie rien
        self.series.is_published = False
        self.series.save()
        self.assertEqual(self.publish().json()["push"], "already_sent")
        self.assertEqual(webpush.call_count, 2)

    @mock.patch("pywebpush.webpush")
    def test_no_announcement_without_confirmation(self, webpush):
        self.add_ready_episode()
        self.assertIsNone(self.publish(notify=False).json()["push"])
        webpush.assert_not_called()
        self.assertFalse(SeriesBroadcast.objects.exists())

    @mock.patch("pywebpush.webpush")
    def test_pending_until_an_episode_is_visible(self, webpush):
        episode = self.add_ready_episode(published=False)
        self.assertEqual(self.publish().json()["push"], "pending")
        webpush.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(reverse("backoffice:episode-detail", args=[episode.pk]), {"is_published": True}, format="json")
        self.assertEqual(webpush.call_count, 2)

    @mock.patch("pywebpush.webpush")
    def test_expired_subscription_is_disabled(self, webpush):
        from pywebpush import WebPushException

        gone = mock.Mock(status_code=410)
        webpush.side_effect = [WebPushException("gone", response=gone), None]
        self.add_ready_episode()
        self.publish()
        self.assertEqual(PushSubscription.objects.filter(is_active=True).count(), 1)
