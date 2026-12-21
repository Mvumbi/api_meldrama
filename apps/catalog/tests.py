from datetime import timedelta

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.subscriptions.models import Plan, Subscription
from apps.subscriptions.services import grant_subscription

from .models import Banner, Category, Episode, PlatformSettings, Series, WatchProgress

GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00"
       b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


@override_settings(VIDEO_CDN_BASE_URL="https://cdn.test", MEDIA_ROOT="/tmp/meldrama-test-media")
class CatalogAccessTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.cat = Category.objects.create(name="Romance")
        self.series = Series.objects.create(
            title="L'amant de ma femme", is_published=True,
            cover_vertical=SimpleUploadedFile("c.gif", GIF, content_type="image/gif"),
        )
        self.series.categories.add(self.cat)
        self.eps = [
            Episode.objects.create(series=self.series, number=n, status=Episode.STATUS_READY,
                                   is_published=True, hls_path=f"series/1/ep{n}/master.m3u8")
            for n in range(1, 6)
        ]
        Episode.objects.create(series=self.series, number=6, status=Episode.STATUS_ENCODING, is_published=True)
        self.user = User.objects.create_user("fan@example.com", "Drama-Secret-2026")

    def detail(self):
        return self.client.get(reverse("catalog-series-detail", args=[self.series.slug]))

    def play(self, number):
        return self.client.get(reverse("catalog-episode-play", args=[self.eps[number - 1].id]))

    def test_anonymous_sees_two_free_and_locks(self):
        res = self.detail()
        self.assertEqual(res.status_code, 200)
        locks = [e["is_locked"] for e in res.data["episodes"]]
        self.assertEqual(locks, [False, False, True, True, True])  # épisode 6 pas prêt : masqué

    def test_anonymous_play(self):
        self.assertEqual(self.play(2).status_code, 200)
        res = self.play(3)
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.data["code"], "LOGIN_REQUIRED")

    def test_logged_without_subscription(self):
        self.client.force_authenticate(self.user)
        res = self.play(3)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["code"], "SUBSCRIPTION_REQUIRED")

    def test_subscriber_unlocks_everything(self):
        grant_subscription(self.user, Plan.objects.get(code="weekly"), amount_paid=500)
        self.client.force_authenticate(self.user)
        self.assertTrue(all(not e["is_locked"] for e in self.detail().data["episodes"]))
        res = self.play(5)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["hls_url"], "https://cdn.test/series/1/ep5/master.m3u8")

    def test_locks_come_back_at_exact_expiry(self):
        now = timezone.now()
        Subscription.objects.create(user=self.user, plan=Plan.objects.get(code="weekly"),
                                    start_at=now - timedelta(days=7), end_at=now - timedelta(seconds=1))
        self.client.force_authenticate(self.user)
        self.assertEqual(self.play(3).status_code, 403)

    def test_free_count_is_configurable(self):
        s = PlatformSettings.load()
        s.free_episodes_count = 4
        s.save()
        self.assertEqual(self.play(4).status_code, 200)
        self.assertEqual(self.play(5).status_code, 401)

    def test_series_list_and_category_filter(self):
        res = self.client.get(reverse("catalog-series"), {"category": "romance"})
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["episodes_count"], 5)
        res = self.client.get(reverse("catalog-series"), {"category": "comedie"})
        self.assertEqual(res.data["count"], 0)

    def test_home_in_one_call(self):
        res = self.client.get(reverse("catalog-home"))
        self.assertEqual(res.status_code, 200)
        keys = [s["key"] for s in res.data["sections"]]
        self.assertEqual(keys, ["new", "category-romance"])
        self.assertTrue(res.data["sections"][0]["series"][0]["is_new"])
        self.assertEqual(res.data["categories"][0]["slug"], "romance")

    def test_related_series_same_category(self):
        other = Series.objects.create(
            title="Autre romance", is_published=True,
            cover_vertical=SimpleUploadedFile("o.gif", GIF, content_type="image/gif"),
        )
        other.categories.add(self.cat)
        Episode.objects.create(series=other, number=1, status=Episode.STATUS_READY, is_published=True)
        unrelated = Series.objects.create(
            title="Sans catégorie", is_published=True,
            cover_vertical=SimpleUploadedFile("u.gif", GIF, content_type="image/gif"),
        )
        Episode.objects.create(series=unrelated, number=1, status=Episode.STATUS_READY, is_published=True)
        related = self.detail().data["related"]
        self.assertEqual([s["slug"] for s in related], [other.slug])
        self.assertEqual(related[0]["episodes_count"], 1)

    def test_play_records_popularity_and_progress(self):
        grant_subscription(self.user, Plan.objects.get(code="weekly"))
        self.client.force_authenticate(self.user)
        self.play(1)
        self.play(5)
        self.series.refresh_from_db()
        self.assertEqual(self.series.play_count, 2)
        progress = WatchProgress.objects.get(user=self.user, series=self.series)
        self.assertEqual(progress.last_episode, 5)
        self.assertTrue(progress.completed)  # épisode 5 = dernier épisode prêt

    def test_recommendations_follow_affinity_and_skip_watched(self):
        drama = Category.objects.create(name="Drame")
        img = lambda n: SimpleUploadedFile(f"{n}.gif", GIF, content_type="image/gif")
        romance2 = Series.objects.create(title="Romance deux", is_published=True, cover_vertical=img("r2"))
        romance2.categories.add(self.cat)
        other = Series.objects.create(title="Drame un", is_published=True, cover_vertical=img("d1"), play_count=0)
        other.categories.add(drama)
        for s in (romance2, other):
            Episode.objects.create(series=s, number=1, status=Episode.STATUS_READY, is_published=True)
        res = self.client.get(reverse("catalog-recommendations"), {"watched": self.series.slug})
        slugs = [s["slug"] for s in res.data["results"]]
        self.assertNotIn(self.series.slug, slugs)  # déjà commencée
        self.assertEqual(slugs[0], romance2.slug)   # même catégorie que l'historique
        bad = self.client.get(reverse("catalog-recommendations"), {"watched": "zz,../x,@@"})
        self.assertEqual(bad.status_code, 200)  # valeurs inconnues : ignorées
        attack = self.client.get(reverse("catalog-recommendations"), {"watched": "<script>,../x"})
        self.assertEqual(attack.status_code, 400)  # tentative d'injection : refusée par le bouclier

    def test_unpublished_series_hidden(self):
        self.series.is_published = False
        self.series.save()
        self.assertEqual(self.detail().status_code, 404)
        self.assertEqual(self.client.get(reverse("catalog-series")).data["count"], 0)

    def test_banners_visibility_window(self):
        now = timezone.now()
        img = SimpleUploadedFile("b.gif", GIF, content_type="image/gif")
        Banner.objects.create(title="Visible", image=img, series=self.series)
        Banner.objects.create(title="Futur", image=img, starts_at=now + timedelta(days=1))
        Banner.objects.create(title="Fini", image=img, ends_at=now - timedelta(minutes=1))
        res = self.client.get(reverse("catalog-banners"))
        self.assertEqual([b["title"] for b in res.data], ["Visible"])
        self.assertEqual(res.data[0]["series_slug"], self.series.slug)


class SeedDemoTests(APITestCase):
    @override_settings(MEDIA_ROOT="/tmp/meldrama-test-media")
    def test_seed_demo_is_idempotent(self):
        from django.core.management import call_command

        call_command("seed_demo", episodes=3, verbosity=0)
        call_command("seed_demo", episodes=3, verbosity=0)
        self.assertEqual(Series.objects.count(), 5)
        self.assertEqual(Episode.objects.count(), 15)
        self.assertEqual(Banner.objects.count(), 3)
        res = self.client.get(reverse("catalog-home"))
        self.assertGreaterEqual(len(res.data["sections"]), 5)
        call_command("seed_demo", episodes=3, reset=True, verbosity=0)
        self.assertEqual(Series.objects.count(), 5)
        self.assertEqual(Banner.objects.count(), 3)


class EpisodePlayProtectionTests(APITestCase):
    """Anti-téléchargement : outils de téléchargement refusés, fréquence limitée."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.series = Series.objects.create(title="Prot", slug="prot", is_published=True)
        self.ep = Episode.objects.create(series=self.series, number=1, title="E1", status=Episode.STATUS_READY,
                                         hls_path="https://cdn.example.com/e1.m3u8", is_published=True)

    def test_downloader_user_agents_refused(self):
        url = reverse("catalog-episode-play", args=[self.ep.pk])
        for ua in ("yt-dlp/2026.01.01", "Lavf/60.3.100", "curl/8.5.0", "python-requests/2.32", "Wget/1.21"):
            with self.subTest(ua):
                res = self.client.get(url, HTTP_USER_AGENT=ua)
                self.assertEqual(res.status_code, 403)
                self.assertEqual(res.data["code"], "FORBIDDEN_CLIENT")
        ok = self.client.get(url, HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 14) Chrome/131.0 Mobile Safari/537.36")
        self.assertNotEqual(ok.status_code, 403)
