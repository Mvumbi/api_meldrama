"""Offre Annuelle : 50 $ pour 365 jours, montants locaux, cumul avec un accès en cours, paiement."""

import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.payments.models import Transaction
from apps.payments.test_reeserva import RS_KEYS
from apps.payments.tests import FakeResponse
from apps.subscriptions.models import Plan
from apps.subscriptions.services import current_end_at, grant_subscription


class YearlyPlanTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("annuel@example.com", "Drama-Secret-2026", email_verified_at=timezone.now())
        self.yearly = Plan.objects.get(code="yearly")

    def test_plan_created_with_right_price(self):
        self.assertEqual((self.yearly.name, self.yearly.price_usd, self.yearly.duration_days), ("Annuel", Decimal("50.00"), 365))
        plans = {p["code"]: p for p in self.client.get(reverse("subscription-plans")).json()}
        y = plans["yearly"]
        self.assertEqual(y["price_usd"], 50.0)
        self.assertEqual(y["local_prices"], {"XAF": 30500, "XOF": 30500, "CDF": 115000})  # 50 × 610 ; 50 × 2300
        self.assertEqual(y["price_per_month_usd"], 4.17)  # 50 / 12
        self.assertIn("savings_percent", y)

    def test_one_full_year_of_access(self):
        sub = grant_subscription(self.user, self.yearly, amount_paid=30500)
        self.assertEqual((sub.end_at - sub.start_at).days, 365)

    def test_yearly_added_after_current_access(self):
        weekly = Plan.objects.get(code="weekly")
        first = grant_subscription(self.user, weekly)
        grant_subscription(self.user, self.yearly)
        self.assertEqual((current_end_at(self.user) - first.start_at).days, 7 + 365)  # aucun jour perdu

    @override_settings(**RS_KEYS)
    def test_pay_yearly_by_mobile_money_in_cdf(self):
        self.client.force_authenticate(self.user)
        sent = []

        def fake(req, timeout=None):
            body = json.loads(req.data.decode()) if req.data else {}
            sent.append(body)
            return FakeResponse({"success": True, "data": {"id": "pay_Y", "status": "PENDING", "type": "COLLECTION",
                                                           "amount": str(body.get("amount")), "currency": body.get("currency")}}, 202)

        with mock.patch("apps.payments.reeserva.urllib.request.urlopen", side_effect=fake):
            res = self.client.post(reverse("payment-checkout"), {
                "plan": "yearly", "method": "mobile_money", "country": "CD", "operator": "mpesa", "phone": "0812345678",
            }, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual((sent[0]["amount"], sent[0]["currency"]), (115000, "CDF"))
        tx = Transaction.objects.get()
        self.assertEqual((tx.plan.code, tx.amount_usd), ("yearly", Decimal("50.00")))
