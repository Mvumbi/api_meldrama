"""Encaissements séparés par canal : Mobile Money en XAF/XOF/CDF, carte en USD, page Chariow."""

from django.utils import timezone

from apps.payments.models import Transaction
from apps.subscriptions.models import Plan

from . import stats
from .tests import BaseAdminTest


class ChannelTests(BaseAdminTest):
    def tx(self, method, currency, amount, fees=0):
        return Transaction.objects.create(
            user=self.viewer, plan=Plan.objects.get(code="weekly"), method=method, currency=currency, amount=amount,
            fees=fees, status=Transaction.STATUS_COMPLETED, completed_at=timezone.now(),
        )

    def test_each_currency_counted_with_its_payment_method_only(self):
        self.tx("mobile_money", "XAF", 500, 21)
        self.tx("mobile_money", "CDF", 1900)
        self.tx("card", "USD", 82)          # 0,82 USD (centimes)
        self.tx("card", "XAF", 500)         # ancien prestataire : exclu
        self.tx("mobile_money", "GHS", 10)  # devise non prise en charge : exclue
        self.tx("partner", "USD", 300)      # page Chariow : 3,00 USD
        channels = stats.revenue_channels(Transaction.objects.all())
        mm, card, partner = channels
        self.assertEqual((partner["key"], partner["count"], partner["currencies"][0]["amount"]), ("partner", 1, 3.0))
        self.assertEqual([c["currency"] for c in mm["currencies"]], ["XAF", "XOF", "CDF"])
        self.assertEqual([c["currency"] for c in card["currencies"]], ["USD"])
        xaf = mm["currencies"][0]
        self.assertEqual((xaf["count"], xaf["amount"], xaf["fees"], xaf["net"]), (1, 500, 21, 479))
        self.assertEqual(mm["currencies"][1]["count"], 0)
        self.assertEqual((card["count"], card["currencies"][0]["amount"]), (1, 0.82))

    def test_overview_exposes_channels(self):
        self.tx("mobile_money", "XOF", 500)
        self.login(self.superuser)
        res = self.client.get("/api/admin/overview/")
        self.assertEqual(res.status_code, 200)
        keys = [c["key"] for c in res.data["kpis"]["channels"]]
        self.assertEqual(keys, ["mobile_money", "card", "partner"])
        self.assertIn("USD", res.data["charts"]["revenue_by_currency"])
