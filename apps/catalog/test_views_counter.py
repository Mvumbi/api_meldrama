"""Tests du comptage des vues : robots exclus, visionnage minimum, une vue par personne et par jour."""

import time
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import User

from .models import Category, Episode, EpisodeView, Series

BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
OTHER_BROWSER = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile Safari/604.1"


@override_settings(VIEW_MIN_SECONDS=10, VIEW_DEDUP_HOURS=24)
class ViewCountTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.series = Series.objects.create(title="Série test", is_published=True, cover_vertical="x.jpg")
        self.series.categories.add(Category.objects.create(name="Drame", slug="drame"))
        self.ep = Episode.objects.create(
            series=self.series, number=1, duration_seconds=120, hls_path="https://cdn.example/1.m3u8",
            status=Episode.STATUS_READY, is_published=True,
        )

    def play(self, ua=BROWSER, ip="41.0.0.1"):
        res = self.client.get(reverse("catalog-episode-play", args=[self.ep.pk]), HTTP_USER_AGENT=ua, REMOTE_ADDR=ip)
        self.assertEqual(res.status_code, 200)
        return res.data["view_token"]

    def view(self, token, ua=BROWSER, ip="41.0.0.1", later=15):
        with mock.patch("apps.catalog.views_counter.time.time", return_value=time.time() + later):
            return self.client.post(
                reverse("catalog-episode-view", args=[self.ep.pk]), {"token": token, "watched_seconds": later},
                format="json", HTTP_USER_AGENT=ua, REMOTE_ADDR=ip,
            )

    def count(self):
        self.ep.refresh_from_db()
        self.series.refresh_from_db()
        return self.ep.view_count, self.series.view_count

    def test_real_view_counted_once_per_day(self):
        token = self.play()
        res = self.view(token)
        self.assertTrue(res.data["counted"])
        self.assertEqual(self.count(), (1, 1))
        # Même personne, même épisode : pas de seconde vue dans la journée
        self.assertFalse(self.view(self.play()).data["counted"])
        self.assertEqual(self.count(), (1, 1))
        self.assertEqual(EpisodeView.objects.count(), 1)

    def test_two_different_people_count_twice(self):
        self.view(self.play())
        self.view(self.play(ua=OTHER_BROWSER, ip="41.0.0.2"), ua=OTHER_BROWSER, ip="41.0.0.2")
        self.assertEqual(self.count(), (2, 2))

    def test_bots_never_counted(self):
        for ua in ["Googlebot/2.1 (+http://www.google.com/bot.html)", "facebookexternalhit/1.1", "curl/8.5.0",
                   "python-requests/2.32", "Mozilla/5.0 HeadlessChrome/131.0", ""]:
            token = self.play()
            self.assertFalse(self.view(token, ua=ua).data["counted"], ua)
        self.assertEqual(self.count(), (0, 0))

    def test_too_short_not_counted(self):
        self.assertFalse(self.view(self.play(), later=2).data["counted"])
        self.assertEqual(self.count(), (0, 0))

    def test_without_valid_token_not_counted(self):
        self.assertFalse(self.view("faux-jeton").data["counted"])
        res = self.client.post(reverse("catalog-episode-view", args=[self.ep.pk]), {}, format="json", HTTP_USER_AGENT=BROWSER)
        self.assertFalse(res.data["counted"])
        self.assertEqual(self.count(), (0, 0))

    def test_token_cannot_be_replayed_by_someone_else(self):
        token = self.play()
        self.assertFalse(self.view(token, ua=OTHER_BROWSER, ip="102.0.0.9").data["counted"])
        self.assertEqual(self.count(), (0, 0))

    def test_expired_token_refused(self):
        token = self.play()
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 7 * 3600):
            res = self.view(token, later=7 * 3600)
        self.assertFalse(res.data["counted"])

    def test_logged_user_view_linked_to_account(self):
        user = User.objects.create_user("fan@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(user)
        self.view(self.play())
        self.assertEqual(EpisodeView.objects.get().user, user)
        self.assertEqual(len(EpisodeView.objects.get().viewer), 64)  # empreinte, jamais l'IP

    def test_views_exposed_in_api(self):
        self.view(self.play())
        res = self.client.get(reverse("catalog-series-detail", args=[self.series.slug]), HTTP_USER_AGENT=BROWSER)
        self.assertEqual(res.data["view_count"], 1)
        self.assertEqual(res.data["episodes"][0]["view_count"], 1)
