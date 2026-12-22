"""Mobile Money via Reeserva : push USSD, contrôles avant activation, webhook signé, retard, anti-abus."""

import hashlib
import hmac
import json
import time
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
from apps.subscriptions.pricing import local_amount
from apps.subscriptions.services import has_active_subscription

from .models import ProviderCall, Transaction, WebhookEvent
from .tests import KEYS, FakeResponse

RS_SECRET = "rs_whsec_test_secret"
RS_KEYS = dict(
    KEYS,
    MOBILE_MONEY_PROVIDER="reeserva",
    REESERVA_API_KEY="rsk_live_test_key",
    REESERVA_WEBHOOK_SECRET=RS_SECRET,
    REESERVA_PHONE_FIELDS=["phone_number"],
    REESERVA_NOTIFY_URL="",
)
PAY_ID = "pay_01HZTEST"


def payment(tx=None, status="PENDING", amount=None, currency=None, **extra):
    data = {
        "id": PAY_ID, "companyId": "cmp", "type": "COLLECTION", "status": status,
        "currency": currency or (tx.currency if tx else "XAF"),
        "amount": str(amount if amount is not None else (tx.amount if tx else 500)), "fee": "21",
        "walletId": "wal_1", "providerTxId": "MTN-123", "idempotencyKey": str(tx.public_id) if tx else None,
        "failureReason": None, "metadata": {"payerPhone": "+242061234567", "operator": "MTN", "country": "CG"},
        "createdAt": "2026-12-18T10:00:00.000Z", "completedAt": None,
    }
    data.update(extra)
    return {"success": True, "data": data}


def signed(body: bytes, ts=None, secret=RS_SECRET):
    ts = str(int(ts if ts is not None else time.time()))
    return f"t={ts},v1={hmac.new(secret.encode(), ts.encode() + b'.' + body, hashlib.sha256).hexdigest()}"


@override_settings(**RS_KEYS)
class ReeservaTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("momo@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(self.user)
        self.plan = Plan.objects.get(code="weekly")
        self.amount = local_amount(self.plan.price_usd, currency="XAF")

    def start(self, phone="061234567", operator="mtn", country="CG", response=None, error=None):
        sent = []

        def fake(req, timeout=None):
            sent.append((req, json.loads(req.data.decode())))
            if error:
                raise error
            body = sent[-1][1]
            return FakeResponse(response or {"success": True, "data": {
                "id": PAY_ID, "type": "COLLECTION", "status": "PENDING", "currency": body["currency"],
                "amount": str(body["amount"]), "fee": "0", "idempotencyKey": req.get_header("Idempotency-key"),
            }}, 202)

        with mock.patch("apps.payments.reeserva.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(reverse("payment-checkout"), {
                "plan": "weekly", "method": "mobile_money", "country": country, "operator": operator, "phone": phone,
            }, format="json")
        return res, sent

    def lookup(self, data):
        with mock.patch("apps.payments.reeserva.urllib.request.urlopen", return_value=FakeResponse(data)):
            return self.client.get(reverse("payment-status", args=[Transaction.objects.get().public_id])).json()

    # ---------------------------------------------------------------- options

    def test_countries_only_reeserva_routes(self):
        data = self.client.get(reverse("payment-countries")).json()
        self.assertEqual((data["provider"], data["mobile_money_flow"]), ("reeserva", "ussd"))
        codes = {c["code"] for c in data["countries"]}
        self.assertTrue({"CG", "CD", "CM", "CI", "SN", "TD"} <= codes)
        self.assertFalse(codes & {"KE", "NG", "ZM", "GW"})
        cg = next(c for c in data["countries"] if c["code"] == "CG")
        self.assertEqual([o["code"] for o in cg["operators"]], ["mtn", "airtel"])  # pas Orange/M-Pesa
        ml = next(c for c in data["countries"] if c["code"] == "ML")
        self.assertNotIn("mobicash", [o["code"] for o in ml["operators"]])
        self.assertEqual((data["card_provider"], data["card_details_required"]), ("maishapay", True))

    # ---------------------------------------------------------------- lancement

    def test_checkout_sends_ussd_push(self):
        res, sent = self.start(phone="06 123 45 67")
        self.assertEqual(res.status_code, 201, res.content)
        req, body = sent[0]
        self.assertTrue(req.full_url.endswith("/api/v1/payments/collect"))
        self.assertEqual(req.get_header("X-api-key"), "rsk_live_test_key")
        self.assertEqual((body["country"], body["operator"], body["currency"], body["amount"]),
                         ("CG", "mtn", "XAF", self.amount))
        self.assertEqual(body["phone_number"], "242061234567")
        # Corps conforme au schéma officiel CollectDto : aucun champ en plus.
        self.assertEqual(set(body), {"operator", "country", "phone_number", "amount", "currency"})
        tx = Transaction.objects.get()
        self.assertEqual(req.get_header("Idempotency-key"), str(tx.public_id))
        self.assertEqual((tx.gateway, tx.reference, tx.status, tx.environment), ("reeserva", PAY_ID, "pending", "live"))
        out = res.json()
        self.assertEqual((out["flow"], out["redirect_url"]), ("ussd", None))
        self.assertIn("•••", out["phone"])
        logged = json.dumps(ProviderCall.objects.first().request_body)
        self.assertNotIn("061234567", logged)
        self.assertNotIn("rsk_live", logged)

    def test_phone_with_country_code_and_cdf(self):
        res, sent = self.start(phone="+243 81 234 5678", operator="mpesa", country="CD")
        self.assertEqual(res.status_code, 201, res.content)
        body = sent[0][1]
        self.assertEqual((body["phone_number"], body["currency"]), ("243812345678", "CDF"))
        self.assertEqual(body["amount"], local_amount(self.plan.price_usd, currency="CDF"))

    def test_bad_phone_or_operator_never_calls_reeserva(self):
        for phone, op in (("0612", "mtn"), ("051234567", "mtn"), ("061234567", "orange"), ("", "mtn")):
            res, sent = self.start(phone=phone, operator=op)
            self.assertEqual(res.status_code, 400, (phone, op))
            self.assertEqual(sent, [])
        self.assertFalse(Transaction.objects.exists())

    def test_provider_unsupported_message(self):
        body = json.dumps({"success": False, "error": {"code": "PROVIDER_UNSUPPORTED", "message": "no route"}}).encode()
        err = urllib.error.HTTPError("https://reeserva.com", 400, "Bad", {}, BytesIO(body))
        res, _ = self.start(error=err)
        self.assertEqual(res.status_code, 400)
        self.assertIn("opérateur", res.json()["detail"])
        self.assertEqual(Transaction.objects.get().status, "failed")

    def test_provider_rejected_is_not_blamed_on_the_customer(self):
        body = json.dumps({"success": False, "error": {
            "code": "PROVIDER_REJECTED", "message": "Payment request was rejected: Vous n'etes pas autorise a effectuer cette operation.",
        }}).encode()
        err = urllib.error.HTTPError("https://reeserva.com", 400, "Bad", {}, BytesIO(body))
        res, _ = self.start(error=err)
        self.assertEqual(res.status_code, 502)
        self.assertIn("momentanément indisponible", res.json()["detail"])
        self.assertNotIn("numéro", res.json()["detail"])
        tx = Transaction.objects.get()
        self.assertEqual(tx.status, "failed")
        self.assertTrue(tx.failure_reason.startswith("PROVIDER_REJECTED"))

    def test_second_push_while_pending_reuses_the_same_payment(self):
        res1, sent1 = self.start()
        res2, sent2 = self.start(phone="06 123 45 67")  # même numéro, autre écriture
        self.assertEqual(res2.status_code, 201, res2.content)
        self.assertEqual(len(sent2), 0)  # aucune deuxième demande envoyée au téléphone
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(res1.json()["id"], res2.json()["id"])

    def test_countdown_seconds_for_validation(self):
        res, _ = self.start()
        out = res.json()
        self.assertEqual(out["validation_window"], 60)
        self.assertTrue(55 <= out["validation_seconds"] <= 60)

    def _age(self, seconds):
        Transaction.objects.update(created_at=timezone.now() - timedelta(seconds=seconds))

    def _api(self, status="PENDING"):
        tx = Transaction.objects.order_by("-id").first()
        return mock.patch("apps.payments.reeserva.urllib.request.urlopen",
                          return_value=FakeResponse(payment(tx, status=status)))

    def test_unvalidated_push_fails_after_one_minute(self):
        res, _ = self.start()
        pid = res.json()["id"]
        self._age(70)
        with self._api("PENDING"):
            out = self.client.get(f"/api/payments/{pid}/").json()
        self.assertEqual(out["status"], "expired")
        self.assertTrue(out["can_retry"])
        # Validation tardive sur le téléphone : l'accès est quand même ouvert.
        self.client.force_authenticate(None)
        with self._api("COMPLETED"):
            self.post_webhook()
        self.assertEqual(Transaction.objects.get().status, "completed")
        self.assertTrue(has_active_subscription(self.user))

    def test_cancel_then_retry_sends_a_new_request(self):
        res, _ = self.start()
        pid = res.json()["id"]
        with self._api("PENDING"):
            out = self.client.post(f"/api/payments/{pid}/cancel/").json()
        self.assertEqual(out["status"], "expired")
        sent = []

        def fake(req, timeout=None, **kw):
            sent.append(req)
            return FakeResponse({"success": True, "data": {"id": "pay_retry_2", "status": "PENDING"}}, 201)

        with mock.patch("apps.payments.reeserva.urllib.request.urlopen", side_effect=fake):
            res2 = self.client.post(f"/api/payments/{pid}/retry/")
        self.assertEqual(res2.status_code, 201, res2.content)
        self.assertEqual(len(sent), 1)
        self.assertEqual(json.loads(sent[0].data)["phone_number"], "242061234567")
        self.assertNotEqual(res2.json()["id"], pid)
        self.assertEqual(Transaction.objects.count(), 2)

    def test_cancel_does_not_cancel_a_paid_transaction(self):
        res, _ = self.start()
        pid = res.json()["id"]
        with self._api("COMPLETED"):
            out = self.client.post(f"/api/payments/{pid}/cancel/").json()
        self.assertEqual(out["status"], "completed")

    def test_other_push_refused_while_one_is_pending(self):
        self.start()
        res, sent = self.start(phone="061234568")
        self.assertEqual((res.status_code, len(sent)), (409, 0))
        self.assertEqual(res.json()["code"], "PUSH_PENDING")
        # Un autre compte ne peut pas non plus relancer une demande sur ce même téléphone.
        other = User.objects.create_user("autre@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(other)
        res, sent = self.start()
        self.assertEqual((res.status_code, len(sent)), (409, 0))

    def test_provider_payment_linked_to_one_transaction_only(self):
        from django.db import IntegrityError, transaction as db_tx

        self.start()
        tx = Transaction.objects.get()
        with self.assertRaises(IntegrityError), db_tx.atomic():
            Transaction.objects.create(user=self.user, plan=self.plan, method="mobile_money", gateway="reeserva",
                                       reference=tx.reference, amount=tx.amount, currency="XAF")

    def test_immediate_failure_is_reported_and_retry_allowed(self):
        res, _ = self.start(response=payment(status="FAILED", failureReason="Insufficient funds", idempotencyKey=None))
        self.assertEqual(res.status_code, 402)
        self.assertEqual(Transaction.objects.get().failure_reason, "Insufficient funds")

    def test_not_configured(self):
        with override_settings(REESERVA_API_KEY=""):
            res, _ = self.start()
        self.assertEqual(res.status_code, 503)

    # ---------------------------------------------------------------- confirmation

    def test_completed_grants_premium_once(self):
        self.start()
        tx = Transaction.objects.get()
        out = self.lookup(payment(tx, status="COMPLETED"))
        self.assertEqual(out["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))
        tx.refresh_from_db()
        self.assertEqual((tx.fees, tx.net_amount), (21, tx.amount - 21))
        cache.clear()
        self.lookup(payment(tx, status="COMPLETED"))
        self.assertEqual(self.user.subscriptions.count(), 1)

    def test_amount_too_low_refused(self):
        self.start()
        tx = Transaction.objects.get()
        out = self.lookup(payment(tx, status="COMPLETED", amount=100, fee="0"))
        self.assertEqual(out["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))

    def test_other_payment_or_key_refused(self):
        self.start()
        tx = Transaction.objects.get()
        out = self.lookup(payment(tx, status="COMPLETED", idempotencyKey="someone-else"))
        self.assertEqual(out["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))

    def test_failed_on_phone(self):
        self.start()
        tx = Transaction.objects.get()
        out = self.lookup(payment(tx, status="FAILED", failureReason="Cancelled by user"))
        self.assertEqual(out["status"], "failed")
        tx.refresh_from_db()
        self.assertEqual(tx.failure_reason, "Cancelled by user")

    def test_late_success_after_expiry(self):
        self.start()
        tx = Transaction.objects.get()
        Transaction.objects.filter(pk=tx.pk).update(
            status="expired", provider_status="PENDING", created_at=timezone.now() - timedelta(hours=3))
        from .services import recheck_late_card_payments

        with mock.patch("apps.payments.reeserva.urllib.request.urlopen",
                        return_value=FakeResponse(payment(tx, status="COMPLETED"))):
            self.assertEqual(recheck_late_card_payments(), 1)
        self.assertTrue(has_active_subscription(self.user))

    # ---------------------------------------------------------------- webhook

    def post_webhook(self, event="payment.collected", data=None, sig=None, mode=None):
        body = json.dumps({"event": event, "sentAt": "2026-12-18T10:00:00Z", "companyId": "cmp",
                           "data": data or {"transactionId": PAY_ID, "amount": "490", "fee": "21",
                                            "currency": "XAF", "walletId": "wal_1", "payerPhone": "242061234567"}},
                          sort_keys=True).encode()
        headers = {"HTTP_X_RISERVA_SIGNATURE": sig if sig is not None else signed(body), "HTTP_X_RISERVA_EVENT": event}
        if mode:
            headers["HTTP_X_RISERVA_MODE"] = mode
        return self.client.generic("POST", reverse("payment-webhook-reeserva"), body,
                                   content_type="application/json", **headers)

    def test_webhook_confirms_with_api(self):
        self.start()
        tx = Transaction.objects.get()
        self.client.force_authenticate(None)
        with mock.patch("apps.payments.reeserva.urllib.request.urlopen",
                        return_value=FakeResponse(payment(tx, status="COMPLETED"))) as api:
            res = self.post_webhook()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(api.call_args[0][0].full_url.endswith(f"/payments/{PAY_ID}"))
        self.assertTrue(has_active_subscription(self.user))
        self.assertEqual(WebhookEvent.objects.get().status, "processed")
        # Même événement renvoyé : enregistré une seule fois.
        self.assertEqual(self.post_webhook().json()["detail"], "Déjà reçu")

    def test_webhook_bad_or_old_signature_rejected(self):
        self.start()
        self.client.force_authenticate(None)
        self.assertEqual(self.post_webhook(sig="t=1,v1=abc").status_code, 401)
        body = b"{}"
        self.assertEqual(self.post_webhook(sig=signed(body, ts=time.time() - 3600)).status_code, 401)
        self.assertFalse(has_active_subscription(self.user))
        self.assertTrue(all(w.status == "rejected" for w in WebhookEvent.objects.all()))

    def test_sandbox_webhook_ignored_in_production(self):
        self.start()
        self.client.force_authenticate(None)
        with mock.patch("apps.payments.reeserva.urllib.request.urlopen") as api:
            self.post_webhook(mode="SANDBOX")
        api.assert_not_called()
        self.assertEqual(WebhookEvent.objects.get().status, "ignored")

    def test_webhook_before_reference_is_linked(self):
        self.client.force_authenticate(None)
        self.post_webhook()  # arrive avant la réponse de /payments/collect
        self.assertEqual(WebhookEvent.objects.get().status, "ignored")
        self.client.force_authenticate(self.user)
        calls = []

        def fake(req, timeout=None):
            calls.append(req.full_url)
            tx = Transaction.objects.get()
            if req.get_method() == "POST":
                return FakeResponse({"success": True, "data": {"id": PAY_ID, "status": "PENDING"}}, 202)
            return FakeResponse(payment(tx, status="COMPLETED"))

        with mock.patch("apps.payments.reeserva.urllib.request.urlopen", side_effect=fake):
            self.client.post(reverse("payment-checkout"), {
                "plan": "weekly", "method": "mobile_money", "country": "CG", "operator": "mtn", "phone": "061234567",
            }, format="json")
        self.assertTrue(has_active_subscription(self.user))
        self.assertEqual(WebhookEvent.objects.get().status, "processed")
