"""Isolation des comptes : personne ne voit les données d'un autre, ni n'utilise son abonnement.
Plus : limite d'appareils connectés, refus des injections, erreurs JSON."""

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.catalog.models import Episode, Series
from apps.payments.models import Transaction
from apps.subscriptions.models import Plan
from apps.subscriptions.services import grant_subscription

PASSWORD = "Drama-Secret-2026"


@override_settings(VIDEO_CDN_BASE_URL="https://cdn.test", MAX_ACTIVE_SESSIONS=3)
class IsolationTests(APITestCase):
    def setUp(self):
        cache.clear()
        now = timezone.now()
        self.alice = User.objects.create_user("alice@example.com", PASSWORD, email_verified_at=now, full_name="Alice")
        self.bob = User.objects.create_user("bob@example.com", PASSWORD, email_verified_at=now, full_name="Bob")
        self.plan = Plan.objects.get(code="weekly")
        grant_subscription(self.alice, self.plan, amount_paid=500)
        self.series = Series.objects.create(title="Secret", is_published=True)
        self.eps = [Episode.objects.create(series=self.series, number=n, status=Episode.STATUS_READY, is_published=True,
                                           hls_path=f"s/{n}.m3u8") for n in range(1, 5)]
        self.tx = Transaction.objects.create(user=self.alice, plan=self.plan, method="mobile_money", amount=500,
                                             currency="XAF", amount_usd=self.plan.price_usd, status="completed")

    def test_cannot_read_someone_else_transaction(self):
        self.client.force_authenticate(self.bob)
        res = self.client.get(reverse("payment-status", args=[self.tx.public_id]))
        self.assertEqual(res.status_code, 404)  # même réponse qu'une transaction inexistante
        self.client.force_authenticate(self.alice)
        self.assertEqual(self.client.get(reverse("payment-status", args=[self.tx.public_id])).status_code, 200)

    def test_profile_and_subscription_are_your_own(self):
        self.client.force_authenticate(self.bob)
        me = self.client.get(reverse("auth-me")).json()
        self.assertEqual(me["email"], "bob@example.com")
        self.assertFalse(self.client.get(reverse("subscription-me")).json()["is_active"])
        # Impossible de changer d'adresse ou de s'attribuer un abonnement via le profil
        self.client.patch(reverse("auth-me"), {"email": "alice@example.com", "subscription": {"is_active": True}}, format="json")
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.email, "bob@example.com")
        self.assertFalse(self.client.get(reverse("subscription-me")).json()["is_active"])

    def test_someone_else_subscription_does_not_unlock(self):
        locked = self.eps[3]
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(reverse("catalog-episode-play", args=[locked.id])).status_code, 403)
        self.client.force_authenticate(self.alice)
        self.assertEqual(self.client.get(reverse("catalog-episode-play", args=[locked.id])).status_code, 200)

    def test_device_limit_disconnects_oldest(self):
        refreshes = []
        for _ in range(4):
            cache.clear()  # limite par IP du test
            res = self.client.post(reverse("auth-login"), {"email": "alice@example.com", "password": PASSWORD}, format="json")
            self.assertEqual(res.status_code, 200)
            refreshes.append(res.json()["refresh"])
        # Le 1er appareil est déconnecté, les 3 derniers restent connectés
        res = self.client.post(reverse("auth-refresh"), {"refresh": refreshes[0]}, format="json")
        self.assertEqual(res.status_code, 401)
        res = self.client.post(reverse("auth-refresh"), {"refresh": refreshes[3]}, format="json")
        self.assertEqual(res.status_code, 200)


class InjectionShieldTests(APITestCase):
    def test_sql_injection_in_query_refused(self):
        cache.clear()
        for q in ["1' OR '1'='1", "x union select password from accounts_user", "a); drop table x;", "sleep(5)"]:
            res = self.client.get("/api/catalog/series/", {"search": q}, REMOTE_ADDR="41.243.10.20")
            self.assertEqual(res.status_code, 400, q)
        # Recherche normale avec apostrophe : acceptée
        res = self.client.get("/api/catalog/series/", {"search": "l'amant de ma femme"}, REMOTE_ADDR="41.243.10.21")
        self.assertEqual(res.status_code, 200)

    def test_unknown_url_returns_json(self):
        res = self.client.get("/rien-ici/")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json()["status"], 404)
