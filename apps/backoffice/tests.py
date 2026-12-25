from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.models import Episode, EpisodeView, Series
from apps.payments.models import Transaction
from apps.subscriptions.models import Plan

from .models import AdminActionLog, Role, StaffMember, Visit
from .tracking import parse_user_agent

User = get_user_model()

CHROME_ANDROID = ("Mozilla/5.0 (Linux; Android 13; SM-A145F) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Mobile Safari/537.36")
SAFARI_MAC = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
              "Version/17.1 Safari/605.1.15")


class BaseAdminTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.superuser = User.objects.create_superuser(email="boss@meldrama.com", password="Sup3r-Secret!")
        self.admin_role = Role.objects.get(name="Administrateur")
        self.accountant_role = Role.objects.get(name="Comptable")
        self.viewer = User.objects.create_user(email="user@test.com", password="Passw0rd!x", full_name="Jean")

    def login(self, user):
        self.client.force_authenticate(user)

    def make_staff(self, email, role):
        u = User.objects.create_user(email=email, password="Passw0rd!x")
        StaffMember.objects.create(user=u, role=role)
        return u


class AccessTests(BaseAdminTest):
    def test_anonymous_and_regular_users_are_refused(self):
        self.assertEqual(self.client.get("/api/admin/overview/").status_code, 401)
        self.login(self.viewer)
        self.assertEqual(self.client.get("/api/admin/me/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/overview/").status_code, 403)

    def test_superuser_has_everything(self):
        self.login(self.superuser)
        me = self.client.get("/api/admin/me/").json()
        self.assertTrue(me["is_superuser"])
        self.assertIn("roles.manage", me["permissions"])
        for url in ["/api/admin/overview/", "/api/admin/audience/", "/api/admin/series/", "/api/admin/transactions/",
                    "/api/admin/users/", "/api/admin/roles/", "/api/admin/staff/", "/api/admin/audit/"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_role_limits_access(self):
        accountant = self.make_staff("compta@test.com", self.accountant_role)
        self.login(accountant)
        self.assertEqual(self.client.get("/api/admin/transactions/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/users/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/staff/").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/roles/", {"name": "X", "permissions": ["dashboard.view"]},
                                          format="json").status_code, 403)

    def test_inactive_staff_has_no_access(self):
        member = self.make_staff("off@test.com", self.admin_role)
        StaffMember.objects.filter(user=member).update(is_active=False)
        self.login(User.objects.get(pk=member.pk))
        self.assertEqual(self.client.get("/api/admin/me/").status_code, 403)

    def test_revenue_hidden_without_sales_permission(self):
        content = Role.objects.get(name="Gestionnaire de contenu")
        self.login(self.make_staff("contenu@test.com", content))
        data = self.client.get("/api/admin/overview/").json()
        self.assertEqual(data["kpis"]["revenue"], [])
        self.assertEqual(data["recent_transactions"], [])


class RolesAndStaffTests(BaseAdminTest):
    def test_create_role_and_unknown_permissions_are_dropped(self):
        self.login(self.superuser)
        r = self.client.post("/api/admin/roles/", {
            "name": "Analyste", "permissions": ["analytics.view", "hack.everything"],
        }, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["permissions"], ["analytics.view"])
        self.assertTrue(AdminActionLog.objects.filter(action="role.create").exists())

    def test_create_staff_with_generated_password(self):
        self.login(self.superuser)
        r = self.client.post("/api/admin/staff/", {
            "email": "Nouveau@Test.com", "full_name": "Nouvelle Personne", "role_id": self.accountant_role.pk,
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertTrue(body["created_account"])
        pwd = body["temporary_password"]
        user = User.objects.get(email="nouveau@test.com")
        self.assertTrue(user.check_password(pwd))
        self.assertEqual(user.staff_profile.role, self.accountant_role)

    def test_promote_existing_user(self):
        self.login(self.superuser)
        r = self.client.post("/api/admin/staff/", {"email": "user@test.com", "role_id": self.accountant_role.pk},
                             format="json")
        self.assertEqual(r.status_code, 201)
        self.assertFalse(r.json()["created_account"])
        self.assertNotIn("temporary_password", r.json())
        # Deux fois : refusé
        r = self.client.post("/api/admin/staff/", {"email": "user@test.com", "role_id": self.accountant_role.pk},
                             format="json")
        self.assertEqual(r.status_code, 400)

    def test_no_privilege_escalation(self):
        hr = Role.objects.create(name="RH", permissions=["staff.manage", "dashboard.view"])
        manager = self.make_staff("rh@test.com", hr)
        self.login(manager)
        # Ne peut pas donner le rôle Administrateur (plus de droits que lui)
        r = self.client.post("/api/admin/staff/", {"email": "x@test.com", "role_id": self.admin_role.pk},
                             format="json")
        self.assertEqual(r.status_code, 403)
        # Ne peut pas modifier son propre accès
        r = self.client.patch(f"/api/admin/staff/{manager.pk}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_system_role_cannot_be_deleted_and_used_role_protected(self):
        self.login(self.superuser)
        self.assertEqual(self.client.delete(f"/api/admin/roles/{self.admin_role.pk}/").status_code, 403)
        self.make_staff("c@test.com", self.accountant_role)
        self.assertEqual(self.client.delete(f"/api/admin/roles/{self.accountant_role.pk}/").status_code, 400)

    def test_cannot_deactivate_staff_from_users_page(self):
        member = self.make_staff("m@test.com", self.accountant_role)
        self.login(self.superuser)
        r = self.client.patch(f"/api/admin/users/{member.pk}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 403)
        r = self.client.patch(f"/api/admin/users/{self.viewer.pk}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 200)
        self.viewer.refresh_from_db()
        self.assertFalse(self.viewer.is_active)


class VisitTrackingTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_user_agent_parsing(self):
        self.assertEqual(parse_user_agent(CHROME_ANDROID),
                         {"device_type": "mobile", "os": "Android", "browser": "Chrome"})
        self.assertEqual(parse_user_agent(SAFARI_MAC),
                         {"device_type": "desktop", "os": "macOS", "browser": "Safari"})

    def test_bots_are_ignored(self):
        self.client.post("/api/analytics/visit/", {"path": "/"}, format="json",
                         HTTP_USER_AGENT="Mozilla/5.0 (compatible; Googlebot/2.1)")
        self.assertEqual(Visit.objects.count(), 0)

    def test_one_row_per_visitor_per_day(self):
        for path in ["/", "/explorer", "/serie/x"]:
            r = self.client.post("/api/analytics/visit/", {"path": path, "visitor_id": "abcdefgh12345678"},
                                 format="json", HTTP_USER_AGENT=CHROME_ANDROID)
            self.assertEqual(r.status_code, 204)
        visit = Visit.objects.get()
        self.assertEqual(visit.pageviews, 3)
        self.assertEqual(visit.landing_path, "/")
        self.assertEqual(visit.device_type, "mobile")
        self.assertEqual(len(visit.visitor), 64)  # empreinte, jamais l'identifiant brut

    @override_settings(WEB_PROXY_SECRET="s3cret-proxy-key")
    def test_geo_only_trusted_with_proxy_secret(self):
        self.client.post("/api/analytics/visit/", {"visitor_id": "visitor-aaaa-1111"}, format="json",
                         HTTP_USER_AGENT=SAFARI_MAC, HTTP_X_MELDRAMA_COUNTRY="CG",
                         HTTP_X_MELDRAMA_CITY="Pointe-Noire", HTTP_X_MELDRAMA_PROXY_KEY="faux")
        self.assertEqual(Visit.objects.get().country_code, "")
        self.client.post("/api/analytics/visit/", {"visitor_id": "visitor-bbbb-2222"}, format="json",
                         HTTP_USER_AGENT=SAFARI_MAC, HTTP_X_MELDRAMA_COUNTRY="CG",
                         HTTP_X_MELDRAMA_CITY="Pointe-Noire", HTTP_X_MELDRAMA_REGION="Kouilou",
                         HTTP_X_MELDRAMA_CLIENT_IP="41.202.1.2", HTTP_X_MELDRAMA_PROXY_KEY="s3cret-proxy-key")
        v = Visit.objects.exclude(country_code="").get()
        self.assertEqual((v.country_code, v.city), ("CG", "Pointe-Noire"))

    def test_app_platform_hints(self):
        self.client.post("/api/analytics/visit/", {"platform": "app", "os": "iOS", "visitor_id": "app-install-123456"},
                         format="json", HTTP_USER_AGENT="Dart/3.4 (dart:io)")
        v = Visit.objects.get()
        self.assertEqual((v.platform, v.os, v.device_type, v.browser), ("app", "iOS", "mobile", "Application"))


class StatsAndReportsTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        self.plan = Plan.objects.order_by("pk").first() or Plan.objects.create(
            code="weekly", name="Semaine", price=500, duration_days=7)
        self.series = Series.objects.create(title="Le secret", is_published=True)
        ep = Episode.objects.create(series=self.series, number=1, is_published=True)
        EpisodeView.objects.create(episode=ep, series=self.series, viewer="v" * 64)
        now = timezone.now()
        for status_, amount in [("completed", 1500), ("completed", 500), ("failed", 1500)]:
            Transaction.objects.create(
                user=self.viewer, plan=self.plan, series=self.series, method="partner", amount=amount,
                currency="USD", status=status_, completed_at=now if status_ == "completed" else None,
            )
        Transaction.objects.filter(amount=1500, status="completed").update(phone="=HYPERLINK(1)")

    def test_overview_figures(self):
        today = timezone.localdate()
        Visit.objects.create(visitor="a" * 64, day=today, country_code="CG", city="Brazzaville", device_type="mobile")
        Visit.objects.create(visitor="b" * 64, day=today - timedelta(days=1), country_code="CD", device_type="desktop")
        self.login(self.superuser)
        for days in (7, 365):
            audience = self.client.get(f"/api/admin/audience/?days={days}").json()
            self.assertEqual(audience["totals"]["visitors"], 2)
            self.assertEqual(sum(p["value"] for p in audience["visitors"]), 2)
        data = self.client.get("/api/admin/overview/?days=7").json()
        k = data["kpis"]
        self.assertEqual(k["sales"], 2)
        self.assertEqual(k["revenue"][0]["amount"], 20.0)  # 2 000 centimes de dollar
        self.assertEqual(k["series_published"], 1)
        self.assertEqual(data["top_series"][0]["title"], "Le secret")
        self.assertEqual(data["revenue_by_series"][0]["amount"], 20.0)
        self.assertEqual(len(data["charts"]["sales"]), 7)
        self.assertAlmostEqual(k["success_rate"], 66.7)
        self.assertEqual(k["visitors"], 2)

    def test_series_table_and_publish_toggle(self):
        self.login(self.superuser)
        rows = self.client.get("/api/admin/series/").json()["results"]
        self.assertEqual(rows[0]["views_period"], 1)
        self.assertEqual(rows[0]["revenue_period"][0]["amount"], 20.0)
        r = self.client.patch(f"/api/admin/series/{self.series.pk}/", {"is_published": False}, format="json")
        self.assertEqual(r.status_code, 200)
        self.series.refresh_from_db()
        self.assertFalse(self.series.is_published)

    def test_transactions_filters(self):
        self.login(self.superuser)
        data = self.client.get("/api/admin/transactions/?status=completed").json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["summary"]["revenue"][0]["amount"], 20.0)
        data = self.client.get("/api/admin/transactions/?search=user@test").json()
        self.assertEqual(data["count"], 3)

    def test_pdf_export(self):
        self.login(self.superuser)
        r = self.client.get("/api/admin/transactions/export.pdf?days=30")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertTrue(AdminActionLog.objects.filter(action="report.pdf").exists())

    def test_pdf_export_requires_export_permission(self):
        support = Role.objects.get(name="Support client")
        self.login(self.make_staff("support@test.com", support))
        self.assertEqual(self.client.get("/api/admin/transactions/export.pdf").status_code, 403)

    def test_csv_export(self):
        self.login(self.superuser)
        r = self.client.get("/api/admin/transactions/export.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Le secret", r.content.decode("utf-8"))

    def test_custom_period_validation(self):
        self.login(self.superuser)
        today = timezone.localdate()
        start = (today - timedelta(days=3)).isoformat()
        data = self.client.get(f"/api/admin/overview/?start={start}&end={today.isoformat()}").json()
        self.assertEqual(data["period"]["days"], 4)
        data = self.client.get("/api/admin/overview/?start=2000-01-01&end=2030-01-01").json()
        self.assertEqual(data["period"]["days"], 30)
