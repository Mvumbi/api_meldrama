"""« Continuer avec Google » : vérification du jeton et règles de compte.

Les jetons sont de vrais JWT RS256 signés par une clé de test, vérifiés par le vrai code
(seuls les certificats « Google » sont remplacés par celui de la clé de test).
"""

import datetime
import time
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from google.auth import crypt, jwt
from rest_framework.test import APITestCase

from . import google_auth
from .models import SocialAccount

User = get_user_model()

WEB_ID = "web-123.apps.googleusercontent.com"
ANDROID_ID = "android-456.apps.googleusercontent.com"
KID = "test-key-1"


def _make_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
    )
    pem_key = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    pem_cert = cert.public_bytes(serialization.Encoding.PEM).decode()
    return pem_key, pem_cert


PEM_KEY, PEM_CERT = _make_key()
OTHER_KEY, _ = _make_key()


def make_token(sub="g-1", email="ami@gmail.com", aud=WEB_ID, iss="https://accounts.google.com",
               email_verified=True, exp_delta=3600, name="Ami Test", key=PEM_KEY):
    now = int(time.time())
    payload = {"iss": iss, "aud": aud, "sub": sub, "email": email, "email_verified": email_verified,
               "name": name, "iat": now, "exp": now + exp_delta}
    signer = crypt.RSASigner.from_string(key, key_id=KID)
    return jwt.encode(signer, payload).decode()


@override_settings(GOOGLE_CLIENT_IDS=[WEB_ID, ANDROID_ID], EMAIL_VERIFICATION_REQUIRED=True)
class GoogleAuthTests(APITestCase):
    url = "/api/auth/google/"

    def setUp(self):
        cache.clear()
        patcher = mock.patch.object(google_auth, "_fetch_certs", return_value={KID: PEM_CERT})
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, token):
        return self.client.post(self.url, {"credential": token}, format="json")

    def test_new_account_created_verified_without_password(self):
        res = self.post(make_token())
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data["created"])
        self.assertIn("access", res.data)
        user = User.objects.get(email="ami@gmail.com")
        self.assertIsNotNone(user.email_verified_at)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.full_name, "Ami Test")
        self.assertEqual(res.data["user"]["auth_providers"], ["google"])
        self.assertFalse(res.data["user"]["has_password"])
        self.assertTrue(SocialAccount.objects.filter(user=user, uid="g-1").exists())
        self.assertEqual([m.to for m in mail.outbox if "Bienvenue" in m.subject], [["ami@gmail.com"]])

    def test_no_welcome_on_next_login(self):
        self.post(make_token())
        mail.outbox.clear()
        self.post(make_token())
        self.assertFalse(any("Bienvenue" in m.subject for m in mail.outbox))

    def test_second_login_finds_account_by_google_id(self):
        self.post(make_token())
        res = self.post(make_token(email="nouvelle@gmail.com"))  # l'email Google a changé, même compte
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data["created"])
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(SocialAccount.objects.get().email, "nouvelle@gmail.com")

    def test_android_client_id_accepted(self):
        self.assertEqual(self.post(make_token(aud=ANDROID_ID)).status_code, 201)

    def test_links_existing_verified_account_and_keeps_password(self):
        user = User.objects.create_user(email="ami@gmail.com", password="MotDePasse!2026")
        user.email_verified_at = timezone.now()
        user.save()
        res = self.post(make_token())
        self.assertEqual(res.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password("MotDePasse!2026"))
        self.assertEqual(res.data["user"]["auth_providers"], ["google"])

    def test_unverified_account_loses_password_chosen_by_someone_else(self):
        user = User.objects.create_user(email="ami@gmail.com", password="ChoisiParUnPirate1")
        res = self.post(make_token())
        self.assertEqual(res.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        self.assertIsNotNone(user.email_verified_at)

    def test_rejected_tokens(self):
        cases = {
            "mauvais destinataire": make_token(aud="autre.apps.googleusercontent.com"),
            "expiré": make_token(exp_delta=-600),
            "email non confirmé": make_token(email_verified=False),
            "mauvais émetteur": make_token(iss="https://pirate.example.com"),
            "mauvaise signature": make_token(key=OTHER_KEY),
            "n'importe quoi": "abc.def.ghi",
        }
        for label, token in cases.items():
            with self.subTest(label):
                res = self.post(token)
                self.assertEqual(res.status_code, 400, label)
                self.assertNotIn("access", res.data)
        self.assertEqual(User.objects.count(), 0)

    def test_locked_account_refused(self):
        user = User.objects.create_user(email="ami@gmail.com", password="x" * 12)
        user.email_verified_at = timezone.now()
        user.locked_at = timezone.now()
        user.save()
        res = self.post(make_token())
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["code"], "ACCOUNT_LOCKED_HARD")
        self.assertNotIn("access", res.data)
        self.assertFalse(SocialAccount.objects.exists())

    def test_inactive_account_refused(self):
        User.objects.create_user(email="ami@gmail.com", password="x" * 12, is_active=False,
                                 email_verified_at=timezone.now())
        self.assertEqual(self.post(make_token()).status_code, 403)

    @override_settings(GOOGLE_CLIENT_IDS=[])
    def test_disabled_when_not_configured(self):
        self.assertEqual(self.post(make_token()).status_code, 503)

    def test_certificates_cached(self):
        self.post(make_token())
        self.post(make_token())
        self.assertEqual(self.fetch.call_count, 1)

    def test_google_user_cannot_use_change_password(self):
        token = self.post(make_token()).data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        res = self.client.post("/api/auth/password/change/", {"old_password": "x", "new_password": "Nouveau!2026x"},
                               format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "NO_PASSWORD")
        user = User.objects.get()
        self.assertEqual(user.failed_login_attempts, 0)
