"""Limites de requêtes sur les actions sensibles du tableau de bord."""

from django.core.cache import cache
from django.urls import reverse

from apps.catalog.models import Category

from .tests import BaseAdminTest


class SensitiveThrottleTests(BaseAdminTest):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.login(self.superuser)

    def test_deletions_are_limited_per_minute(self):
        ids = [Category.objects.create(name=f"Cat {i}").pk for i in range(12)]
        codes = [self.client.delete(reverse("backoffice:category-detail", args=[pk])).status_code for pk in ids]
        self.assertTrue(all(c in (200, 204) for c in codes[:10]), codes)
        self.assertEqual(codes[10], 429)  # 11e suppression dans la minute : refusée

    def test_reading_is_not_limited_by_sensitive_rules(self):
        for _ in range(15):
            self.assertEqual(self.client.get(reverse("backoffice:categories")).status_code, 200)
