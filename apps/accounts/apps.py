from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.accounts"
    label = "accounts"
    verbose_name = "Comptes"

    def ready(self):
        from . import backends  # noqa: F401  (signal : échecs de connexion)
