"""Paiements : outils de test partagés et règles communes (pays, anti-abus, historique des anciens prestataires).

Les parcours de chaque prestataire sont testés à part : test_chariow.py (Mobile Money) et test_maishapay.py (carte).
"""

import json
import urllib.error
from datetime import timedelta
from io import BytesIO

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.subscriptions.models import Plan

from .models import Transaction, TransactionEvent

KEYS = dict(
    PAYMENT_ASYNC_PROCESSING=False,
    PAYMENT_SUCCESS_URL="https://meldrama.com/paiement/retour",
    PAYMENT_ERROR_URL="https://meldrama.com/paiement/retour?annule=1",
    # Les tests utilisent des clés de test : le garde-fou « production » est testé à part.
    PAYMENT_REQUIRE_LIVE=False,
)


class FakeResponse:
    def __init__(self, data, status=200):
        self.status = status
        self._data = json.dumps(data).encode()

    def read(self, *_):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def http_error(status, code, message="Erreur"):
    body = json.dumps({"error": {"type": "invalid_request_error", "code": code, "message": message}}).encode()
    return urllib.error.HTTPError("https://api.example.com", status, message, {}, BytesIO(body))


@override_settings(**KEYS)
class PaymentTestCase(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("fan@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(self.user)
        self.plan = Plan.objects.get(code="weekly")

    def legacy_tx(self, gateway="reeserva", status=Transaction.STATUS_PENDING, **extra):
        """Transaction d'un ancien prestataire retiré (Reeserva, Monerails), restée dans l'historique."""
        return Transaction.objects.create(
            user=self.user, plan=self.plan, method=Transaction.METHOD_MOBILE_MONEY, gateway=gateway,
            amount=500, currency="XAF", **{"reference": "pay_ancien", "status": status, **extra},
        )


class CountriesTests(PaymentTestCase):
    def test_active_countries_without_operators(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertEqual((data["checkout_flow"], data["mobile_money_flow"]), ("partner", "partner"))
        self.assertTrue(data["countries"])
        self.assertTrue(all(c["operators"] == [] for c in data["countries"]))


class RemovedProvidersTests(PaymentTestCase):
    """Reeserva et Monerails sont retirés : plus aucune adresse ne leur répond."""

    def test_old_webhooks_are_gone(self):
        self.client.force_authenticate(None)
        for path in ("/api/payments/webhook/reeserva/", "/api/payments/webhook/monerails/"):
            self.assertEqual(self.client.post(path, {}, format="json").status_code, 404, path)

    def test_old_cancel_and_retry_are_gone(self):
        tx = self.legacy_tx()
        for action in ("cancel", "retry"):
            self.assertEqual(self.client.post(f"/api/payments/{tx.public_id}/{action}/").status_code, 404, action)

    def test_old_transaction_still_readable_without_any_call(self):
        tx = self.legacy_tx(status=Transaction.STATUS_COMPLETED, phone="242061234567")
        res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual((data["status"], data["flow"], data["phone"], data["can_retry"]), ("completed", "redirect", None, False))

    def test_old_open_transaction_expires_without_call(self):
        tx = self.legacy_tx(gateway="monerails")
        Transaction.objects.filter(pk=tx.pk).update(created_at=timezone.now() - timedelta(hours=3))
        from .services import expire_stale

        self.assertEqual(expire_stale(), 1)
        tx.refresh_from_db()
        self.assertEqual(tx.status, Transaction.STATUS_EXPIRED)
        self.assertTrue(TransactionEvent.objects.filter(transaction=tx, type=TransactionEvent.EXPIRED).exists())

    def test_direct_mobile_money_request_goes_to_partner_page(self):
        """Une ancienne app qui demande encore « mobile_money » est envoyée vers Chariow (ici non configuré)."""
        res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "method": "mobile_money"}, format="json")
        self.assertEqual((res.status_code, res.json()["code"]), (503, "NOT_CONFIGURED"))
        self.assertFalse(Transaction.objects.exists())


class AbuseTests(PaymentTestCase):
    @override_settings(MAISHAPAY_PUBLIC_KEY="MP-SBPK-x", MAISHAPAY_SECRET_KEY="MP-SBSK-x", PAYMENT_MAX_OPEN_PER_USER=3,
                       MAISHAPAY_CALLBACK_URL="https://api.meldrama.com/api/payments/callback/maishapay/")
    def test_too_many_open_payments(self):
        for _ in range(3):
            self.legacy_tx(gateway="maishapay", reference="")
        res = self.client.post(reverse("payment-checkout"), {
            "plan": "weekly", "method": "card", "card_provider": "VISA", "card_first_name": "Awa", "card_last_name": "Diallo",
        }, format="json")
        self.assertEqual((res.status_code, res.json()["code"]), (429, "TOO_MANY_PENDING"))

    def test_other_user_cannot_see_transaction(self):
        tx = self.legacy_tx()
        other = User.objects.create_user("autre@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(reverse("payment-status", args=[tx.public_id])).status_code, 404)

    def test_login_required(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(reverse("payment-checkout"), {"plan": "weekly"}, format="json").status_code, 401)
