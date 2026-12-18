"""Force brute : 5 échecs → 30 min, échecs qui reprennent → compte verrouillé, déblocage admin ou par code email."""

from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts import lockout
from apps.accounts.models import User

PASSWORD = "Drama-Secret-2026"


def code_from(message):
    return next(line.strip() for line in message.body.splitlines() if line.strip().isdigit() and len(line.strip()) == 6)


class LockoutTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("fan@example.com", PASSWORD, email_verified_at=timezone.now())

    def login(self, password="faux", email="fan@example.com"):
        return self.client.post(reverse("auth-login"), {"email": email, "password": password}, format="json")

    def fail(self, times):
        return [self.login().status_code for _ in range(times)]

    def test_five_failures_block_thirty_minutes(self):
        self.assertEqual(self.fail(5), [401, 401, 401, 401, 429])
        res = self.login(PASSWORD)
        self.assertEqual(res.status_code, 429)
        self.assertIn("30 minute", res.json()["detail"])
        self.user.refresh_from_db()
        self.assertIsNone(self.user.locked_at)
        self.assertGreater(self.user.lock_seconds_remaining, 29 * 60)

    def test_success_resets_counter(self):
        self.fail(4)
        self.assertEqual(self.login(PASSWORD).status_code, 200)
        self.assertEqual(self.fail(4), [401] * 4)

    def test_failures_after_block_lock_account(self):
        self.fail(5)
        User.objects.filter(pk=self.user.pk).update(login_locked_until=timezone.now() - timedelta(seconds=1))
        cache.clear()  # limite par IP (10/min) remise à zéro : on teste le compteur du compte
        statuses = self.fail(5)
        self.assertEqual(statuses[-1], 403)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.locked_at)
        cache.clear()
        res = self.login(PASSWORD)  # même le bon mot de passe
        self.assertEqual((res.status_code, res.json()["code"]), (403, "ACCOUNT_LOCKED_HARD"))
        self.user.refresh_from_db()
        self.assertIn("connexion", self.user.lock_reason)

    def test_old_block_does_not_count_for_lock(self):
        self.fail(5)
        User.objects.filter(pk=self.user.pk).update(login_locked_until=timezone.now() - timedelta(days=2))
        cache.clear()
        self.assertEqual(self.fail(5)[-1], 429)  # nouveau blocage de 30 min, pas de verrouillage

    def test_unknown_email_same_answers(self):
        statuses = [self.login(email="inconnu@example.com").status_code for _ in range(5)]
        self.assertEqual(statuses, [401, 401, 401, 401, 429])

    def test_password_reset_code_unlocks(self):
        lockout.lock(self.user)
        self.client.post(reverse("auth-password-reset"), {"email": "fan@example.com"}, format="json")
        code = code_from(mail.outbox[-1])
        res = self.client.post(reverse("auth-password-reset-confirm"),
                               {"email": "fan@example.com", "code": code, "new_password": "Nouveau-Secret-2026"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_locked)
        self.assertEqual(self.login("Nouveau-Secret-2026").status_code, 200)

    def test_change_password_wrong_old_password_locks(self):
        self.client.force_authenticate(self.user)
        url = reverse("auth-password-change")
        statuses = [self.client.post(url, {"old_password": "faux", "new_password": "Autre-Secret-2026"}, format="json").status_code
                    for _ in range(5)]
        self.assertEqual(statuses, [400, 400, 400, 400, 429])
        res = self.client.post(url, {"old_password": PASSWORD, "new_password": "Autre-Secret-2026"}, format="json")
        self.assertEqual(res.status_code, 429)


class DjangoAdminLockoutTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser("chef@example.com", PASSWORD)

    def test_admin_login_counts_and_blocks(self):
        url = reverse("admin:login")
        for _ in range(5):
            self.client.post(url, {"username": "chef@example.com", "password": "faux"})
        self.admin.refresh_from_db()
        self.assertGreater(self.admin.lock_seconds_remaining, 0)
        res = self.client.post(url, {"username": "chef@example.com", "password": PASSWORD})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(res.status_code, 200)
