from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path

from apps.catalog.webhooks import BunnyWebhookView
from config.media_serve import serve_media

admin.site.site_header = "MelDrama — Administration"
admin.site.site_title = "MelDrama"
admin.site.index_title = "Gestion de la plateforme"

urlpatterns = [
    # Admin Django : chemin secret en production (DJANGO_ADMIN_PATH).
    path(settings.DJANGO_ADMIN_PATH, admin.site.urls),
    path("api/auth/", include("apps.accounts.urls")),
    path("api/catalog/", include("apps.catalog.urls")),
    path("api/subscriptions/", include("apps.subscriptions.urls")),
    path("api/payments/", include("apps.payments.urls")),
    path("api/push/", include("apps.push.urls")),
    # Tableau de bord d'administration (site web /admin) et mesure d'audience
    path("api/admin/", include("apps.backoffice.urls")),
    path("api/analytics/", include("apps.backoffice.analytics_urls")),
    # Notifications de Bunny Stream (encodage des vidéos)
    path("api/bunny/webhook/", BunnyWebhookView.as_view(), name="bunny-webhook"),
]

if settings.SERVE_MEDIA:
    # Affiches, bannières et vidéos locales servies par Django (même avec DEBUG=False),
    # avec prise en charge de Range pour pouvoir avancer/reculer dans les vidéos.
    urlpatterns += [
        re_path(r"^media/(?P<path>.*)$", serve_media, {"document_root": settings.MEDIA_ROOT}),
    ]

# Erreurs hors API DRF (adresse inconnue, panne) : JSON court, jamais de page HTML de Django.
handler400 = "config.errors.bad_request"
handler403 = "config.errors.permission_denied"
handler404 = "config.errors.page_not_found"
handler500 = "config.errors.server_error"
