import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.subscriptions.services import has_active_subscription

from .models import ProviderCall, Transaction, TransactionEvent, WebhookEvent
from .services import normalize_phone
from .models import Country

KEYS = dict(
    GENIUSPAY_API_KEY="pk_sandbox_x",
    GENIUSPAY_API_SECRET="sk_sandbox_x",
    GENIUSPAY_WEBHOOK_SECRET="whsec_test",
    PAYMENT_ASYNC_PROCESSING=False,
    GENIUSPAY_HOSTED_CHECKOUT=False,
)

CREATED = {
    "reference": "SANDBOX-TEST123",
    "status": "pending",
    "checkout_url": "https://geniuspay.ci/checkout/SANDBOX-TEST123",
    "payment_url": "https://pay.example/stripe",
    "gateway": "stripe",
    "environment": "sandbox",
    "fees": 175,
    "net_amount": 1325,
}


def signed(payload):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_test", ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return body, {"HTTP_X_WEBHOOK_TIMESTAMP": ts, "HTTP_X_WEBHOOK_SIGNATURE": sig, "HTTP_X_WEBHOOK_ENVIRONMENT": "sandbox"}


class FakeResponse:
    def __init__(self, data, status=200):
        self.status = status
        self._data = json.dumps({"success": True, "data": data}).encode()

    def read(self, *_):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@override_settings(**KEYS)
class PaymentTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("payeur@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(self.user)

    def checkout(self, **extra):
        body = {"plan": "monthly", "method": "card", **extra}
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=FakeResponse(CREATED)) as op:
            res = self.client.post(reverse("payment-checkout"), body, format="json")
        return res, op

    def sent_body(self, op):
        return json.loads(op.call_args.args[0].data.decode())

    # ---------------------------------------------------------- Création

    def test_card_sends_card_method_without_gateway(self):
        res, op = self.checkout(country="CG")
        self.assertEqual(res.status_code, 201, res.data)
        body = self.sent_body(op)
        self.assertNotIn("gateway", body)  # GeniusPay refuse gateway=stripe (validation.in)
        self.assertEqual(body["payment_method"], "card")
        self.assertEqual(body["amount"], 1500)  # prix de l'offre en base
        self.assertEqual(body["country"], "CG")
        tx = Transaction.objects.get()
        self.assertEqual(body["external_reference"], str(tx.public_id))
        self.assertEqual(op.call_args.args[0].get_header("Idempotency-key"), str(tx.public_id))
        self.assertEqual(res.data["redirect_url"], "https://geniuspay.ci/checkout/SANDBOX-TEST123")
        self.assertEqual(tx.fees, 175)

    @override_settings(GENIUSPAY_HOSTED_CHECKOUT=True)
    def test_hosted_checkout_page_always(self):
        res, op = self.checkout(method="mobile_money", country="CG", operator="mtn", phone="061234567")
        self.assertEqual(res.status_code, 201, res.data)
        body = self.sent_body(op)
        self.assertNotIn("gateway", body)
        self.assertNotIn("payment_method", body)  # le client termine sur la page GeniusPay
        self.assertEqual(body["customer"]["phone"], "+242061234567")
        self.assertEqual(body["country"], "CG")
        self.assertEqual(res.data["redirect_url"], "https://geniuspay.ci/checkout/SANDBOX-TEST123")

    def test_mobile_money_congo_mtn(self):
        res, op = self.checkout(method="mobile_money", country="CG", operator="mtn", phone="06 123 45 67")
        self.assertEqual(res.status_code, 201, res.data)
        body = self.sent_body(op)
        self.assertEqual(body["gateway"], "pawapay")
        self.assertEqual(body["payment_method"], "pawapay")
        self.assertEqual(body["customer"]["phone"], "+242061234567")
        self.assertEqual(Transaction.objects.get().operator.code, "mtn")

    def test_rdc_number_drops_national_zero(self):
        rdc = Country.objects.get(code="CD")
        self.assertEqual(normalize_phone(rdc, "0812345678")[0], "+243812345678")
        self.assertEqual(normalize_phone(rdc, "+243 81 234 5678")[0], "+243812345678")

    def test_wrong_operator_for_number_refused(self):
        res, _ = self.checkout(method="mobile_money", country="CG", operator="airtel", phone="061234567")
        self.assertEqual(res.status_code, 400)
        self.assertIn("MTN", res.data["detail"])

    def test_prefix_strict_for_chosen_operator(self):
        # Numéro du Congo-Brazzaville saisi pour Orange RDC : refusé
        res, op = self.checkout(method="mobile_money", country="CD", operator="orange", phone="055940157")
        self.assertEqual(res.status_code, 400)
        self.assertIn("84", res.data["detail"])
        self.assertFalse(op.called)
        # Numéro Airtel RDC saisi pour Orange : refusé avec le bon nom
        res, _ = self.checkout(method="mobile_money", country="CD", operator="orange", phone="0991234567")
        self.assertIn("Airtel", res.data["detail"])
        # Bon numéro Orange RDC (0 national retiré) : accepté
        res, op = self.checkout(method="mobile_money", country="CD", operator="orange", phone="0841234567")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.sent_body(op)["customer"]["phone"], "+243841234567")

    def test_payment_unlocks_now_even_with_future_period(self):
        from apps.subscriptions.models import Plan, Subscription
        start = timezone.now() + timedelta(hours=3)
        Subscription.objects.create(
            user=self.user, plan=Plan.objects.get(code="weekly"), start_at=start,
            end_at=start + timedelta(days=7), source="admin",
        )
        self.checkout()
        tx = Transaction.objects.get()
        with mock.patch("apps.payments.geniuspay.get_payment", return_value={"status": "completed", "amount": 3000}):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertEqual(res.data["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))

    def test_mobile_money_needs_country(self):
        res, _ = self.checkout(method="mobile_money", operator="mtn", phone="061234567")
        self.assertEqual(res.status_code, 400)

    def test_unknown_country_card_only(self):
        res, _ = self.checkout(method="mobile_money", country="FR", operator="mtn", phone="+33612345678")
        self.assertEqual(res.status_code, 400)
        res, _ = self.checkout(country="FR")
        self.assertEqual(res.status_code, 201)

    def test_double_tap_returns_same_transaction(self):
        self.checkout(client_reference="tap-123456789")
        self.checkout(client_reference="tap-123456789")
        self.assertEqual(Transaction.objects.count(), 1)

    def test_too_many_pending_blocked(self):
        for _ in range(3):
            self.checkout()
        res, _ = self.checkout()
        self.assertEqual(res.status_code, 429)

    @override_settings(GENIUSPAY_API_KEY="", GENIUSPAY_API_SECRET="")
    def test_not_configured(self):
        res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "method": "card"}, format="json")
        self.assertEqual(res.status_code, 503)

    def test_everything_is_traced_without_secrets(self):
        self.checkout(method="mobile_money", country="CG", operator="mtn", phone="061234567")
        call = ProviderCall.objects.get()
        self.assertTrue(call.success)
        dumped = json.dumps(call.request_body)
        self.assertNotIn("sk_sandbox", dumped)
        self.assertNotIn("061234567", dumped)
        types = set(TransactionEvent.objects.values_list("type", flat=True))
        self.assertTrue({"created", "sent"} <= types)

    def test_countries_endpoint_public(self):
        self.client.force_authenticate(None)
        res = self.client.get(reverse("payment-countries"))
        self.assertEqual(res.status_code, 200)
        cg = next(c for c in res.data["countries"] if c["code"] == "CG")
        self.assertTrue(cg["mobile_money"])
        self.assertEqual({o["code"] for o in cg["operators"]}, {"mtn", "airtel"})

    # ---------------------------------------------------------- Confirmation

    def _webhook(self, tx, event="payment.success", event_id="evt-1"):
        payload = {
            "id": event_id,
            "event": event,
            "timestamp": "2026-11-24T10:00:00Z",
            "data": {
                "transaction": {"reference": tx.reference, "status": "completed", "metadata": {"transaction_id": str(tx.public_id)}},
                "environment": "sandbox",
            },
        }
        return signed(payload)

    def test_webhook_confirms_via_api_once(self):
        self.checkout()
        tx = Transaction.objects.get()
        body, headers = self._webhook(tx)
        confirmed = {"reference": tx.reference, "status": "completed", "amount": 1500, "fees": 175, "net_amount": 1325}
        url = reverse("payment-webhook")
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=FakeResponse(confirmed)):
            self.assertEqual(self.client.generic("POST", url, body, content_type="application/json", **headers).status_code, 200)
            self.client.generic("POST", url, body, content_type="application/json", **headers)
        tx.refresh_from_db()
        self.assertEqual(tx.status, "completed")
        self.assertTrue(has_active_subscription(self.user))
        self.assertEqual(self.user.subscriptions.count(), 1)
        self.assertEqual(WebhookEvent.objects.get().status, "processed")

    def test_webhook_bad_signature_traced_and_rejected(self):
        self.checkout()
        body, headers = self._webhook(Transaction.objects.get())
        headers["HTTP_X_WEBHOOK_SIGNATURE"] = "0" * 64
        res = self.client.generic("POST", reverse("payment-webhook"), body, content_type="application/json", **headers)
        self.assertEqual(res.status_code, 401)
        self.assertEqual(WebhookEvent.objects.get().status, "rejected")
        self.assertFalse(has_active_subscription(self.user))

    def test_live_webhook_ignored_with_sandbox_keys(self):
        self.checkout()
        tx = Transaction.objects.get()
        payload = {"id": "evt-live", "event": "payment.success", "data": {"transaction": {"reference": tx.reference}, "environment": "live"}}
        body, headers = signed(payload)
        res = self.client.generic("POST", reverse("payment-webhook"), body, content_type="application/json", **headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(WebhookEvent.objects.get().status, "ignored")
        self.assertFalse(has_active_subscription(self.user))

    def test_amount_too_low_refused(self):
        self.checkout()
        tx = Transaction.objects.get()
        with mock.patch("apps.payments.geniuspay.get_payment", return_value={"status": "completed", "amount": 100}):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertEqual(res.data["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))

    def test_refund_revokes_access(self):
        self.checkout()
        tx = Transaction.objects.get()
        with mock.patch("apps.payments.geniuspay.get_payment", return_value={"status": "completed", "amount": 1500}):
            self.client.get(reverse("payment-status", args=[tx.public_id]))
        self.assertTrue(has_active_subscription(self.user))
        from .services import apply_provider_data
        apply_provider_data(tx.pk, {"status": "refunded"}, source="test")
        tx.refresh_from_db()
        self.assertEqual(tx.status, "refunded")
        self.assertFalse(has_active_subscription(self.user))

    def test_expired_after_24h(self):
        self.checkout()
        tx = Transaction.objects.get()
        Transaction.objects.filter(pk=tx.pk).update(created_at=timezone.now() - timedelta(hours=25))
        from .services import expire_stale
        with mock.patch("apps.payments.geniuspay.get_payment", return_value={"status": "pending"}):
            expire_stale()
        tx.refresh_from_db()
        self.assertEqual(tx.status, "expired")

    def test_other_user_cannot_see_transaction(self):
        self.checkout()
        tx = Transaction.objects.get()
        other = User.objects.create_user("autre@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(reverse("payment-status", args=[tx.public_id])).status_code, 404)

    def test_revenue_dashboard_renders(self):
        admin_user = User.objects.create_superuser("admin@example.com", "Drama-Secret-2026")
        self.client.force_login(admin_user)
        res = self.client.get("/admin/payments/revenuereport/?period=all", SERVER_NAME="localhost")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Revenus des abonnements")
