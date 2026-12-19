from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User

from .models import Plan
from .services import current_end_at, grant_subscription, has_active_subscription


class SubscriptionTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("abonne@example.com", "Drama-Secret-2026")
        self.weekly = Plan.objects.get(code="weekly")
        self.monthly = Plan.objects.get(code="monthly")

    def test_default_plans_exist(self):
        res = self.client.get(reverse("subscription-plans"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([(p["code"], p["price"]) for p in res.data], [("weekly", 500), ("monthly", 1500), ("yearly", 30500)])

    def test_renewal_before_expiry_stacks_days(self):
        first = grant_subscription(self.user, self.weekly)
        second = grant_subscription(self.user, self.monthly)
        self.assertEqual(second.start_at, first.end_at)
        self.assertEqual(current_end_at(self.user), first.end_at + timedelta(days=30))
        self.assertTrue(has_active_subscription(self.user))

    def test_me_endpoint(self):
        self.client.force_authenticate(self.user)
        self.assertFalse(self.client.get(reverse("subscription-me")).data["is_active"])
        grant_subscription(self.user, self.weekly)
        data = self.client.get(reverse("subscription-me")).data
        self.assertTrue(data["is_active"])
        self.assertEqual(data["plan"], "weekly")
        self.assertGreater(data["end_at"], timezone.now() + timedelta(days=6))
