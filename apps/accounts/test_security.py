"""Inscription protégée (confirmation par email, robots, adresses jetables) et bouclier anti-scan."""

from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User

PASSWORD = "Drama-Secret-2026"


def code_from(message):
    return next(line.strip() for line in message.body.splitlines() if line.strip().isdigit() and len(line.strip()) == 6)


@override_settings(EMAIL_VERIFICATION_REQUIRED=True)
class VerificationTests(APITestCase):
    def setUp(self):
        cache.clear()

    def register(self, email="awa@example.com", **extra):
        return self.client.post(reverse("auth-register"), {"email": email, "password": PASSWORD, "full_name": "Awa", **extra}, format="json")

    def test_register_sends_code_and_no_tokens(self):
        res = self.register()
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.json()["verification_required"])
        self.assertNotIn("access", res.json())
        self.assertEqual(len(mail.outbox), 1)
        user = User.objects.get(email="awa@example.com")
        self.assertIsNone(user.email_verified_at)

    def test_verify_then_logged_in(self):
        self.register()
        code = code_from(mail.outbox[0])
        res = self.client.post(reverse("auth-register-verify"), {"email": "awa@example.com", "code": code}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("access", res.json())
        user = User.objects.get(email="awa@example.com")
        self.assertIsNotNone(user.email_verified_at)
        self.assertIsNotNone(user.last_login)  # l'inscription compte comme une connexion
        # Le même code ne sert qu'une fois.
        res = self.client.post(reverse("auth-register-verify"), {"email": "awa@example.com", "code": code}, format="json")
        self.assertEqual(res.status_code, 400)
        # Mail de bienvenue envoyé une seule fois, après la confirmation (jamais avant).
        subjects = [m.subject for m in mail.outbox]
        self.assertEqual(sum("Bienvenue" in s for s in subjects), 1)
        welcome = next(m for m in mail.outbox if "Bienvenue" in m.subject)
        self.assertIn("https://meldrama.com", welcome.body)
        self.assertIn("Commencer à regarder", welcome.alternatives[0][0])

    def test_no_welcome_before_confirmation(self):
        self.register()
        self.assertFalse(any("Bienvenue" in m.subject for m in mail.outbox))

    def test_wrong_code_and_attempt_limit(self):
        self.register()
        code = code_from(mail.outbox[0])
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.client.post(reverse("auth-register-verify"), {"email": "awa@example.com", "code": wrong}, format="json")
        res = self.client.post(reverse("auth-register-verify"), {"email": "awa@example.com", "code": code}, format="json")
        self.assertEqual(res.status_code, 429)  # 5 codes faux : formulaire bloqué 30 min  # code bloqué après 5 erreurs

    def test_login_refused_until_verified(self):
        self.register()
        cache.clear()
        res = self.client.post(reverse("auth-login"), {"email": "awa@example.com", "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], "EMAIL_NOT_VERIFIED")
        self.assertNotIn("access", res.json())
        self.assertIsNone(User.objects.get(email="awa@example.com").last_login)
        # Mauvais mot de passe : message générique, rien sur la confirmation.
        res = self.client.post(reverse("auth-login"), {"email": "awa@example.com", "password": "mauvais-mdp"}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_existing_email_not_revealed(self):
        User.objects.create_user("deja@example.com", PASSWORD, email_verified_at=timezone.now())
        res = self.register("deja@example.com")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.json()["verification_required"])
        self.assertEqual(mail.outbox[0].subject, "Tu as déjà un compte MelDrama")
        self.assertTrue(User.objects.get(email="deja@example.com").check_password(PASSWORD))

    def test_honeypot_creates_nothing(self):
        res = self.register("robot@example.com", website="http://spam.example")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(User.objects.filter(email="robot@example.com").exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_disposable_email_refused(self):
        for email in ("x@yopmail.com", "x@sub.mailinator.com"):
            res = self.register(email)
            self.assertEqual(res.status_code, 400)
            self.assertIn("email", res.json())

    def test_register_rate_limited_per_ip(self):
        statuses = [self.register(f"user{i}@example.com").status_code for i in range(7)]
        self.assertIn(429, statuses)

    def test_resend_is_generic(self):
        res = self.client.post(reverse("auth-register-resend"), {"email": "inconnu@example.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_purge_unverified(self):
        self.register()
        User.objects.filter(email="awa@example.com").update(date_joined=timezone.now() - timedelta(hours=49))
        keep = User.objects.create_user("ok@example.com", PASSWORD, email_verified_at=timezone.now())
        User.objects.filter(pk=keep.pk).update(date_joined=timezone.now() - timedelta(days=10))
        call_command("purge_unverified_accounts")
        self.assertFalse(User.objects.filter(email="awa@example.com").exists())
        self.assertTrue(User.objects.filter(email="ok@example.com").exists())


class ShieldTests(TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(SHIELD_MAX_STRIKES=3)
    def test_scan_paths_404_then_ban(self):
        ip = {"REMOTE_ADDR": "41.243.10.7"}
        for path in ("/.env", "/wp-admin/install.php", "/.git/config"):
            res = self.client.get(path, **ip)
            self.assertEqual(res.status_code, 404)
            self.assertEqual(res.content, b"")
        self.assertEqual(self.client.get("/api/catalog/home/", **ip).status_code, 403)  # bloquée
        # Une autre IP n'est pas touchée.
        self.assertNotEqual(self.client.get("/api/catalog/home/", REMOTE_ADDR="41.243.10.8").status_code, 403)

    def test_local_proxy_never_banned(self):
        for _ in range(10):
            self.client.get("/phpmyadmin/", REMOTE_ADDR="127.0.0.1")
        self.assertNotEqual(self.client.get("/api/catalog/home/", REMOTE_ADDR="127.0.0.1").status_code, 403)

    @override_settings(SHIELD_MAX_STRIKES=3, REST_FRAMEWORK={**__import__("django.conf", fromlist=["x"]).settings.REST_FRAMEWORK, "NUM_PROXIES": 1})
    def test_fake_local_ip_in_header_is_not_protected(self):
        """Un attaquant qui annonce « 127.0.0.1 » dans X-Forwarded-For est banni comme n'importe qui."""
        fake = {"REMOTE_ADDR": "127.0.0.1", "HTTP_X_FORWARDED_FOR": "127.0.0.1"}
        for path in ("/.env", "/wp-admin/install.php", "/.git/config"):
            self.client.get(path, **fake)
        self.assertEqual(self.client.get("/api/catalog/home/", **fake).status_code, 403)

    def test_normal_paths_untouched(self):
        self.assertFalse(__import__("config.shield", fromlist=["x"]).is_scan("/api/admin/transactions/export.csv"))
        self.assertFalse(__import__("config.shield", fromlist=["x"]).is_scan("/media/series/covers/a.webp"))
