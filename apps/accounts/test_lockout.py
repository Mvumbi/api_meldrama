"""Force brute : 5 échecs depuis une IP → cette IP bloquée 30 min pour ce compte (le titulaire, ailleurs, peut
toujours se connecter) ; attaque distribuée → compte bloqué 30 min ; verrouillage uniquement par l'équipe."""

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts import lockout
from apps.accounts.models import User

PASSWORD = "Drama-Secret-2026"
ATTACKER = "203.0.113.66"
OWNER = "198.51.100.7"


def code_from(message):
    return next(line.strip() for line in message.body.splitlines() if line.strip().isdigit() and len(line.strip()) == 6)


class LockoutTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("fan@example.com", PASSWORD, email_verified_at=timezone.now())

    def login(self, password="faux", email="fan@example.com", ip=ATTACKER):
        return self.client.post(reverse("auth-login"), {"email": email, "password": password}, format="json",
                                REMOTE_ADDR=ip)

    def failures(self, times, ip=ATTACKER):
        return [self.login(ip=ip).status_code for _ in range(times)]

    def test_five_failures_block_this_ip_thirty_minutes(self):
        self.assertEqual(self.failures(5), [401, 401, 401, 401, 429])
        res = self.login(PASSWORD)  # même le bon mot de passe, depuis l'IP de l'attaquant
        self.assertEqual(res.status_code, 429)
        self.assertIn("30 minute", res.json()["detail"])
        self.user.refresh_from_db()
        self.assertIsNone(self.user.locked_at)
        self.assertEqual(self.user.lock_seconds_remaining, 0)  # le compte, lui, n'est pas bloqué

    def test_owner_on_another_network_can_still_log_in(self):
        """Un attaquant qui connaît l'adresse email ne peut plus bloquer le vrai titulaire."""
        self.failures(5)
        self.assertEqual(self.login(PASSWORD, ip=OWNER).status_code, 200)

    def test_never_locked_automatically(self):
        for _ in range(4):  # 20 échecs, blocages successifs : jamais de verrouillage complet
            self.failures(5)
            User.objects.filter(pk=self.user.pk).update(login_locked_until=None)
            cache.clear()
        self.user.refresh_from_db()
        self.assertIsNone(self.user.locked_at)
        self.assertEqual(self.login(PASSWORD, ip=OWNER).status_code, 200)

    @override_settings(LOGIN_GLOBAL_MAX_FAILURES=10)
    def test_distributed_attack_blocks_account_temporarily(self):
        for n in range(5):  # 5 IP différentes, 2 essais chacune
            self.failures(2, ip=f"203.0.113.{n + 1}")
        res = self.login(PASSWORD, ip=OWNER)
        self.assertEqual(res.status_code, 429)
        self.user.refresh_from_db()
        self.assertGreater(self.user.lock_seconds_remaining, 29 * 60)
        self.assertIsNone(self.user.locked_at)

    def test_success_resets_counter(self):
        self.failures(4)
        self.assertEqual(self.login(PASSWORD).status_code, 200)
        self.assertEqual(self.failures(4), [401] * 4)

    def test_unknown_email_same_answers(self):
        statuses = [self.login(email="inconnu@example.com").status_code for _ in range(5)]
        self.assertEqual(statuses, [401, 401, 401, 401, 429])

    def test_admin_lock_refuses_password_and_closes_sessions(self):
        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        lockout.lock(self.user)
        res = self.login(PASSWORD, ip=OWNER)
        self.assertEqual((res.status_code, res.json()["code"]), (403, "ACCOUNT_LOCKED_HARD"))
        # Le jeton d'accès encore valide est refusé tout de suite.
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get(reverse("auth-me")).status_code, 401)
        self.client.credentials()
        # Le jeton de renouvellement ne sert plus à rien.
        res = self.client.post(reverse("auth-refresh"), {"refresh": str(refresh)}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_unlock_clears_ip_blocks(self):
        self.failures(5)
        lockout.unlock(self.user)
        self.assertEqual(self.login(PASSWORD).status_code, 200)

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

    def test_change_password_wrong_old_password_blocks_and_signs_out(self):
        refresh = RefreshToken.for_user(self.user)
        self.client.force_authenticate(self.user)
        url = reverse("auth-password-change")
        statuses = [self.client.post(url, {"old_password": "faux", "new_password": "Autre-Secret-2026"}, format="json").status_code
                    for _ in range(5)]
        self.assertEqual(statuses, [400, 400, 400, 400, 429])
        res = self.client.post(url, {"old_password": PASSWORD, "new_password": "Autre-Secret-2026"}, format="json")
        self.assertEqual(res.status_code, 429)
        # Session peut-être volée : tous les appareils sont déconnectés.
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(reverse("auth-refresh"), {"refresh": str(refresh)}, format="json").status_code, 401)


class DeactivatedAccountTests(APITestCase):
    def test_deactivated_account_cannot_refresh(self):
        cache.clear()
        user = User.objects.create_user("parti@example.com", PASSWORD, email_verified_at=timezone.now())
        refresh = RefreshToken.for_user(user)
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assertEqual(self.client.post(reverse("auth-refresh"), {"refresh": str(refresh)}, format="json").status_code, 401)


class DjangoAdminLockoutTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser("chef@example.com", PASSWORD)

    def test_admin_login_blocks_the_attacking_ip_only(self):
        url = reverse("admin:login")
        for _ in range(5):
            self.client.post(url, {"username": "chef@example.com", "password": "faux"}, REMOTE_ADDR=ATTACKER)
        self.client.post(url, {"username": "chef@example.com", "password": PASSWORD}, REMOTE_ADDR=ATTACKER)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.lock_seconds_remaining, 0)
        self.client.post(url, {"username": "chef@example.com", "password": PASSWORD}, REMOTE_ADDR=OWNER)
        self.assertIn("_auth_user_id", self.client.session)
