"""Paiement par la page sécurisée Chariow : un clic sur l'offre, redirection, retour, vérification serveur."""

import hashlib
import hmac
import json
import urllib.error
from datetime import timedelta
from io import BytesIO
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.subscriptions.models import Plan
from apps.subscriptions.services import has_active_subscription

from . import chariow
from .models import ProviderCall, Transaction, WebhookEvent
from .services import recheck_late_card_payments
from .tests import KEYS, FakeResponse

PULSE_SECRET = "whsec_chariow_test_secret"
PRODUCTS = {"weekly": "prd_week1234", "monthly": "prd_month1234", "yearly": "prd_year1234"}
CHARIOW_KEYS = dict(
    KEYS,
    CHARIOW_API_KEY="sk_test_chariow_abc123",
    CHARIOW_PULSE_SECRET=PULSE_SECRET,
    CHARIOW_PRODUCTS=",".join(f"{k}={v}" for k, v in PRODUCTS.items()),
    CHARIOW_CURRENCY="USD",
    CHARIOW_PAYMENT_CURRENCY="",
)
SALE_ID = "SALE45B8DINH7N5JNS2"  # format réel des ventes Chariow


def sale(tx, status="completed", amount=None, currency="USD", product=None, sale_id=SALE_ID, revoked=False):
    value = amount if amount is not None else tx.amount / 100
    return {"data": {
        "id": sale_id, "status": status, "is_access_revoked": revoked,
        "amount": {"value": value, "currency": currency, "formatted": f"${value}"},
        "product": {"id": product or PRODUCTS[tx.plan.code], "name": "MelDrama"},
        "customer": {"email": "awa@example.com", "phone": "+242061234567"},
        "payment": {"status": "success" if status in ("completed", "settled") else "pending",
                    "gateway": "pawapay", "method": "mobile_money"},
        "settlement": {"service_fee": {"value": 0.05, "currency": currency}},
    }}


def signed(body, secret=PULSE_SECRET):
    raw = json.dumps(body).encode()
    return raw, "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


@override_settings(**CHARIOW_KEYS)
class ChariowTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            "awa@example.com", "Drama-Secret-2026", full_name="Awa Marie Diallo", phone="+242061234567",
        )
        self.client.force_authenticate(self.user)
        self.plan = Plan.objects.get(code="weekly")

    def fake(self, routes, sent):
        def handler(req, timeout=None):
            url = req.full_url
            sent.append({"url": url, "method": req.get_method(), "body": json.loads(req.data.decode()) if req.data else None,
                         "auth": req.get_header("Authorization")})
            for key, value in routes.items():
                if key in url:
                    if isinstance(value, Exception):
                        raise value
                    return FakeResponse(value(sent[-1]) if callable(value) else value)
            raise AssertionError(f"URL inattendue : {url}")
        return handler

    def start(self, payload=None, routes=None):
        sent = []
        default = {"/checkout": {"message": "ok", "data": {
            "step": "payment",
            "purchase": {"id": SALE_ID, "status": "awaiting_payment"},
            "payment": {"checkout_url": "https://pay.chariow.com/c/xyz?sig=secret", "transaction_id": "trx_1"},
        }}}
        with mock.patch("apps.payments.chariow.urllib.request.urlopen", side_effect=self.fake(routes or default, sent)):
            res = self.client.post(reverse("payment-checkout"), payload or {"plan": "weekly"}, format="json")
        return res, sent

    def confirm(self, tx, data):
        sent = []
        with mock.patch("apps.payments.chariow.urllib.request.urlopen", side_effect=self.fake({"/sales/": data}, sent)):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        return res, sent

    def pulse(self, body, data=None, delivery="dlv_1", secret=PULSE_SECRET):
        raw, sig = signed(body, secret)
        sent = []
        routes = {"/sales/": data} if data else {}
        with mock.patch("apps.payments.chariow.urllib.request.urlopen", side_effect=self.fake(routes, sent)):
            self.client.force_authenticate(None)
            res = self.client.post(
                reverse("payment-webhook-chariow"), raw, content_type="application/json",
                HTTP_X_CHARIOW_SIGNATURE=sig, HTTP_X_PULSE_DELIVERY_ID=delivery, HTTP_X_PULSE_EVENT=body.get("event", ""),
            )
            self.client.force_authenticate(self.user)
        return res, sent

    # ------------------------------------------------------------------ Lancement

    def test_countries_announce_partner_flow(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertEqual(data["checkout_flow"], "partner")
        self.assertEqual(data["partner_name"], "Chariow")

    def test_one_click_checkout_redirects_to_chariow(self):
        res, sent = self.start()
        self.assertEqual(res.status_code, 201, res.content)
        body = sent[0]["body"]
        tx = Transaction.objects.get()
        self.assertEqual(sent[0]["auth"], "Bearer sk_test_chariow_abc123")
        self.assertEqual(body["product_id"], "prd_week1234")
        self.assertEqual(body["phone"], {"number": "061234567", "country_code": "CG"})
        self.assertEqual((body["first_name"], body["last_name"]), ("Awa", "Marie Diallo"))
        self.assertEqual(body["redirect_url"], f"https://meldrama.com/paiement/retour?tx={tx.public_id}&mode=partner")
        self.assertEqual(body["custom_metadata"]["transaction_id"], str(tx.public_id))
        self.assertNotIn("payment_currency", body)
        self.assertEqual((tx.method, tx.gateway, tx.reference, tx.currency), ("partner", "chariow", SALE_ID, "USD"))
        self.assertEqual(tx.amount, int(self.plan.price_usd * 100))
        data = res.json()
        self.assertEqual(data["redirect_url"], "https://pay.chariow.com/c/xyz?sig=secret")
        self.assertEqual(data["partner"], "Chariow")
        self.assertEqual(data["flow"], "redirect")
        # Rien de personnel ni de lien signé dans les traces.
        call = json.dumps(ProviderCall.objects.get().request_body) + json.dumps(ProviderCall.objects.get().response_body)
        self.assertNotIn("awa@example.com", call)
        self.assertNotIn("061234567", call)
        self.assertNotIn("sig=secret", call)

    def test_phone_required_once_then_saved(self):
        self.user.phone = ""
        self.user.save()
        res, sent = self.start()
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "PHONE_REQUIRED")
        self.assertEqual(sent, [])
        res, sent = self.start({"plan": "weekly", "country": "CG", "phone": "06 123 45 67"})
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(sent[0]["body"]["phone"], {"number": "061234567", "country_code": "CG"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, "+242061234567")

    def test_same_client_reference_returns_same_transaction(self):
        res1, _ = self.start({"plan": "weekly", "client_reference": "ref-12345678"})
        res2, sent = self.start({"plan": "weekly", "client_reference": "ref-12345678"})
        self.assertEqual(res1.json()["id"], res2.json()["id"])
        self.assertEqual(sent, [])

    def test_provider_error_returns_503_not_502(self):
        err = urllib.error.HTTPError("https://api.chariow.com", 500, "boom", {}, BytesIO(b'{"message":"Server error"}'))
        res, _ = self.start(routes={"/checkout": err})
        self.assertEqual(res.status_code, 503)
        self.assertEqual(Transaction.objects.get().status, Transaction.STATUS_FAILED)

    def test_unconfigured_product_is_refused(self):
        with override_settings(CHARIOW_PRODUCTS="weekly=prd_week1234"):
            res, sent = self.start({"plan": "monthly"})
        self.assertEqual(res.status_code, 503)
        self.assertEqual(sent, [])

    @override_settings(CHARIOW_API_KEY="")
    def test_no_partner_when_chariow_not_configured(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertEqual((data["checkout_flow"], data["partner_name"]), ("partner", None))

    # ------------------------------------------------------------------ Garde-fou production

    @override_settings(PAYMENT_REQUIRE_LIVE=True)
    def test_test_key_never_grants_access_in_production(self):
        """Clé sk_test_ sur un serveur de production : la vente « payée » n'ouvre pas le Premium."""
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx))
        self.assertEqual(res.json()["status"], "failed")
        tx.refresh_from_db()
        self.assertIn("mode test", tx.failure_reason)
        self.assertFalse(has_active_subscription(self.user))

    @override_settings(PAYMENT_REQUIRE_LIVE=True, CHARIOW_API_KEY="sk_live_chariow_abc123")
    def test_live_key_grants_access_in_production(self):
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx))
        self.assertEqual(res.json()["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))

    # ------------------------------------------------------------------ Confirmation

    def test_return_page_polling_grants_once(self):
        self.start()
        tx = Transaction.objects.get()
        res, sent = self.confirm(tx, sale(tx))
        self.assertEqual(res.json()["status"], "completed")
        self.assertTrue(sent[0]["url"].endswith(f"/sales/{SALE_ID}"))
        self.assertTrue(has_active_subscription(self.user))
        tx.refresh_from_db()
        end = tx.subscription.end_at
        # Une Pulse arrivée ensuite ne prolonge pas une seconde fois.
        self.pulse({"event": "successful.sale", "sale": {"id": SALE_ID}}, sale(tx))
        tx.refresh_from_db()
        self.assertEqual(tx.subscription.end_at, end)
        self.assertEqual(self.user.subscriptions.count(), 1)

    def test_awaiting_payment_stays_pending(self):
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx, status="awaiting_payment"))
        self.assertEqual(res.json()["status"], "pending")
        self.assertFalse(has_active_subscription(self.user))

    def test_wrong_product_or_amount_is_refused(self):
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx, product="prd_other999"))
        self.assertEqual(res.json()["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))

    def test_lower_amount_is_refused(self):
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx, amount=0.10))
        self.assertEqual(res.json()["status"], "failed")
        tx.refresh_from_db()
        self.assertIn("Montant", tx.failure_reason)

    def test_store_in_cdf_converts_price(self):
        """Boutique Chariow en francs congolais (vente réelle) : prix comparé dans la devise de la vente."""
        from apps.subscriptions.pricing import local_amount

        self.start()
        tx = Transaction.objects.get()
        expected = local_amount(tx.amount_usd, None, "CDF")
        data = sale(tx, currency="CDF", amount=expected)
        data["data"]["payment"]["method"] = {"name": "Orange Money", "icon_url": "https://x/y.svg"}
        data["data"]["payment"]["gateway"] = "orqex"
        res, _ = self.confirm(tx, data)
        self.assertEqual(res.json()["status"], "completed", res.content)
        tx.refresh_from_db()
        self.assertEqual((tx.currency, tx.amount, tx.amount_received), ("CDF", expected, expected))
        self.assertEqual(tx.provider_gateway, "chariow:orqex")
        self.assertTrue(has_active_subscription(self.user))

    @override_settings(CHARIOW_CURRENCY="CDF")
    def test_fees_and_net_from_settlement(self):
        """Vente réelle : 2 400 payés, 192 de frais de paiement + 168 de service → 2 040 reversés."""
        self.start()
        tx = Transaction.objects.get()
        data = sale(tx, currency="CDF", amount=2400)
        data["data"]["payment"]["fee"] = {"value": 192, "currency": "CDF"}
        data["data"]["settlement"] = {"amount": {"value": 2040, "currency": "CDF"},
                                      "service_fee": {"value": 168, "currency": "CDF"}}
        with override_settings(CHARIOW_AMOUNT_TOLERANCE_PERCENT=20):
            self.confirm(tx, data)
        tx.refresh_from_db()
        self.assertEqual((tx.amount_received, tx.fees, tx.net_amount), (2400, 360, 2040))

    def test_small_rate_difference_tolerated_but_not_big(self):
        from apps.subscriptions.pricing import local_amount

        self.start()
        tx = Transaction.objects.get()
        expected = local_amount(tx.amount_usd, None, "CDF")
        res, _ = self.confirm(tx, sale(tx, currency="CDF", amount=int(expected * 0.7)))
        self.assertEqual(res.json()["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))

    @override_settings(CHARIOW_CURRENCY="CDF")
    def test_checkout_amount_in_store_currency(self):
        from apps.subscriptions.pricing import local_amount

        self.start()
        tx = Transaction.objects.get()
        self.assertEqual((tx.currency, tx.amount), ("CDF", local_amount(self.plan.price_usd, None, "CDF")))
        res, _ = self.confirm(tx, sale(tx, currency="CDF", amount=int(tx.amount * 0.97)))
        self.assertEqual(res.json()["status"], "completed")

    def test_wrong_currency_is_refused(self):
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx, currency="EUR", amount=999999))
        self.assertEqual(res.json()["status"], "failed")

    def test_abandoned_then_paid_late_still_grants(self):
        self.start()
        tx = Transaction.objects.get()
        res, _ = self.confirm(tx, sale(tx, status="abandoned"))
        self.assertEqual(res.json()["status"], "expired")
        Transaction.objects.filter(pk=tx.pk).update(last_checked_at=timezone.now() - timedelta(minutes=10))
        sent = []
        with mock.patch("apps.payments.chariow.urllib.request.urlopen",
                        side_effect=self.fake({"/sales/": sale(tx)}, sent)):
            self.assertEqual(recheck_late_card_payments(), 1)
        self.assertTrue(has_active_subscription(self.user))

    # ------------------------------------------------------------------ Pulses

    def test_pulse_bad_signature_rejected(self):
        self.start()
        res, sent = self.pulse({"event": "successful.sale", "sale": {"id": SALE_ID}}, secret="whsec_wrong")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(sent, [])
        self.assertFalse(has_active_subscription(self.user))
        self.assertFalse(WebhookEvent.objects.exists())  # rien n'est écrit en base pour un inconnu

    def test_pulse_replay_with_another_delivery_id_ignored(self):
        """Une Pulse signée rejouée avec un autre identifiant de livraison n'est pas traitée deux fois."""
        self.start()
        tx = Transaction.objects.get()
        body = {"event": "successful.sale", "sale": {"id": SALE_ID}}
        self.pulse(body, sale(tx), delivery="dlv_1")
        res, sent = self.pulse(body, sale(tx), delivery="dlv_autre")
        self.assertEqual(res.json()["detail"], "Déjà reçu")
        self.assertEqual(sent, [])
        self.assertEqual(WebhookEvent.objects.count(), 1)

    def test_pulse_never_trusted_alone(self):
        """La Pulse dit « payé » mais l'API répond « en attente » : pas d'accès."""
        self.start()
        tx = Transaction.objects.get()
        res, sent = self.pulse(
            {"event": "successful.sale", "sale": {"id": SALE_ID, "status": "completed"}}, sale(tx, status="awaiting_payment"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(sent), 1)
        self.assertFalse(has_active_subscription(self.user))

    def test_pulse_grants_and_duplicate_delivery_ignored(self):
        self.start()
        tx = Transaction.objects.get()
        body = {"event": "successful.sale", "sale": {"id": SALE_ID, "custom_metadata": {"transaction_id": str(tx.public_id)}},
                "customer": {"email": "awa@example.com", "phone": "+242061234567"}}
        res, _ = self.pulse(body, sale(tx))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(has_active_subscription(self.user))
        res, sent = self.pulse(body, sale(tx))
        self.assertEqual(res.json()["detail"], "Déjà reçu")
        self.assertEqual(sent, [])
        hook = WebhookEvent.objects.get()
        self.assertEqual(hook.status, WebhookEvent.STATUS_PROCESSED)
        self.assertNotIn("awa@example.com", json.dumps(hook.payload))
        self.assertNotIn("061234567", json.dumps(hook.payload))

    def test_pulse_unknown_sale_ignored(self):
        res, sent = self.pulse({"event": "successful.sale", "sale": {"id": "sal_unknown999"}})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(sent, [])
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.STATUS_IGNORED)

    def test_signature_helper(self):
        raw, sig = signed({"a": 1})
        self.assertTrue(chariow.verify_signature(raw, sig))
        self.assertFalse(chariow.verify_signature(raw + b" ", sig))
        self.assertFalse(chariow.verify_signature(raw, "sha1=" + sig[7:]))

    def test_sale_id_format(self):
        self.assertTrue(chariow.SALE_ID.match("SALE45B8DINH7N5JNS2"))
        self.assertTrue(chariow.SALE_ID.match("sal_abc123"))
        self.assertFalse(chariow.SALE_ID.match("../sales"))
        self.assertFalse(chariow.SALE_ID.match("SALE 1"))
