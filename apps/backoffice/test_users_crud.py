"""Tableau de bord : créer, modifier et supprimer des comptes clients."""

from apps.payments.models import Transaction
from apps.subscriptions.models import Plan

from .models import AdminActionLog
from .tests import BaseAdminTest, User


class UserCrudTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        self.login(self.superuser)

    def test_create_user_with_and_without_password(self):
        res = self.client.post("/api/admin/users/", {
            "email": "Nouveau@Test.com", "full_name": "  Awa   Mbemba ", "phone": "+242 06 123 45 67",
            "password": "Tr3s-Solide!2026",
        }, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        u = User.objects.get(email="nouveau@test.com")
        self.assertEqual(u.full_name, "Awa Mbemba")
        self.assertEqual(u.phone, "+242061234567")
        self.assertTrue(u.check_password("Tr3s-Solide!2026"))
        self.assertIsNotNone(u.email_verified_at)
        log = AdminActionLog.objects.get(action="user.create")
        self.assertNotIn("Tr3s-Solide", str(log.details))

        res = self.client.post("/api/admin/users/", {"email": "sans@test.com"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(User.objects.get(email="sans@test.com").has_usable_password())

    def test_create_validation(self):
        cases = [
            ({"email": "pas-un-email"}, "email"),
            ({"email": "USER@test.com"}, "email"),  # déjà inscrit
            ({"email": "a@test.com", "phone": "06abc"}, "phone"),
            ({"email": "a@test.com", "phone": "061234567"}, "phone"),  # sans indicatif
            ({"email": "a@test.com", "phone": "+2420612345678901"}, "phone"),  # trop long
            ({"email": "a@test.com", "full_name": "<script>"}, "full_name"),
            ({"email": "a@test.com", "password": "123"}, "password"),
        ]
        for body, field in cases:
            with self.subTest(body):
                res = self.client.post("/api/admin/users/", body, format="json")
                self.assertEqual(res.status_code, 400)
                self.assertIn(field, res.data)

    def test_edit_user_and_sign_out_on_email_change(self):
        res = self.client.patch(f"/api/admin/users/{self.viewer.pk}/", {
            "full_name": "Jean Kabila", "phone": "00243812345678", "email": "nouvelle@test.com",
        }, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.viewer.refresh_from_db()
        self.assertEqual(self.viewer.email, "nouvelle@test.com")
        self.assertEqual(self.viewer.phone, "+243812345678")
        self.assertEqual(sorted(res.data["changed"]), ["email", "full_name", "phone"])

    def test_cannot_edit_team_or_self(self):
        staff = self.make_staff("compta@test.com", self.accountant_role)
        self.assertEqual(self.client.patch(f"/api/admin/users/{staff.pk}/", {"full_name": "X"}, format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"/api/admin/users/{self.superuser.pk}/", {"full_name": "X"}, format="json").status_code, 400)
        self.assertEqual(self.client.delete(f"/api/admin/users/{staff.pk}/", {"confirm": staff.email}, format="json").status_code, 403)

    def test_delete_requires_email_confirmation(self):
        url = f"/api/admin/users/{self.viewer.pk}/"
        self.assertEqual(self.client.delete(url, {"confirm": "autre@test.com"}, format="json").status_code, 400)
        res = self.client.delete(url, {"confirm": "USER@test.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["mode"], "deleted")
        self.assertFalse(User.objects.filter(pk=self.viewer.pk).exists())
        self.assertTrue(AdminActionLog.objects.filter(action="user.delete").exists())

    def test_delete_user_with_payments_is_anonymized(self):
        plan = Plan.objects.get(code="weekly")
        Transaction.objects.create(user=self.viewer, plan=plan, method="mobile_money", amount=500, currency="XOF")
        res = self.client.delete(f"/api/admin/users/{self.viewer.pk}/", {"confirm": "user@test.com"}, format="json")
        self.assertEqual(res.data["mode"], "anonymized")
        self.viewer.refresh_from_db()
        self.assertFalse(self.viewer.is_active)
        self.assertTrue(self.viewer.email.endswith("@deleted.meldrama.invalid"))
        self.assertEqual(self.viewer.phone, "")
        self.assertFalse(self.viewer.has_usable_password())

    def test_permission_required(self):
        viewer_role_user = self.make_staff("lecteur@test.com", self.accountant_role)
        self.login(viewer_role_user)
        self.assertEqual(self.client.post("/api/admin/users/", {"email": "x@test.com"}, format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/admin/users/{self.viewer.pk}/", {"confirm": "user@test.com"}, format="json").status_code, 403)

    def test_profile_phone_validation(self):
        self.login(self.viewer)
        res = self.client.patch("/api/auth/me/", {"phone": "+242 06 123 45 67"}, format="json")
        self.assertEqual(res.data["phone"], "+242061234567")
        self.assertEqual(self.client.patch("/api/auth/me/", {"phone": "abc"}, format="json").status_code, 400)
        self.assertEqual(self.client.patch("/api/auth/me/", {"phone": ""}, format="json").status_code, 200)
