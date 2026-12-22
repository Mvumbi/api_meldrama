import re

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from .models import PasswordResetCode, User

PASSWORD = "Drama-Secret-2026"
NEW_PASSWORD = "Nouveau-Secret-2026"


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class AuthTests(APITestCase):
    def setUp(self):
        cache.clear()  # remet à zéro les limites de requêtes entre les tests

    def register(self, email="Jacques@Example.com"):
        return self.client.post(
            reverse("auth-register"), {"email": email, "password": PASSWORD, "full_name": "Jacques"}, format="json"
        )

    def test_register_returns_tokens_and_lowercases_email(self):
        res = self.register()
        self.assertEqual(res.status_code, 201)
        self.assertIn("access", res.data)
        self.assertEqual(res.data["user"]["email"], "jacques@example.com")
        self.assertFalse(res.data["user"]["subscription"]["is_active"])

    def test_register_duplicate_email_case_insensitive(self):
        self.register()
        res = self.register("JACQUES@example.com")
        self.assertEqual(res.status_code, 400)
        self.assertIn("email", res.data)

    def test_register_rejects_weak_password(self):
        res = self.client.post(reverse("auth-register"), {"email": "a@b.com", "password": "123"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_login_with_any_case(self):
        self.register()
        res = self.client.post(reverse("auth-login"), {"email": "JACQUES@example.COM", "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("refresh", res.data)
        self.assertEqual(res.data["user"]["email"], "jacques@example.com")

    def test_login_wrong_password(self):
        self.register()
        res = self.client.post(reverse("auth-login"), {"email": "jacques@example.com", "password": "faux"}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_account_locked_after_repeated_failures(self):
        self.register()
        url = reverse("auth-login")
        for _ in range(4):
            res = self.client.post(url, {"email": "jacques@example.com", "password": "faux"}, format="json")
            self.assertEqual(res.status_code, 401)
        res = self.client.post(url, {"email": "jacques@example.com", "password": "faux"}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["code"], "ACCOUNT_LOCKED")
        # Même le bon mot de passe est refusé pendant le blocage
        res = self.client.post(url, {"email": "JACQUES@example.com", "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertIn("Retry-After", res)

    def test_me_requires_auth_and_can_update(self):
        self.assertEqual(self.client.get(reverse("auth-me")).status_code, 401)
        token = self.register().data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        res = self.client.patch(reverse("auth-me"), {"phone": "+242061234567", "email": "autre@x.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["phone"], "+242061234567")
        self.assertEqual(res.data["email"], "jacques@example.com")  # l'email n'est pas modifiable ici

    def test_logout_blacklists_refresh(self):
        data = self.register().data
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        res = self.client.post(reverse("auth-logout"), {"refresh": data["refresh"]}, format="json")
        self.assertEqual(res.status_code, 205)
        self.client.credentials()
        res = self.client.post(reverse("auth-refresh"), {"refresh": data["refresh"]}, format="json")
        self.assertEqual(res.status_code, 401)

    # ------------------------------------------------ Réinitialisation

    def _request_code(self, email="jacques@example.com"):
        mail.outbox.clear()
        res = self.client.post(reverse("auth-password-reset"), {"email": email}, format="json")
        self.assertEqual(res.status_code, 200)
        return re.search(r"\b(\d{6})\b", mail.outbox[0].body).group(1) if mail.outbox else None

    def test_reset_unknown_email_same_response_no_email(self):
        res = self.client.post(reverse("auth-password-reset"), {"email": "inconnu@x.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_full_reset_flow_logs_out_everywhere(self):
        old_refresh = self.register().data["refresh"]
        code = self._request_code()
        self.assertIsNotNone(code)

        res = self.client.post(reverse("auth-password-reset-verify"),
                               {"email": "jacques@example.com", "code": code}, format="json")
        self.assertEqual(res.status_code, 200)

        res = self.client.post(reverse("auth-password-reset-confirm"),
                               {"email": "jacques@example.com", "code": code, "new_password": NEW_PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200)

        # Nouveau mot de passe OK, ancien refusé
        ok = self.client.post(reverse("auth-login"), {"email": "jacques@example.com", "password": NEW_PASSWORD}, format="json")
        self.assertEqual(ok.status_code, 200)
        ko = self.client.post(reverse("auth-login"), {"email": "jacques@example.com", "password": PASSWORD}, format="json")
        self.assertEqual(ko.status_code, 401)
        # Ancienne session révoquée
        res = self.client.post(reverse("auth-refresh"), {"refresh": old_refresh}, format="json")
        self.assertEqual(res.status_code, 401)
        # Le code ne peut pas resservir
        res = self.client.post(reverse("auth-password-reset-confirm"),
                               {"email": "jacques@example.com", "code": code, "new_password": "Encore-Autre-2026"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_code_blocked_after_max_attempts(self):
        self.register()
        code = self._request_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.client.post(reverse("auth-password-reset-verify"),
                             {"email": "jacques@example.com", "code": wrong}, format="json")
        res = self.client.post(reverse("auth-password-reset-verify"),
                               {"email": "jacques@example.com", "code": code}, format="json")
        self.assertEqual(res.status_code, 429)  # 5 codes faux : formulaire bloqué 30 min

    def test_new_request_invalidates_previous_code(self):
        self.register()
        first = self._request_code()
        cache.clear()  # une minute plus tard (délai minimal entre deux codes pour une même adresse)
        second = self._request_code()
        if first != second:
            res = self.client.post(reverse("auth-password-reset-verify"),
                                   {"email": "jacques@example.com", "code": first}, format="json")
            self.assertEqual(res.status_code, 400)
        self.assertEqual(PasswordResetCode.objects.filter(used_at__isnull=True).count(), 1)

    def test_reset_code_not_resent_within_a_minute(self):
        self.register()
        mail.outbox.clear()
        for _ in range(3):
            res = self.client.post(reverse("auth-password-reset"), {"email": "jacques@example.com"}, format="json")
            self.assertEqual(res.status_code, 200)  # réponse identique, mais un seul email envoyé
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("<html", mail.outbox[0].alternatives[0][0])  # version HTML jointe

    def test_change_password(self):
        data = self.register().data
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        res = self.client.post(reverse("auth-password-change"),
                               {"old_password": PASSWORD, "new_password": NEW_PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("access", res.data)
        self.assertTrue(User.objects.get().check_password(NEW_PASSWORD))
