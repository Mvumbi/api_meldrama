"""Prix en dollars, montant débité en XOF (= XAF), et contrôles avant d'ouvrir l'accès."""

from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.backoffice.models import Role, StaffMember
from apps.subscriptions.models import Plan, PricingSettings
from apps.subscriptions.pricing import local_amount
from apps.subscriptions.services import has_active_subscription

from .models import Transaction, TransactionEvent
from .tests import CREATED, KEYS, FakeResponse


class PricingMathTests(APITestCase):
    def test_existing_prices_kept_after_switch_to_dollars(self):
        self.assertEqual(Plan.objects.get(code="weekly").price_usd, Decimal("0.82"))
        self.assertEqual(Plan.objects.get(code="weekly").price, 500)
        self.assertEqual(Plan.objects.get(code="monthly").price, 1500)

    def test_rounding_and_minimum(self):
        pricing = PricingSettings.load()
        self.assertEqual(local_amount(Decimal("0.99"), pricing), 600)   # 603,9 → 600
        self.assertEqual(local_amount(Decimal("2.99"), pricing), 1800)  # 1823,9 → 1800
        self.assertEqual(local_amount(Decimal("0.10"), pricing), 200)   # minimum GeniusPay

    def test_public_plans_show_dollars_and_cfa(self):
        res = self.client.get(reverse("subscription-plans"))
        weekly = res.json()[0]
        self.assertEqual(weekly["display_currency"], "USD")
        self.assertEqual(weekly["price_usd"], 0.82)
        self.assertEqual(weekly["price"], 500)
        self.assertEqual(weekly["currency"], "XOF")
        self.assertEqual(weekly["local_prices"], {"XAF": 500, "XOF": 500})


@override_settings(**KEYS)
class UsdCheckoutTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("usd@example.com", "Drama-Secret-2026")
        self.client.force_authenticate(self.user)
        plan = Plan.objects.get(code="monthly")
        plan.price_usd = Decimal("2.99")
        plan.save()

    def checkout(self):
        with mock.patch("apps.payments.geniuspay.urllib.request.urlopen", return_value=FakeResponse(CREATED)) as op:
            res = self.client.post(reverse("payment-checkout"), {"plan": "monthly", "method": "card"}, format="json")
        return res, op

    def test_amount_computed_from_dollars_and_sent_in_xof(self):
        res, op = self.checkout()
        self.assertEqual(res.status_code, 201, res.content)
        sent = __import__("json").loads(op.call_args.args[0].data.decode())
        self.assertEqual(sent["amount"], 1800)
        self.assertEqual(sent["currency"], "XOF")
        tx = Transaction.objects.get()
        self.assertEqual((tx.amount, tx.currency, tx.amount_usd, tx.usd_rate), (1800, "XOF", Decimal("2.99"), Decimal("610.00")))
        self.assertEqual(res.json()["amount_usd"], 2.99)

    def test_rate_change_applies_to_next_payment(self):
        pricing = PricingSettings.load()
        pricing.usd_rate = Decimal("650")
        pricing.save()
        self.checkout()
        self.assertEqual(Transaction.objects.get().amount, 1950)  # 2,99 × 650 = 1943,5 → 1950

    def confirm(self, **data):
        tx = Transaction.objects.get()
        payload = {"status": "completed", "amount": tx.amount, "reference": tx.reference, **data}
        with mock.patch("apps.payments.geniuspay.get_payment", return_value=payload):
            return self.client.get(reverse("payment-status", args=[tx.public_id])).data

    def test_completed_in_xof_unlocks(self):
        self.checkout()
        self.assertEqual(self.confirm(currency="XOF", environment="sandbox")["status"], "completed")
        self.assertTrue(has_active_subscription(self.user))

    def test_other_currency_refused(self):
        self.checkout()
        self.assertEqual(self.confirm(currency="USD")["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))
        self.assertTrue(TransactionEvent.objects.filter(type=TransactionEvent.VERIFICATION_FAILED).exists())

    def test_other_reference_refused(self):
        self.checkout()
        self.assertEqual(self.confirm(reference="MTX-AUTRE")["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))

    @override_settings(GENIUSPAY_API_KEY="pk_live_x", GENIUSPAY_API_SECRET="sk_live_x")
    def test_sandbox_payment_refused_with_live_keys(self):
        self.checkout()
        self.assertEqual(self.confirm(environment="sandbox")["status"], "failed")
        self.assertFalse(has_active_subscription(self.user))


class PricingAdminTests(APITestCase):
    def setUp(self):
        self.boss = User.objects.create_user("tarifs@example.com", "Drama-Secret-2026")
        StaffMember.objects.create(user=self.boss, role=Role.objects.create(name="Tarifs", permissions=["pricing.manage"]))
        self.viewer = User.objects.create_user("compta@example.com", "Drama-Secret-2026")
        StaffMember.objects.create(user=self.viewer, role=Role.objects.create(name="Lecture", permissions=["transactions.view"]))

    def test_permission_required(self):
        self.client.force_authenticate(self.viewer)
        self.assertEqual(self.client.get(reverse("backoffice:pricing")).status_code, 403)
        self.assertEqual(self.client.patch(reverse("backoffice:pricing"), {"usd_rate": 700}, format="json").status_code, 403)

    def test_change_rate_recomputes_plans(self):
        self.client.force_authenticate(self.boss)
        res = self.client.patch(reverse("backoffice:pricing"), {"usd_rate": "650"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Plan.objects.get(code="weekly").price, 550)  # 0,82 × 650 = 533 → 550
        self.assertEqual(self.client.patch(reverse("backoffice:pricing"), {"usd_rate": 5}, format="json").status_code, 400)

    def test_change_plan_price(self):
        self.client.force_authenticate(self.boss)
        url = reverse("backoffice:pricing-plan", args=["weekly"])
        res = self.client.patch(url, {"price_usd": "0.99"}, format="json")
        self.assertEqual(res.status_code, 200)
        weekly = next(p for p in res.json()["plans"] if p["code"] == "weekly")
        self.assertEqual((weekly["price_usd"], weekly["price_local"]), (0.99, 600))
        self.assertEqual(self.client.patch(url, {"price_usd": "0.05"}, format="json").status_code, 400)

    def test_cannot_disable_every_plan(self):
        self.client.force_authenticate(self.boss)
        self.client.patch(reverse("backoffice:pricing-plan", args=["weekly"]), {"is_active": False}, format="json")
        res = self.client.patch(reverse("backoffice:pricing-plan", args=["monthly"]), {"is_active": False}, format="json")
        self.assertEqual(res.status_code, 400)
