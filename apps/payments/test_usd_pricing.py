"""Prix en dollars, montant débité dans la devise du pays (XAF, XOF ou CDF), tarifs du tableau de bord."""

import json
from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.backoffice.models import Role, StaffMember
from apps.subscriptions.models import Plan, PricingSettings
from apps.subscriptions.pricing import local_amount

from .models import Transaction
from .tests import PaymentTestCase


class PricingMathTests(APITestCase):
    def test_existing_prices_kept_after_switch_to_dollars(self):
        self.assertEqual(Plan.objects.get(code="weekly").price_usd, Decimal("0.82"))
        self.assertEqual(Plan.objects.get(code="weekly").price, 500)
        self.assertEqual(Plan.objects.get(code="monthly").price, 1500)

    def test_rounding_and_minimum(self):
        pricing = PricingSettings.load()
        self.assertEqual(local_amount(Decimal("0.99"), pricing), 600)   # 603,9 → 600
        self.assertEqual(local_amount(Decimal("2.99"), pricing), 1800)  # 1823,9 → 1800
        self.assertEqual(local_amount(Decimal("0.10"), pricing), 200)   # minimum 200 F CFA
        self.assertEqual(local_amount(Decimal("0.82"), pricing, "CDF"), 1900)  # 1886 → 1900 FC
        self.assertEqual(local_amount(Decimal("0.10"), pricing, "CDF"), 500)   # minimum 500 FC

    def test_public_plans_show_dollars_and_each_currency(self):
        weekly = self.client.get(reverse("subscription-plans")).json()[0]
        self.assertEqual((weekly["display_currency"], weekly["price_usd"], weekly["price"]), ("USD", 0.82, 500))
        self.assertEqual(weekly["local_prices"], {"XAF": 500, "XOF": 500, "CDF": 1900})


class UsdCheckoutTests(PaymentTestCase):
    def setUp(self):
        super().setUp()
        plan = Plan.objects.get(code="monthly")
        plan.price_usd = Decimal("2.99")
        plan.save()

    def test_amount_from_dollars_in_country_currency(self):
        res, sent = self.checkout(plan="monthly", country="SN")
        self.assertEqual(res.status_code, 201, res.content)
        body = json.loads(sent[-1].data.decode())
        self.assertEqual((body["amount"], body["currency"]), (1800, "XOF"))
        tx = Transaction.objects.get()
        self.assertEqual((tx.amount, tx.currency, tx.amount_usd, tx.usd_rate), (1800, "XOF", Decimal("2.99"), Decimal("610.00")))
        self.assertEqual(res.json()["amount_usd"], 2.99)

    def test_cdf_uses_its_own_rate(self):
        res, sent = self.checkout(plan="monthly", country="CD")
        body = json.loads(sent[-1].data.decode())
        self.assertEqual((body["amount"], body["currency"]), (690000, "CDF"))  # 2,99 × 2300 = 6877 → 6900 FC
        self.assertEqual(Transaction.objects.get().usd_rate, Decimal("2300.00"))

    def test_rate_change_applies_to_next_payment(self):
        pricing = PricingSettings.load()
        pricing.usd_rate = Decimal("650")
        pricing.save()
        self.checkout(plan="monthly", country="CM")
        self.assertEqual(Transaction.objects.get().amount, 1950)  # 2,99 × 650 = 1943,5 → 1950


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

    def test_change_rates_recomputes_plans(self):
        self.client.force_authenticate(self.boss)
        res = self.client.patch(reverse("backoffice:pricing"), {"usd_rate": "650", "cdf_rate": "2500"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(Plan.objects.get(code="weekly").price, 550)  # 0,82 × 650 = 533 → 550
        weekly = next(p for p in res.json()["plans"] if p["code"] == "weekly")
        self.assertEqual(weekly["price_cdf"], 2100)  # 0,82 × 2500 = 2050 → 2100
        self.assertEqual(self.client.patch(reverse("backoffice:pricing"), {"usd_rate": 5}, format="json").status_code, 400)
        self.assertEqual(self.client.patch(reverse("backoffice:pricing"), {"cdf_rate": 5}, format="json").status_code, 400)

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
        self.client.patch(reverse("backoffice:pricing-plan", args=["yearly"]), {"is_active": False}, format="json")
        res = self.client.patch(reverse("backoffice:pricing-plan", args=["monthly"]), {"is_active": False}, format="json")
        self.assertEqual(res.status_code, 400)
