"""Sections reprises de l'admin Django et actions de sécurité sur les comptes."""

import io
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from apps.accounts import lockout
from apps.catalog.models import Banner, Category, PlatformSettings
from apps.payments.models import Country, Operator, WebhookEvent
from apps.subscriptions.models import Subscription
from apps.subscriptions.services import has_active_subscription

from .models import AdminActionLog, Visit
from .notifications import payload
from .tests import BaseAdminTest, User


def png(name="img.png", size=(40, 20)):
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 40)).save(buf, "PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class SecurityActionTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        self.login(self.superuser)

    def test_unlock_and_lock_from_dashboard(self):
        lockout.lock(self.viewer, "test")
        row = self.client.get(f"/api/admin/users/{self.viewer.pk}/").json()
        self.assertEqual(row["security"]["state"], "locked")
        res = self.client.patch(f"/api/admin/users/{self.viewer.pk}/", {"action": "unlock"}, format="json")
        self.assertEqual(res.json()["security"]["state"], "ok")
        self.assertTrue(AdminActionLog.objects.filter(action="user.unlock").exists())
        res = self.client.patch(f"/api/admin/users/{self.viewer.pk}/", {"action": "lock", "reason": "fraude"}, format="json")
        self.assertEqual(res.json()["security"]["state"], "locked")
        # Jamais un membre de l'équipe ni soi-même
        res = self.client.patch(f"/api/admin/users/{self.superuser.pk}/", {"action": "lock"}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_locked_filter_and_last_seen_from_visits(self):
        lockout.lock(self.viewer)
        rows = self.client.get("/api/admin/users/?filter=locked").json()["results"]
        self.assertEqual([r["id"] for r in rows], [self.viewer.pk])
        other = User.objects.create_user(email="actif@test.com", password="Passw0rd!x")
        Visit.objects.create(visitor="v1", day=timezone.localdate(), user=other)
        row = next(r for r in self.client.get("/api/admin/users/").json()["results"] if r["id"] == other.pk)
        self.assertIsNotNone(row["last_login"])  # plus « Jamais » s'il a utilisé le site connecté

    def test_purge_unverified(self):
        bot = User.objects.create_user(email="bot@test.com", password="Passw0rd!x")
        User.objects.filter(pk=bot.pk).update(date_joined=timezone.now() - timedelta(hours=3))
        User.objects.filter(pk=self.viewer.pk).update(email_verified_at=timezone.now(),
                                                      date_joined=timezone.now() - timedelta(hours=3))
        self.assertEqual(self.client.get("/api/admin/users/purge-unverified/?hours=1").json()["count"], 1)
        res = self.client.post("/api/admin/users/purge-unverified/", {"hours": 1}, format="json")
        self.assertEqual(res.json()["deleted"], 1)
        self.assertFalse(User.objects.filter(pk=bot.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.viewer.pk).exists())

    def test_notification_read_one_by_one(self):
        User.objects.filter(pk=self.viewer.pk).update(email_verified_at=timezone.now())
        data = self.client.get("/api/admin/notifications/").json()
        item = data["items"][0]
        self.assertTrue(item["unread"])
        before = data["unread"]
        data = self.client.post("/api/admin/notifications/", {"id": item["id"]}, format="json").json()
        self.assertEqual(data["unread"], before - 1)
        self.assertFalse(next(i for i in data["items"] if i["id"] == item["id"])["unread"])

    def test_unverified_signups_not_notified(self):
        User.objects.create_user(email="robot@test.com", password="Passw0rd!x")
        feed = payload(self.superuser, {"users.view"})
        self.assertFalse(any("robot@test.com" in i["body"] for i in feed["items"]))


class ManageSectionTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        self.login(self.superuser)

    def test_categories_crud(self):
        res = self.client.post("/api/admin/categories/", {"name": "Vengeance"}, format="json")
        self.assertEqual(res.status_code, 201)
        cid = res.json()["id"]
        self.assertEqual(self.client.post("/api/admin/categories/", {"name": "Vengeance"}, format="json").status_code, 400)
        res = self.client.patch(f"/api/admin/categories/{cid}/", {"is_active": False, "order": 3}, format="json")
        self.assertFalse(res.json()["is_active"])
        self.assertEqual(self.client.delete(f"/api/admin/categories/{cid}/").status_code, 204)
        self.assertFalse(Category.objects.filter(pk=cid).exists())

    def test_banner_with_image(self):
        res = self.client.post("/api/admin/banners/", {"title": "Noël", "image": png()}, format="multipart")
        self.assertEqual(res.status_code, 201, res.content)
        bid = res.json()["id"]
        res = self.client.post("/api/admin/banners/", {"title": "Sans image"}, format="multipart")
        self.assertEqual(res.status_code, 400)
        res = self.client.patch(f"/api/admin/banners/{bid}/", {"is_active": "false"}, format="multipart")
        self.assertFalse(res.json()["visible_now"])
        self.assertEqual(self.client.delete(f"/api/admin/banners/{bid}/").status_code, 204)
        self.assertFalse(Banner.objects.exists())

    def test_uploaded_image_gets_random_name_and_real_extension(self):
        """Une vraie image envoyée sous le nom « page.html » est enregistrée en .png, sous un nom aléatoire."""
        res = self.client.post("/api/admin/banners/", {"title": "Piège", "image": png("page.html")}, format="multipart")
        self.assertEqual(res.status_code, 201, res.content)
        name = Banner.objects.get().image.name
        self.assertTrue(name.endswith(".png"), name)
        self.assertNotIn("page", name)

    def test_settings(self):
        res = self.client.patch("/api/admin/settings/", {"free_episodes_count": 4}, format="json")
        self.assertEqual(res.json()["free_episodes_count"], 4)
        self.assertEqual(PlatformSettings.load().free_episodes_count, 4)
        self.assertEqual(self.client.patch("/api/admin/settings/", {"free_episodes_count": 99}, format="json").status_code, 400)

    def test_countries_and_operators(self):
        data = self.client.get("/api/admin/countries/").json()
        cg = next(c for c in data["countries"] if c["code"] == "CG")
        self.assertTrue(cg["covered"])
        orange = next(o for o in cg["operators"] if o["code"] == "orange")
        # Opérateur choisi sur la page Chariow : un opérateur actif est payable.
        self.assertEqual(orange["payable"], Operator.objects.get(country__code="CG", code="orange").is_active)
        mtn = Operator.objects.get(country__code="CG", code="mtn")
        res = self.client.patch(f"/api/admin/operators/{mtn.pk}/", {"prefixes": "06, 04", "logo": png("mtn.png")},
                                format="multipart")
        self.assertEqual(res.status_code, 200, res.content)
        mtn.refresh_from_db()
        self.assertEqual(mtn.prefixes, "06,04")
        self.assertTrue(mtn.logo)
        res = self.client.patch(f"/api/admin/operators/{mtn.pk}/", {"prefixes": "0a"}, format="multipart")
        self.assertEqual(res.status_code, 400)
        country = Country.objects.get(code="GA")
        self.client.patch(f"/api/admin/countries/{country.pk}/", {"mobile_money_enabled": False}, format="json")
        country.refresh_from_db()
        self.assertFalse(country.mobile_money_enabled)

    def test_grant_and_revoke_premium(self):
        res = self.client.post("/api/admin/subscriptions/", {"user": self.viewer.pk, "plan": "weekly", "days": 3},
                               format="json")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(has_active_subscription(self.viewer))
        sub = Subscription.objects.get(user=self.viewer)
        self.assertEqual((sub.source, (sub.end_at - sub.start_at).days), ("admin", 3))
        listing = self.client.get(f"/api/admin/subscriptions/?user={self.viewer.pk}").json()
        self.assertEqual(listing["count"], 1)
        self.client.patch(f"/api/admin/subscriptions/{sub.pk}/", {"action": "revoke"}, format="json")
        self.assertFalse(has_active_subscription(self.viewer))

    def test_logs_mask_phones_and_need_permission(self):
        WebhookEvent.objects.create(event_type="payment.collected", signature_valid=True,
                                    payload={"data": {"payerPhone": "242061234567"}})
        rows = self.client.get("/api/admin/logs/webhooks/").json()["results"]
        self.assertNotIn("061234567", str(rows[0]["payload"]))
        self.assertEqual(self.client.get("/api/admin/logs/provider-calls/").status_code, 200)
        accountant = self.make_staff("compta2@test.com", self.accountant_role)
        self.login(accountant)
        self.assertEqual(self.client.get("/api/admin/logs/webhooks/").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/subscriptions/", {"user": 1, "plan": "weekly"}, format="json").status_code, 403)
