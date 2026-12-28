"""Paiement par carte bancaire MaishaPay : page hébergée, vérification serveur, retour client, sécurité."""

import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.subscriptions.models import Plan
from apps.subscriptions.services import has_active_subscription

from .models import ProviderCall, Transaction
from .tests import KEYS, FakeResponse

CARD_KEYS = dict(
    KEYS,
    MAISHAPAY_PUBLIC_KEY="MP-SBPK-public-test",
    MAISHAPAY_SECRET_KEY="MP-SBSK-secret-test",
    MAISHAPAY_GATEWAY_MODE="0",
    MAISHAPAY_CALLBACK_URL="https://api.meldrama.com/api/payments/callback/maishapay/",
)


def lookup(tx, status="SUCCESS", amount=None, currency="USD", reference=None, channel="CARD"):
    return {
        "transaction_type": "C2B | Collect", "status_code": 200, "transactionStatus": status,
        "transactionId": 1234, "originatingTransactionId": reference or tx.public_id.hex,
        "order": {"cost": {"amount": amount if amount is not None else tx.amount / 100, "frais": 0.03,
                           "total": (tx.amount / 100) + 0.03, "currency": currency}},
        "paymentChannel": {"channel": channel, "provider": "VISA"},
    }


@override_settings(**CARD_KEYS)
class CardPaymentTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("carte@example.com", "Drama-Secret-2026", full_name="Awa Diallo")
        self.client.force_authenticate(self.user)
        self.plan = Plan.objects.get(code="weekly")

    def start(self, provider="VISA", response=None):
        sent = []

        def fake(req, timeout=None):
            sent.append(json.loads(req.data.decode()))
            ref = sent[-1]["transactionReference"]
            return FakeResponse(response or {
                "status_code": 202, "transactionId": 1234, "originatingTransactionId": ref,
                "transactionStatus": "PENDING", "transactionDescription": "Accepted",
                "paymentPage": "https://marchand.maishapay.online/api/collect/postRedirectionRequest/1234",
            }, 202)

        with mock.patch("apps.payments.maishapay.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(reverse("payment-checkout"), {
                "plan": "weekly", "method": "card", "card_provider": provider, "country": "FR",
                "card_first_name": "Awa Marie", "card_last_name": "N'Diaye",
            }, format="json")
        return res, sent

    def test_countries_announce_card(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertTrue(data["card"])
        self.assertEqual(data["card_currency"], "USD")
        self.assertEqual([p["code"] for p in data["card_providers"]], ["VISA", "MASTERCARD", "AMEX"])

    def test_card_checkout_in_dollars_any_country(self):
        res, sent = self.start()
        self.assertEqual(res.status_code, 201, res.content)
        body = sent[0]
        self.assertEqual(body["order"]["currency"], "USD")
        self.assertEqual(body["order"]["amount"], f"{self.plan.price_usd:.2f}")
        self.assertEqual(body["paymentChannel"], {
            "channel": "CARD", "provider": "VISA",
            "callbackUrl": f"https://api.meldrama.com/api/payments/callback/maishapay/{body['transactionReference']}/",
        })
        self.assertEqual(body["order"]["customerFirstname"], "Awa Marie")  # nom saisi, celui de la carte
        self.assertEqual(body["order"]["customerLastname"], "N'Diaye")
        self.assertEqual(body["gatewayMode"], "0")
        tx = Transaction.objects.get()
        self.assertEqual((tx.method, tx.currency, tx.amount, tx.gateway), ("card", "USD", int(self.plan.price_usd * 100), "maishapay"))
        self.assertEqual(res.json()["redirect_url"], "https://marchand.maishapay.online/api/collect/postRedirectionRequest/1234")
        self.assertAlmostEqual(res.json()["amount"], float(self.plan.price_usd))
        # Les clés ne sont jamais gardées dans les traces.
        call = ProviderCall.objects.get()
        self.assertEqual(call.request_body["secretApiKey"], "***")
        self.assertNotIn("MP-SBSK", json.dumps(call.request_body))

    def test_card_type_and_holder_required(self):
        res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "method": "card"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(set(res.json()) & {"card_provider", "card_first_name", "card_last_name"},
                         {"card_provider", "card_first_name", "card_last_name"})
        res = self.client.post(reverse("payment-checkout"), {
            "plan": "weekly", "method": "card", "card_provider": "VISA",
            "card_first_name": "Awa1", "card_last_name": "<script>",
        }, format="json")
        self.assertEqual(res.status_code, 400)

    def callback(self, tx, data):
        with mock.patch("apps.payments.maishapay.urllib.request.urlopen", return_value=FakeResponse(data)):
            return self.client.get(
                reverse("payment-callback-maishapay", args=[tx.public_id.hex]) + "?status=SUCCESS&transactionId=1234")

    def test_callback_verifies_then_grants_access(self):
        self.start()
        tx = Transaction.objects.get()
        res = self.callback(tx, lookup(tx))
        self.assertEqual(res.status_code, 302)
        self.assertIn(f"tx={tx.public_id}", res["Location"])
        tx.refresh_from_db()
        self.assertEqual(tx.status, "completed")
        self.assertEqual((tx.fees, tx.net_amount), (3, tx.amount))
        self.assertTrue(has_active_subscription(self.user))
        # Un second retour n'ajoute pas une deuxième période.
        self.callback(tx, lookup(tx))
        self.assertEqual(self.user.subscriptions.count(), 1)

    def test_query_params_are_never_trusted(self):
        self.start()
        tx = Transaction.objects.get()
        self.callback(tx, lookup(tx, status="PENDING"))  # l'adresse dit SUCCESS, l'API dit PENDING
        tx.refresh_from_db()
        self.assertEqual(tx.status, "pending")
        self.assertFalse(has_active_subscription(self.user))

    def test_refuses_wrong_amount_currency_or_reference(self):
        for bad in (dict(amount=0.10), dict(currency="CDF"), dict(reference="autre"), dict(channel="MOBILEMONEY")):
            Transaction.objects.all().delete()
            cache.clear()
            self.start()
            tx = Transaction.objects.get()
            self.callback(tx, lookup(tx, **bad))
            tx.refresh_from_db()
            self.assertEqual(tx.status, "failed", bad)
        self.assertFalse(has_active_subscription(self.user))

    def test_failed_card_redirects_to_error_page(self):
        self.start()
        tx = Transaction.objects.get()
        res = self.callback(tx, lookup(tx, status="FAILED"))
        self.assertTrue(res["Location"].startswith("https://meldrama.com/paiement/retour?annule=1"))

    def test_status_endpoint_rechecks_card(self):
        self.start()
        tx = Transaction.objects.get()
        with mock.patch("apps.payments.maishapay.urllib.request.urlopen", return_value=FakeResponse(lookup(tx))):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertEqual(res.json()["status"], "completed")

    def test_unknown_reference(self):
        res = self.client.get(reverse("payment-callback-maishapay", args=["0" * 32]))
        self.assertEqual(res.status_code, 302)

    @override_settings(MAISHAPAY_GATEWAY_MODE="1")
    def test_sandbox_key_refused_in_production(self):
        res, _ = self.start()
        self.assertEqual(res.status_code, 503)

    @override_settings(PAYMENT_REQUIRE_LIVE=True)
    def test_sandbox_payment_never_grants_access_in_production(self):
        """MaishaPay en mode bac à sable (0) sur un serveur de production : « SUCCESS » n'ouvre pas le Premium."""
        self.start()
        tx = Transaction.objects.get()
        self.callback(tx, lookup(tx))
        tx.refresh_from_db()
        self.assertEqual(tx.status, "failed")
        self.assertIn("mode test", tx.failure_reason)
        self.assertFalse(has_active_subscription(self.user))


    def test_late_success_after_expiry_grants_access(self):
        from datetime import timedelta

        from django.core.management import call_command
        from django.utils import timezone

        self.start()
        tx = Transaction.objects.get()
        Transaction.objects.filter(pk=tx.pk).update(created_at=timezone.now() - timedelta(hours=2))
        # MaishaPay encore « PENDING » après le délai : la transaction expire.
        with mock.patch("apps.payments.maishapay.urllib.request.urlopen", return_value=FakeResponse(lookup(tx, status="PENDING"))):
            call_command("sync_payments")
        tx.refresh_from_db()
        self.assertEqual(tx.status, "expired")
        self.assertFalse(has_active_subscription(self.user))
        # Plus tard, MaishaPay confirme le paiement : l'accès est ouvert quand même, une seule fois.
        Transaction.objects.filter(pk=tx.pk).update(last_checked_at=None)
        with mock.patch("apps.payments.maishapay.urllib.request.urlopen", return_value=FakeResponse(lookup(tx))):
            call_command("sync_payments")
            Transaction.objects.filter(pk=tx.pk).update(last_checked_at=None)
            call_command("sync_payments")
        tx.refresh_from_db()
        self.assertEqual(tx.status, "completed")
        self.assertEqual(self.user.subscriptions.count(), 1)

    def test_failed_card_is_never_reopened(self):
        self.start()
        tx = Transaction.objects.get()
        self.callback(tx, lookup(tx, status="FAILED"))
        self.callback(tx, lookup(tx))  # un faux « SUCCESS » après un échec n'ouvre rien
        tx.refresh_from_db()
        self.assertEqual(tx.status, "failed")
        self.assertFalse(has_active_subscription(self.user))
