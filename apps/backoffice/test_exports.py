"""Exports PDF des pages Utilisateurs, Abonnements et Tarifs."""

from datetime import timedelta

from django.utils import timezone

from apps.payments.models import Transaction
from apps.subscriptions.models import Plan, Subscription

from .models import AdminActionLog, Role, StaffMember
from .tests import BaseAdminTest, User


class ListExportTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        plan = Plan.objects.get(code="weekly")
        sub = Subscription.objects.create(user=self.viewer, plan=plan, start_at=now - timedelta(days=1),
                                          end_at=now + timedelta(days=6), amount_paid=2500)
        Transaction.objects.create(user=self.viewer, plan=plan, method=Transaction.METHOD_PARTNER, gateway="chariow",
                                   amount=2500, currency="CDF", amount_usd=plan.price_usd,
                                   status=Transaction.STATUS_COMPLETED, completed_at=now, subscription=sub)
        Subscription.objects.create(user=self.superuser, plan=plan, start_at=now - timedelta(days=20),
                                    end_at=now - timedelta(days=13), source=Subscription.SOURCE_ADMIN)

    def assert_pdf(self, url, name):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertIn(name, r["Content-Disposition"])
        return r

    def test_superuser_exports_all_three(self):
        self.login(self.superuser)
        self.assert_pdf("/api/admin/users/export.pdf?filter=subscribed&joined_days=1", "meldrama-utilisateurs-")
        self.assert_pdf("/api/admin/subscriptions/export.pdf?state=active", "meldrama-abonnements-")
        self.assert_pdf("/api/admin/pricing/export.pdf", "meldrama-tarifs-")
        self.assertEqual(AdminActionLog.objects.filter(action="report.pdf").count(), 3)

    def test_export_permission_required(self):
        role = Role.objects.create(name="Lecteur sans export", permissions=["users.view"])
        member = User.objects.create_user(email="lecteur@test.com", password="Passw0rd!x")
        StaffMember.objects.create(user=member, role=role)
        self.login(member)
        self.assertEqual(self.client.get("/api/admin/users/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/users/export.pdf").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/subscriptions/export.pdf").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/pricing/export.pdf").status_code, 403)

    def test_list_filters_unchanged(self):
        self.login(self.superuser)
        data = self.client.get("/api/admin/users/?filter=subscribed").json()
        self.assertEqual([u["email"] for u in data["results"]], [self.viewer.email])
        data = self.client.get("/api/admin/subscriptions/?state=ended").json()
        self.assertEqual(len(data["results"]), 1)
        # « Aujourd'hui » : abonnement commencé hier exclu, aucun commencé aujourd'hui.
        self.assertEqual(self.client.get("/api/admin/subscriptions/?state=&started_days=1").json()["count"], 0)
        self.assertEqual(self.client.get("/api/admin/subscriptions/?state=&started_days=7").json()["count"], 1)

    def test_empty_lists_still_render(self):
        self.login(self.superuser)
        self.assert_pdf("/api/admin/users/export.pdf?search=personne-introuvable", "meldrama-utilisateurs-")
        self.assert_pdf("/api/admin/subscriptions/export.pdf?search=personne", "meldrama-abonnements-")
