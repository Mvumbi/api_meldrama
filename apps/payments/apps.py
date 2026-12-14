from django.apps import AppConfig


class PaymentsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.payments"
    label = "payments"
    verbose_name = "Paiements"

    def ready(self):
        from django.core.cache import cache
        from django.db.models.signals import post_delete, post_save

        from .models import Country, Operator

        def clear_countries_cache(**kwargs):
            cache.delete("payments:countries:v1")

        for model in (Country, Operator):
            post_save.connect(clear_countries_cache, sender=model, dispatch_uid=f"countries-cache-save-{model.__name__}")
            post_delete.connect(clear_countries_cache, sender=model, dispatch_uid=f"countries-cache-del-{model.__name__}")
