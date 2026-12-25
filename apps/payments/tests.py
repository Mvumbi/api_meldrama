"""Paiements Monerails : page de paiement, contrôles avant activation, webhooks signés, anti-abus."""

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
from apps.subscriptions.services import has_active_subscription

from . import monerails
from .models import ProviderCall, Transaction, TransactionEvent, WebhookEvent

SECRET = "whsec_test_secret"
KEYS = dict(
    # Ancien Mobile Money direct (Reeserva / Monerails), toujours testé tant que le code existe.
    DIRECT_MOBILE_MONEY_ENABLED=True,
    MOBILE_MONEY_PROVIDER="monerails",
    MONERAILS_API_KEY="mr_test_abc123",
    MONERAILS_WEBHOOK_SECRET=SECRET,
    PAYMENT_ASYNC_PROCESSING=False,
    PAYMENT_SUCCESS_URL="https://meldrama.com/paiement/retour",
    PAYMENT_ERROR_URL="https://meldrama.com/paiement/retour?annule=1",
)
SESSION_ID = "0b6c3e6e-8f2b-4f43-9d8e-2a3c1b7f0001"
COLLECTION_ID = "5d2f0a4b-1c6e-4a7f-8b9d-3e2f1a0c0002"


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
    return urllib.error.HTTPError("https://api.monerails.com", status, message, {}, BytesIO(body))


def session(tx=None, status="open", amount=None, currency=None, livemode=False, paid=None, **extra):
    data = {
        "id": SESSION_ID, "object": "checkout.session", "livemode": livemode, "status": status,
        "url": f"https://pay.monerails.com/c/{SESSION_ID}", "amount_type": "fixed",
        "amount": amount if amount is not None else (monerails.to_minor(tx.amount, tx.currency) if tx else 500),
        "currency": currency or (tx.currency if tx else "XAF"),
        "client_reference": str(tx.public_id) if tx else "", "payment": None,
    }
    if status == "complete":
        data["payment"] = {
            "collection": COLLECTION_ID, "reference": "MR-REF-1",
            "amount": paid if paid is not None else data["amount"], "fee": 13 if data["currency"] != "CDF" else 2500,
        }
    data.update(extra)
    return data


def collection(tx, status="succeeded", amount=None, currency=None):
    return {
        "id": COLLECTION_ID, "object": "collection", "status": status,
        "amount": amount if amount is not None else monerails.to_minor(tx.amount, tx.currency),
        "currency": currency or tx.currency, "fee": 13, "net": 487,
    }


def router(**responses):
    """urlopen simulé : renvoie la réponse selon l'adresse appelée et garde les requêtes envoyées."""
    sent = []

    def fake(req, timeout=None):
        sent.append(req)
        url = req.full_url
        for key, value in responses.items():
            method, _, path = key.partition(" ") if key.startswith("POST ") else ("GET", "", key)
            if req.get_method() == method and path in url:
                if isinstance(value, Exception):
                    raise value
                return FakeResponse(value, 201 if method == "POST" else 200)
        raise AssertionError(f"Appel inattendu : {req.get_method()} {url}")

    return fake, sent


def signature_header(body, ts=None, secret=SECRET):
    ts = str(int(ts if ts is not None else time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


@override_settings(**KEYS)
class PaymentTestCase(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("fan@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(self.user)

    def checkout(self, country="CG", plan="weekly", created=None, **extra):
        fake, sent = router(**{"POST /checkout/sessions": created if created is not None else "auto"})

        def wrapped(req, timeout=None):
            if created is None and req.get_method() == "POST":
                body = json.loads(req.data.decode())
                tx = Transaction.objects.get(public_id=body["client_reference"])
                sent.append(req)
                data = session(tx)
                # Chaque session réelle a son propre identifiant (une référence = une seule transaction).
                if Transaction.objects.filter(gateway="monerails", reference=SESSION_ID).exists():
                    data["id"] = f"{SESSION_ID}_{tx.pk}"
                return FakeResponse(data, 201)
            return fake(req, timeout)

        with mock.patch("apps.payments.monerails.urllib.request.urlopen", side_effect=wrapped):
            res = self.client.post(reverse("payment-checkout"), {"plan": plan, "country": country, **extra}, format="json")
        return res, sent

    def status(self, tx, **responses):
        fake, sent = router(**responses)
        Transaction.objects.filter(pk=tx.pk).update(last_checked_at=None)
        with mock.patch("apps.payments.monerails.urllib.request.urlopen", side_effect=fake):
            res = self.client.get(reverse("payment-status", args=[tx.public_id]))
        return res, sent


class CountriesTests(PaymentTestCase):
    def test_only_countries_monerails_can_charge(self):
        res = self.client.get(reverse("payment-countries"))
        codes = {c["code"] for c in res.json()["countries"]}
        self.assertTrue({"CG", "CD", "CM", "CI", "SN"} <= codes)
        self.assertFalse(codes & {"GH", "NG", "KE", "GN"})  # devises non facturées pour l'instant
        self.assertTrue(all(c["card"] is False for c in res.json()["countries"]))


class CheckoutTests(PaymentTestCase):
    def test_session_in_country_currency(self):
        cases = {"CG": ("XAF", 500, 500), "CI": ("XOF", 500, 500), "CD": ("CDF", 1900, 190000)}
        for country, (currency, amount, minor) in cases.items():
            cache.clear()
            res, sent = self.checkout(country=country, client_reference=f"ref-{country}-123456")
            self.assertEqual(res.status_code, 201, res.content)
            body = json.loads(sent[-1].data.decode())
            self.assertEqual((body["currency"], body["amount"], body["countries"]), (currency, minor, [country]))
            tx = Transaction.objects.get(public_id=res.json()["id"])
            self.assertEqual((tx.currency, tx.amount, tx.gateway), (currency, amount, "monerails"))
            self.assertTrue(tx.reference.startswith(SESSION_ID))
            self.assertTrue(res.json()["redirect_url"].startswith("https://pay.monerails.com/"))

    def test_request_is_signed_idempotent_and_never_leaks_key(self):
        res, sent = self.checkout()
        req = sent[-1]
        tx = Transaction.objects.get()
        self.assertEqual(req.get_header("Authorization"), "Bearer mr_test_abc123")
        self.assertEqual(req.get_header("Idempotency-key"), str(tx.public_id))
        body = json.loads(req.data.decode())
        self.assertEqual(body["client_reference"], str(tx.public_id))
        self.assertEqual(body["success_url"], KEYS["PAYMENT_SUCCESS_URL"])
        self.assertNotIn("mr_test_abc123", json.dumps(list(ProviderCall.objects.values("request_body", "response_body"))))

    def test_country_required_and_must_be_open(self):
        self.assertEqual(self.client.post(reverse("payment-checkout"), {"plan": "weekly"}, format="json").status_code, 400)
        res, _ = self.checkout(country="GH")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Transaction.objects.exists())

    def test_double_tap_returns_same_transaction(self):
        first, _ = self.checkout(client_reference="tap-123456789")
        second, sent = self.checkout(client_reference="tap-123456789")
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(sent, [])
        self.assertEqual(Transaction.objects.count(), 1)

    @override_settings(MONERAILS_API_KEY="")
    def test_not_configured(self):
        res, _ = self.checkout()
        self.assertEqual(res.status_code, 503)

    def test_provider_error_marks_transaction_failed(self):
        fake, _ = router(**{"POST /checkout/sessions": http_error(400, "country_unsupported", "Pays non ouvert")})
        with mock.patch("apps.payments.monerails.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "country": "CG"}, format="json")
        self.assertEqual(res.status_code, 503)
        tx = Transaction.objects.get()
        self.assertEqual(tx.status, Transaction.STATUS_FAILED)
        self.assertIn("Pays non ouvert", tx.failure_reason)
        self.assertEqual(ProviderCall.objects.get().status_code, 400)

    @override_settings(MONERAILS_API_KEY="mr_live_ab…")
    def test_badly_copied_key_reported_clearly(self):
        with mock.patch("apps.payments.monerails.urllib.request.urlopen") as op:
            res = self.client.post(reverse("payment-checkout"), {"plan": "weekly", "country": "CG"}, format="json")
        op.assert_not_called()
        self.assertEqual(res.status_code, 503)
        self.assertIn("MONERAILS_API_KEY contient un caractère invalide", Transaction.objects.get().failure_reason)

    @override_settings(PAYMENT_MAX_OPEN_PER_USER=2)
    def test_too_many_open_payments(self):
        self.checkout(client_reference="a-12345678")
        cache.delete(f"payments:checkout-lock:{self.user.pk}")
        self.checkout(client_reference="b-12345678")
        res, _ = self.checkout(client_reference="c-12345678")
        self.assertEqual(res.status_code, 429)


class ConfirmationTests(PaymentTestCase):
    def setUp(self):
        super().setUp()
        self.checkout()
        self.tx = Transaction.objects.get()

    def test_open_session_stays_pending(self):
        res, _ = self.status(self.tx, **{"/checkout/sessions/": session(self.tx)})
        self.assertEqual(res.json()["status"], "pending")
        self.assertFalse(has_active_subscription(self.user))

    def test_completed_and_collected_unlocks_once(self):
        responses = {"/checkout/sessions/": session(self.tx, "complete"), "/collections/": collection(self.tx)}
        res, _ = self.status(self.tx, **responses)
        self.assertEqual(res.json()["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))
        self.tx.refresh_from_db()
        self.assertEqual((self.tx.fees, self.tx.amount_received, self.tx.net_amount), (13, 500, 487))
        end = self.user.subscriptions.get().end_at
        res, sent = self.status(self.tx, **responses)  # déjà réglée : aucun nouvel appel, aucune période en plus
        self.assertEqual(sent, [])
        self.assertEqual(self.user.subscriptions.count(), 1)
        self.assertEqual(self.user.subscriptions.get().end_at, end)

    def assert_refused(self, reason, **responses):
        res, _ = self.status(self.tx, **responses)
        self.assertEqual(res.json()["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))
        self.tx.refresh_from_db()
        self.assertIn(reason, self.tx.failure_reason)

    def test_amount_too_low_refused(self):
        self.assert_refused("Montant", **{"/checkout/sessions/": session(self.tx, "complete", paid=300),
                                          "/collections/": collection(self.tx)})

    def test_other_currency_refused(self):
        self.assert_refused("Devise", **{"/checkout/sessions/": session(self.tx, "complete", currency="XOF"),
                                         "/collections/": collection(self.tx)})

    def test_other_session_refused(self):
        self.assert_refused("Référence", **{
            "/checkout/sessions/": session(self.tx, "complete", client_reference="00000000-0000-0000-0000-000000000000"),
            "/collections/": collection(self.tx)})

    def test_collection_not_succeeded_refused(self):
        self.assert_refused("Encaissement", **{"/checkout/sessions/": session(self.tx, "complete"),
                                               "/collections/": collection(self.tx, status="processing")})

    @override_settings(MONERAILS_API_KEY="mr_live_abc123")
    def test_test_payment_refused_with_live_key(self):
        self.assert_refused("test", **{"/checkout/sessions/": session(self.tx, "complete", livemode=False),
                                       "/collections/": collection(self.tx)})

    def test_expired_session(self):
        res, _ = self.status(self.tx, **{"/checkout/sessions/": session(self.tx, "expired")})
        self.assertEqual(res.json()["status"], "expired")

    def test_cdf_amounts_converted_from_centimes(self):
        Transaction.objects.all().delete()
        cache.clear()
        self.checkout(country="CD", client_reference="cdf-12345678")
        tx = Transaction.objects.get()
        res, _ = self.status(tx, **{"/checkout/sessions/": session(tx, "complete"), "/collections/": collection(tx)})
        self.assertEqual(res.json()["status"], "completed")
        tx.refresh_from_db()
        self.assertEqual((tx.amount, tx.amount_received, tx.fees), (1900, 1900, 25))

    def test_provider_unreachable_keeps_pending(self):
        res, _ = self.status(self.tx, **{"/checkout/sessions/": http_error(503, "provider_unavailable")})
        self.assertEqual(res.json()["status"], "pending")

    def test_other_user_cannot_see_transaction(self):
        other = User.objects.create_user("autre@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(reverse("payment-status", args=[self.tx.public_id])).status_code, 404)


class WebhookTests(PaymentTestCase):
    def setUp(self):
        super().setUp()
        self.checkout()
        self.tx = Transaction.objects.get()
        self.client.force_authenticate(None)

    def event(self, type_="checkout.session.completed", livemode=False, obj=None, event_id="evt_1"):
        return {
            "id": event_id, "object": "event", "type": type_, "livemode": livemode, "created_at": "2026-12-15T10:00:00Z",
            "data": {"object": obj or session(self.tx, "complete")},
        }

    def post(self, payload, header=None, **responses):
        body = json.dumps(payload).encode()
        fake, sent = router(**responses)
        with mock.patch("apps.payments.monerails.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(
                reverse("payment-webhook"), data=body, content_type="application/json",
                HTTP_MONERAIL_SIGNATURE=header if header is not None else signature_header(body),
            )
        return res, sent

    def confirmed(self):
        return {"/checkout/sessions/": session(self.tx, "complete"), "/collections/": collection(self.tx)}

    def test_valid_event_rechecks_api_and_unlocks(self):
        res, sent = self.post(self.event(), **self.confirmed())
        self.assertEqual(res.status_code, 200)
        self.assertTrue(any("/checkout/sessions/" in r.full_url for r in sent))  # jamais sur la seule parole du webhook
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.status, Transaction.STATUS_COMPLETED)
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.STATUS_PROCESSED)

    def test_bad_signature_rejected_and_traced(self):
        res, sent = self.post(self.event(), header="t=1,v1=abc")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(sent, [])
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.STATUS_REJECTED)
        self.assertFalse(has_active_subscription(self.user))

    def test_old_signature_rejected(self):
        payload = self.event()
        body = json.dumps(payload).encode()
        res, _ = self.post(payload, header=signature_header(body, ts=time.time() - 600))
        self.assertEqual(res.status_code, 401)

    def test_secret_rotation_accepts_either_signature(self):
        payload = self.event()
        body = json.dumps(payload).encode()
        good = signature_header(body).split(",")[1]
        res, _ = self.post(payload, header=f"t={int(time.time())},v1=deadbeef,{good}", **self.confirmed())
        self.assertEqual(res.status_code, 200)

    def test_duplicate_event_processed_once(self):
        self.post(self.event(), **self.confirmed())
        res, sent = self.post(self.event(), **self.confirmed())
        self.assertEqual(res.json()["detail"], "Déjà reçu")
        self.assertEqual(sent, [])
        self.assertEqual(self.user.subscriptions.count(), 1)

    def test_live_event_ignored_with_test_key(self):
        res, sent = self.post(self.event(livemode=True))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(sent, [])
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.STATUS_IGNORED)

    def test_collection_event_found_by_metadata(self):
        obj = {**collection(self.tx), "metadata": {"transaction_id": str(self.tx.public_id)}}
        res, _ = self.post(self.event("collection.succeeded", obj=obj, event_id="evt_2"), **self.confirmed())
        self.assertEqual(res.status_code, 200)
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.status, Transaction.STATUS_COMPLETED)


class SyncTests(PaymentTestCase):
    def test_stale_open_transactions_expire(self):
        self.checkout()
        tx = Transaction.objects.get()
        Transaction.objects.filter(pk=tx.pk).update(created_at=timezone.now() - timedelta(hours=3))
        fake, _ = router(**{"/checkout/sessions/": session(tx)})
        from .services import expire_stale

        with mock.patch("apps.payments.monerails.urllib.request.urlopen", side_effect=fake):
            self.assertEqual(expire_stale(), 0)  # la session ouverte dépassée est close par apply_session
        tx.refresh_from_db()
        self.assertEqual(tx.status, Transaction.STATUS_EXPIRED)
        self.assertTrue(TransactionEvent.objects.filter(transaction=tx, type=TransactionEvent.EXPIRED).exists())
