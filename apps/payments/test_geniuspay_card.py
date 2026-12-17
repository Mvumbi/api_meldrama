"""Paiement par carte bancaire via GeniusPay : page sécurisée, webhook signé, vérification serveur."""

import hashlib
import hmac
import json
import time
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.subscriptions.models import Plan
from apps.subscriptions.pricing import local_amount
from apps.subscriptions.services import has_active_subscription

from .models import ProviderCall, Transaction, WebhookEvent
from .tests import KEYS, FakeResponse

WHSEC = "whsec_test_geniuspay"
GP_KEYS = dict(
    KEYS,
    CARD_PROVIDER="geniuspay",
    MOBILE_MONEY_PROVIDER="geniuspay",
    GENIUSPAY_API_KEY="pk_live_test_key",
    GENIUSPAY_API_SECRET="sk_live_test_secret",
    GENIUSPAY_WEBHOOK_SECRET=WHSEC,
)


def gp(data, status=200):
    return FakeResponse({"success": True, "data": data}, status)


@override_settings(**GP_KEYS)
class GeniusPayCardTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("carte@example.com", "Drama-Secret-2026", full_name="Awa Diallo")
        self.client.force_authenticate(self.user)
        self.plan = Plan.objects.get(code="weekly")
        self.amount = local_amount(self.plan.price_usd, currency="XOF")

    def start(self):
        sent = []

        def fake(req, timeout=None):
            sent.append((req, json.loads(req.data.decode())))
            return gp({"reference": "MTX-001", "status": "pending", "environment": "live",
                       "checkout_url": "https://pay.geniuspay.ci/checkout/MTX-001", "amount": self.amount})

        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "method": "card"}, format="json")
        return res, sent

    def lookup(self, status="completed", **extra):
        tx = Transaction.objects.get()
        return {"reference": "MTX-001", "status": status, "amount": self.amount, "currency": "XOF",
                "environment": "live", "external_reference": str(tx.public_id), "fees": 30, **extra}

    def test_options_announce_geniuspay_card_without_details(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertTrue(data["card"])
        self.assertEqual((data["card_provider"], data["card_currency"], data["card_details_required"]), ("geniuspay", "XOF", False))
        self.assertEqual(data["card_providers"], [])

    def test_checkout_no_card_type_needed(self):
        res, sent = self.start()
        self.assertEqual(res.status_code, 201, res.content)
        req, body = sent[0]
        self.assertEqual((body["payment_method"], body["currency"], body["amount"]), ("card", "XOF", self.amount))
        self.assertEqual(body["success_url"], "https://meldrama.com/paiement/retour")
        self.assertEqual(req.get_header("Idempotency-key"), body["external_reference"])
        self.assertEqual(res.json()["redirect_url"], "https://pay.geniuspay.ci/checkout/MTX-001")
        tx = Transaction.objects.get()
        self.assertEqual((tx.gateway, tx.method, tx.currency, tx.reference), ("geniuspay", "card", "XOF", "MTX-001"))
        self.assertNotIn("sk_live", json.dumps(ProviderCall.objects.first().request_body))

    def test_status_check_grants_access_once(self):
        self.start()
        tx = Transaction.objects.get()
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(self.lookup())):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertEqual(res.json()["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))
        tx.refresh_from_db()
        self.assertEqual((tx.fees, tx.net_amount), (30, self.amount - 30))

    def test_refuses_wrong_amount_currency_or_sandbox(self):
        for bad in (dict(amount=100), dict(currency="USD"), dict(environment="sandbox"), dict(external_reference="autre")):
            Transaction.objects.all().delete()
            cache.clear()
            self.start()
            tx = Transaction.objects.get()
            with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(self.lookup(**bad))):
                self.client.get(reverse("payment-status", args=[tx.public_id]))
            tx.refresh_from_db()
            self.assertEqual(tx.status, "failed", bad)
        self.assertFalse(has_active_subscription(self.user))

    def webhook(self, payload, secret=WHSEC):
        raw = json.dumps(payload).encode()
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        return self.client.generic("POST", reverse("payment-webhook-geniuspay"), raw, content_type="application/json",
                                   HTTP_X_WEBHOOK_TIMESTAMP=ts, HTTP_X_WEBHOOK_SIGNATURE=sig)

    def test_signed_webhook_rechecks_api(self):
        self.start()
        tx = Transaction.objects.get()
        payload = {"id": "evt_1", "event": "payment.success",
                   "data": {"reference": "MTX-001", "status": "completed", "environment": "live",
                            "metadata": {"transaction_id": str(tx.public_id)}}}
        # Le webhook dit « completed » mais l'API dit « pending » : on croit l'API.
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(self.lookup(status="pending"))):
            self.assertEqual(self.webhook(payload).status_code, 200)
        tx.refresh_from_db()
        self.assertEqual(tx.status, "pending")
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(self.lookup())):
            payload["id"] = "evt_2"
            self.webhook(payload)
        tx.refresh_from_db()
        self.assertEqual(tx.status, "completed")

    def test_bad_signature_rejected(self):
        res = self.webhook({"event": "payment.success", "data": {}}, secret="whsec_faux")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(WebhookEvent.objects.get().status, "rejected")

    def test_late_success_after_expiry(self):
        from datetime import timedelta

        from django.core.management import call_command
        from django.utils import timezone

        self.start()
        tx = Transaction.objects.get()
        Transaction.objects.filter(pk=tx.pk).update(created_at=timezone.now() - timedelta(days=2))
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(self.lookup(status="pending"))):
            call_command("sync_payments")
        tx.refresh_from_db()
        self.assertEqual(tx.status, "expired")
        Transaction.objects.filter(pk=tx.pk).update(last_checked_at=None)
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(self.lookup())):
            call_command("sync_payments")
        tx.refresh_from_db()
        self.assertEqual(tx.status, "completed")


@override_settings(**GP_KEYS)
class GeniusPayMobileMoneyTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("momo@example.com", "Drama-Secret-2026", full_name="Jean Momo")
        self.client.force_authenticate(self.user)
        self.plan = Plan.objects.get(code="weekly")
        self.amount = local_amount(self.plan.price_usd, currency="XOF")

    def checkout(self, country):
        sent = []

        def fake(req, timeout=None):
            sent.append(json.loads(req.data.decode()))
            return gp({"reference": "MTX-MM1", "status": "pending", "environment": "live",
                       "checkout_url": "https://pay.geniuspay.ci/checkout/MTX-MM1"})

        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "method": "mobile_money",
                                                                 "country": country}, format="json")
        return res, sent

    def test_countries_from_geniuspay(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertEqual(data["provider"], "geniuspay")
        self.assertEqual(data["mobile_money_currency"], "XOF")
        self.assertTrue(data["countries"])

    def test_mobile_money_hosted_page_in_xof(self):
        code = self.client.get(reverse("payment-countries")).json()["countries"][0]["code"]
        res, sent = self.checkout(code)
        self.assertEqual(res.status_code, 201, res.content)
        body = sent[0]
        self.assertNotIn("payment_method", body)  # la page GeniusPay propose les opérateurs du pays
        self.assertEqual((body["currency"], body["amount"], body["country"]), ("XOF", self.amount, code))
        tx = Transaction.objects.get()
        self.assertEqual((tx.gateway, tx.method, tx.currency), ("geniuspay", "mobile_money", "XOF"))
        lookup = {"reference": "MTX-MM1", "status": "completed", "amount": self.amount, "currency": "XOF",
                  "environment": "live", "external_reference": str(tx.public_id)}
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=gp(lookup)):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertEqual(res.json()["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))

    def test_unknown_country_refused(self):
        res, sent = self.checkout("ZZ")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(sent, [])
