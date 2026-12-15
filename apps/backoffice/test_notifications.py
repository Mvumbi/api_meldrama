from django.utils import timezone

from apps.catalog.models import Episode, Series
from apps.payments.models import Transaction
from apps.subscriptions.models import Plan

from .models import AdminActionLog
from .tests import BaseAdminTest


class NotificationTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        self.plan = Plan.objects.filter(is_active=True).first() or Plan.objects.first()
        now = timezone.now()
        self.paid = Transaction.objects.create(
            user=self.viewer, plan=self.plan, method="mobile_money", amount=1500, currency="XAF",
            status="completed", completed_at=now,
        )
        Transaction.objects.create(
            user=self.viewer, plan=self.plan, method="mobile_money", amount=500, currency="CDF",
            status="failed", failure_reason="Solde insuffisant",
        )
        series = Series.objects.create(title="Test série", slug="test-serie")
        Episode.objects.create(series=series, number=1, status=Episode.STATUS_ERROR, video_updated_at=now)

    def test_feed_depends_on_permissions(self):
        accountant = self.make_staff("compta@test.com", self.accountant_role)
        self.login(accountant)
        data = self.client.get("/api/admin/notifications/").json()
        types = {i["type"] for i in data["items"]}
        self.assertIn("payment", types)
        self.assertIn("payment_failed", types)
        self.assertIn("video_error", types)  # le rôle Comptable voit les séries
        self.assertNotIn("signup", types)  # mais pas les utilisateurs
        pay = next(i for i in data["items"] if i["type"] == "payment")
        self.assertIn("1 500 FCFA", pay["title"])
        self.assertEqual(pay["link"], f"/admin/transactions?search={self.paid.public_id}")

        self.login(self.superuser)
        types = {i["type"] for i in self.client.get("/api/admin/notifications/").json()["items"]}
        self.assertIn("signup", types)

    def test_mark_as_read(self):
        self.login(self.superuser)
        first = self.client.get("/api/admin/notifications/").json()
        self.assertGreater(first["unread"], 0)
        after = self.client.post("/api/admin/notifications/").json()
        self.assertEqual(after["unread"], 0)
        self.assertEqual(self.client.get("/api/admin/notifications/").json()["unread"], 0)

    def test_regular_user_refused(self):
        self.assertEqual(self.client.get("/api/admin/notifications/").status_code, 401)
        self.login(self.viewer)
        self.assertEqual(self.client.get("/api/admin/notifications/").status_code, 403)


class ExtraFiltersTests(BaseAdminTest):
    def test_users_filters(self):
        self.login(self.superuser)
        self.assertEqual(self.client.get("/api/admin/users/?filter=buyers").json()["count"], 0)
        self.assertGreaterEqual(self.client.get("/api/admin/users/?filter=never_bought").json()["count"], 2)
        self.assertEqual(self.client.get("/api/admin/users/?joined_days=7").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/users/?country=CG").json()["count"], 0)

    def test_audit_search_and_period(self):
        AdminActionLog.objects.create(actor=self.superuser, action="series.create", target_repr="Mon drame")
        AdminActionLog.objects.create(actor=self.superuser, action="pricing.update", target_repr="Tarifs")
        self.login(self.superuser)
        res = self.client.get("/api/admin/audit/?search=drame&days=7").json()
        self.assertEqual(res["count"], 1)
        self.assertEqual(self.client.get("/api/admin/audit/?search=127.0").status_code, 200)


class TodoTests(BaseAdminTest):
    def test_overview_lists_things_to_do(self):
        from apps.catalog.models import Episode, Series
        s = Series.objects.create(title="Brouillon", slug="brouillon")
        Episode.objects.create(series=s, number=1, status=Episode.STATUS_ERROR)
        self.login(self.superuser)
        todo = {t["key"]: t["count"] for t in self.client.get("/api/admin/overview/").json()["todo"]}
        self.assertEqual(todo["video_error"], 1)
        self.assertGreaterEqual(todo["series_draft"], 1)
