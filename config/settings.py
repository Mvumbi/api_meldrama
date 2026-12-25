from datetime import timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(DEBUG=(bool, False))
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("SECRET_KEY", default="dev-insecure-change-me-meldrama-0123456789abcdef")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])
if DEBUG:
    # En développement, l'app Flutter doit toujours pouvoir joindre le serveur local :
    # localhost (Chrome, Windows, adb reverse) et 10.0.2.2 (émulateur Android).
    for _host in ("localhost", "127.0.0.1", "[::1]", "10.0.2.2"):
        if _host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(_host)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Tiers
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    # MelDrama
    "apps.accounts",
    "apps.catalog",
    "apps.subscriptions",
    "apps.payments",
    "apps.backoffice",
    "apps.push",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Site web Nuxt (meldrama.com) : origines autorisées en CORS, séparées par des virgules.
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
# Origines de confiance pour les formulaires Django (admin derrière https).
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
# Secret partagé avec le serveur Nuxt pour transmettre l'IP réelle des visiteurs.
WEB_PROXY_SECRET = env("WEB_PROXY_SECRET", default="")

# IP réelle des visiteurs du site (avant toute lecture d'IP).
MIDDLEWARE.insert(0, "config.web_proxy.TrustedWebProxyMiddleware")
# Bouclier anti-scan, juste après la lecture de l'IP réelle.
MIDDLEWARE.insert(1, "config.shield.ScannerShieldMiddleware")
if DEBUG or CORS_ALLOWED_ORIGINS:
    # Local (Flutter Web, Nuxt) + origines de production listées. Jamais « * ».
    MIDDLEWARE.insert(2, "config.dev_cors.DevLocalCorsMiddleware")

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": env.db("DATABASE_URL", default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
}

AUTH_USER_MODEL = "accounts.User"
# Appareils connectés en même temps par compte (0 = illimité) : un abonnement ne se partage pas.
MAX_ACTIVE_SESSIONS = env.int("MAX_ACTIVE_SESSIONS", default=3)
# Refuse les comptes bloqués/verrouillés et compte les échecs de connexion (site, application, admin Django).
AUTHENTICATION_BACKENDS = ["apps.accounts.backends.LockoutModelBackend"]

# Cache partagé par tous les processus Gunicorn (limites anti-abus, blocages) : table en base par défaut.
# Une seule fois après déploiement : python manage.py createcachetable
CACHE_BACKEND = env("CACHE_BACKEND", default="db").strip().lower()
CACHES = {
    "default": (
        {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "meldrama_cache",
         "OPTIONS": {"MAX_ENTRIES": 50000, "CULL_FREQUENCY": 4}}
        if CACHE_BACKEND == "db"
        else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    )
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "fr"
TIME_ZONE = "Africa/Brazzaville"
USE_I18N = True
USE_TZ = True  # Les dates sont stockées en UTC

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------- API
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "auth": "10/min",
        "password_reset": "5/hour",
        # Inscriptions par adresse IP (anti-robots) et renvoi du code de confirmation
        "register": env("RATE_REGISTER", default="5/hour"),
        "register_day": env("RATE_REGISTER_DAY", default="12/day"),
        "verify_resend": env("RATE_VERIFY_RESEND", default="6/hour"),
        # Vues d'épisodes : envoi limité par IP (anti-gonflage)
        "episode_view": env("RATE_EPISODE_VIEW", default="120/hour"),
        # Liens de lecture : un spectateur normal en demande quelques dizaines par heure ;
        # au-delà, c'est un robot qui aspire le catalogue (par compte, ou par IP sans compte).
        "episode_play": env("RATE_EPISODE_PLAY", default="240/hour"),
        "episode_play_burst": env("RATE_EPISODE_PLAY_BURST", default="40/min"),
        # Paiements : limites anti-abus (par compte et par adresse IP)
        "payment_burst": env("RATE_PAYMENT_BURST", default="5/min"),
        "payment_hourly": env("RATE_PAYMENT_HOURLY", default="20/hour"),
        "payment_ip": env("RATE_PAYMENT_IP", default="30/hour"),
        "payment_status": env("RATE_PAYMENT_STATUS", default="40/min"),
        "payment_countries": env("RATE_PAYMENT_COUNTRIES", default="30/min"),
        "payment_webhook": env("RATE_PAYMENT_WEBHOOK", default="120/min"),
        # Tableau de bord d'administration (par membre de l'équipe) et mesure d'audience (par IP)
        "admin": env("RATE_ADMIN", default="600/min"),
        # Actions sensibles du tableau de bord (suppressions, tarifs, équipe, comptes, abonnements offerts…)
        "admin_sensitive": env("RATE_ADMIN_SENSITIVE", default="60/hour"),
        "admin_sensitive_burst": env("RATE_ADMIN_SENSITIVE_BURST", default="10/min"),
        "analytics_visit": env("RATE_ANALYTICS_VISIT", default="300/hour"),
        # Notifications Bunny Stream (encodage des vidéos)
        "bunny_webhook": env("RATE_BUNNY_WEBHOOK", default="300/min"),
        # Notifications push : abonnement / désabonnement depuis le site (par IP)
        "push": env("RATE_PUSH", default="30/hour"),
        # Modification du profil (nom, téléphone) : par compte
        "profile_update": env("RATE_PROFILE_UPDATE", default="20/hour"),
    },
    # Nombre de proxys de confiance devant Django (ex. 1 derrière Nginx) pour lire la vraie IP.
    "NUM_PROXIES": env.int("NUM_PROXIES", default=None),
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=30),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# ---------------------------------------------------------------- Email
EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", default="localhost")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_TIMEOUT = 15
# Envoi dans un fil séparé (réponse immédiate de l'API) quand un vrai serveur SMTP est configuré.
EMAIL_ASYNC = env.bool("EMAIL_ASYNC", default=True)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="MelDrama <no-reply@meldrama.com>")

# ---------------------------------------------------------------- Notifications push (Web Push)
# Clés créées par « manage.py generate_vapid_keys » (écrites directement dans le .env).
VAPID_PUBLIC_KEY = env("VAPID_PUBLIC_KEY", default="")
VAPID_PRIVATE_KEY = env("VAPID_PRIVATE_KEY", default="")
VAPID_SUBJECT = env("VAPID_SUBJECT", default="mailto:contact@meldrama.com")
PUSH_SITE_URL = env("PUSH_SITE_URL", default="https://meldrama.com")
# Adresse publique du site (liens dans les emails)
SITE_URL = env("SITE_URL", default="https://meldrama.com")
# Adresse publique de l'API (les affiches des séries y sont servies, sous /media/)
PUSH_MEDIA_BASE_URL = env("PUSH_MEDIA_BASE_URL", default="https://api.meldrama.com")
PUSH_ASYNC = env.bool("PUSH_ASYNC", default=True)

# ---------------------------------------------------------------- MelDrama
PASSWORD_RESET_CODE_TTL_MINUTES = env.int("PASSWORD_RESET_CODE_TTL_MINUTES", default=15)
PASSWORD_RESET_MAX_ATTEMPTS = env.int("PASSWORD_RESET_MAX_ATTEMPTS", default=5)

# Inscription : confirmation de l'adresse par un code à 6 chiffres envoyé par email (anti-robots).
# Activée d'office dès que l'envoi d'emails est configuré (EMAIL_BACKEND autre que « console »).
EMAIL_VERIFICATION_REQUIRED = env.bool("EMAIL_VERIFICATION_REQUIRED", default="console" not in EMAIL_BACKEND)
EMAIL_VERIFICATION_CODE_TTL_MINUTES = env.int("EMAIL_VERIFICATION_CODE_TTL_MINUTES", default=30)
# Comptes jamais confirmés supprimés après ce délai (commande purge_unverified_accounts, cron).
UNVERIFIED_ACCOUNT_TTL_HOURS = env.int("UNVERIFIED_ACCOUNT_TTL_HOURS", default=24)
# Domaines d'emails jetables refusés en plus de la liste intégrée (séparés par des virgules).
BLOCKED_EMAIL_DOMAINS = env.list("BLOCKED_EMAIL_DOMAINS", default=[])

# Bouclier anti-scan : adresses typiques des robots (/.env, /wp-admin, /.git…) → 404 ;
# une IP qui insiste est bloquée un moment sur toute l'API.
SHIELD_ENABLED = env.bool("SHIELD_ENABLED", default=True)
SHIELD_MAX_STRIKES = env.int("SHIELD_MAX_STRIKES", default=5)
SHIELD_WINDOW_SECONDS = env.int("SHIELD_WINDOW_SECONDS", default=600)
SHIELD_BAN_SECONDS = env.int("SHIELD_BAN_SECONDS", default=3600)
# Adresse de l'admin Django : à remplacer en production par un chemin secret (ex. « gestion-x7k2p/ »).
DJANGO_ADMIN_PATH = env("DJANGO_ADMIN_PATH", default="admin/").strip("/") + "/"
# Blocage du compte après trop d'échecs de connexion
LOGIN_MAX_FAILURES = env.int("LOGIN_MAX_FAILURES", default=5)
LOGIN_LOCK_MINUTES = env.int("LOGIN_LOCK_MINUTES", default=30)

# Connexion avec Google : identifiants client OAuth (publics) du site, d'Android et d'iOS,
# séparés par des virgules. Vide = bouton Google désactivé (l'API répond 503).
GOOGLE_CLIENT_IDS = env.list("GOOGLE_CLIENT_IDS", default=[])
VIDEO_CDN_BASE_URL = env("VIDEO_CDN_BASE_URL", default="").rstrip("/")
# Django sert lui-même les images envoyées (affiches, bannières) : en développement
# ou tant qu'aucun stockage S3/CDN n'est branché. Mettre SERVE_MEDIA=False en production avec S3.
SERVE_MEDIA = env.bool("SERVE_MEDIA", default=True)

# ---------------------------------------------------------------- Vidéos Bunny Stream
# Les clés restent ici (jamais envoyées au navigateur). Voir apps/catalog/bunny.py.
BUNNY_STREAM_LIBRARY_ID = env("BUNNY_STREAM_LIBRARY_ID", default="")
BUNNY_STREAM_API_KEY = env("BUNNY_STREAM_API_KEY", default="")
BUNNY_STREAM_READONLY_KEY = env("BUNNY_STREAM_READONLY_KEY", default="")
BUNNY_STREAM_CDN_HOSTNAME = env("BUNNY_STREAM_CDN_HOSTNAME", default="")
BUNNY_STREAM_TOKEN_KEY = env("BUNNY_STREAM_TOKEN_KEY", default="")
BUNNY_TIMEOUT = env.int("BUNNY_TIMEOUT", default=15)
# Durée d'une autorisation d'envoi (secondes) et d'un lien de lecture signé
BUNNY_UPLOAD_TTL = env.int("BUNNY_UPLOAD_TTL", default=6 * 3600)
BUNNY_PLAY_TTL = env.int("BUNNY_PLAY_TTL", default=2 * 3600)  # lien vidéo signé : 2 h, renouvelé par le lecteur
# Taille maximale d'une vidéo envoyée depuis le tableau de bord (octets)
BUNNY_MAX_UPLOAD_BYTES = env.int("BUNNY_MAX_UPLOAD_BYTES", default=4 * 1024 ** 3)

# ---------------------------------------------------------------- Vues des épisodes
# Une vue compte après VIEW_MIN_SECONDS de visionnage (ou la moitié d'un épisode très court),
# une seule fois par personne et par épisode sur VIEW_DEDUP_HOURS. Robots exclus.
VIEW_MIN_SECONDS = env.int("VIEW_MIN_SECONDS", default=10)
VIEW_DEDUP_HOURS = env.int("VIEW_DEDUP_HOURS", default=24)
VIEW_TOKEN_MAX_AGE = env.int("VIEW_TOKEN_MAX_AGE", default=6 * 3600)

# ---------------------------------------------------------------- Paiement Monerails
# Encaissement Mobile Money par page de paiement hébergée (https://docs.monerails.com/).
# La clé secrète (mr_test_… ou mr_live_…) ne quitte jamais le serveur ; le mode vient de la clé.
MONERAILS_BASE_URL = env("MONERAILS_BASE_URL", default="https://api.monerails.com/v1")
MONERAILS_API_KEY = env("MONERAILS_API_KEY", default="")
# Secret du point de réception des notifications (commence par whsec_), utilisé tel quel.
MONERAILS_WEBHOOK_SECRET = env("MONERAILS_WEBHOOK_SECRET", default="")
MONERAILS_TIMEOUT = env.int("MONERAILS_TIMEOUT", default=20)

# Prestataire du Mobile Money : "reeserva" (par défaut) ou "monerails"
MOBILE_MONEY_PROVIDER = env("MOBILE_MONEY_PROVIDER", default="reeserva").strip().lower()

# Reeserva — Mobile Money par push USSD (https://reeserva.com/en/docs). Clé rsk_live_… ou rsk_test_….
REESERVA_BASE_URL = env("REESERVA_BASE_URL", default="https://reeserva.com/api/v1")
REESERVA_API_KEY = env("REESERVA_API_KEY", default="")
# Secret de signature des webhooks (tableau de bord Reeserva › Webhooks), jamais affiché ailleurs.
REESERVA_WEBHOOK_SECRET = env("REESERVA_WEBHOOK_SECRET", default="")
REESERVA_TIMEOUT = env.int("REESERVA_TIMEOUT", default=25)
REESERVA_WEBHOOK_TOLERANCE = env.int("REESERVA_WEBHOOK_TOLERANCE", default=300)  # secondes
# Champ(s) téléphone envoyé(s) à /payments/collect. Le schéma officiel (CollectDto, openapi.json) n'accepte que
# « phone_number » : un champ inconnu fait refuser la demande (HTTP 400 VALIDATION_ERROR).
REESERVA_PHONE_FIELDS = [f.strip() for f in env("REESERVA_PHONE_FIELDS", default="phone_number").split(",") if f.strip()]
# « description » ne fait pas partie du schéma officiel : envoyée seulement si on l'active explicitement.
REESERVA_SEND_DESCRIPTION = env.bool("REESERVA_SEND_DESCRIPTION", default=False)
# Facultatif : adresse de notification par paiement (en plus du webhook global du compte).
REESERVA_NOTIFY_URL = env("REESERVA_NOTIFY_URL", default="")

# MaishaPay — paiement par carte bancaire (page hébergée CyberSource, montant en dollars)
MAISHAPAY_BASE_URL = env("MAISHAPAY_BASE_URL", default="https://marchand.maishapay.online/api")
MAISHAPAY_PUBLIC_KEY = env("MAISHAPAY_PUBLIC_KEY", default="")
MAISHAPAY_SECRET_KEY = env("MAISHAPAY_SECRET_KEY", default="")
MAISHAPAY_GATEWAY_MODE = env("MAISHAPAY_GATEWAY_MODE", default="0")  # 0 = bac à sable, 1 = production
MAISHAPAY_TIMEOUT = env.int("MAISHAPAY_TIMEOUT", default=25)
# Adresse publique de l'API où MaishaPay renvoie le client après la carte (la référence y est ajoutée).
MAISHAPAY_CALLBACK_URL = env("MAISHAPAY_CALLBACK_URL", default="")
# Chariow — page de paiement sécurisée du partenaire (Mobile Money ET carte, choisis sur la page Chariow).
# Dès que la clé, le secret de la Pulse et les produits sont renseignés, le site et l'app utilisent ce
# parcours : clic sur l'offre → redirection vers Chariow → retour sur MelDrama → accès vérifié côté serveur.
CHARIOW_ENABLED = env.bool("CHARIOW_ENABLED", default=True)
# Ancien Mobile Money direct (Reeserva / Monerails : opérateur et numéro saisis dans MelDrama). Désactivé :
# le Mobile Money passe uniquement par la page Chariow, la carte par MaishaPay. L'historique reste consultable.
DIRECT_MOBILE_MONEY_ENABLED = env.bool("DIRECT_MOBILE_MONEY_ENABLED", default=False)
CHARIOW_BASE_URL = env("CHARIOW_BASE_URL", default="https://api.chariow.com/v1")
CHARIOW_API_KEY = env("CHARIOW_API_KEY", default="")  # sk_live_… (droits checkout.write et sales.read)
CHARIOW_PULSE_SECRET = env("CHARIOW_PULSE_SECRET", default="")  # whsec_… (Automation → Pulses → Signing secret)
# Offre MelDrama → produit Chariow (de type « Licence », pour pouvoir racheter) : weekly=prd_…,monthly=prd_…,yearly=prd_…
CHARIOW_PRODUCTS = env("CHARIOW_PRODUCTS", default="")
# Devise des produits dans la boutique Chariow (montant contrôlé à la confirmation) ; vide = pas de conversion demandée.
CHARIOW_CURRENCY = env("CHARIOW_CURRENCY", default="USD").strip().upper()
CHARIOW_PAYMENT_CURRENCY = env("CHARIOW_PAYMENT_CURRENCY", default="").strip().upper()
CHARIOW_TIMEOUT = env.int("CHARIOW_TIMEOUT", default=25)
# Écart toléré entre le prix MelDrama et le montant de la vente Chariow (taux de change, arrondis), en %.
CHARIOW_AMOUNT_TOLERANCE_PERCENT = min(20, max(0, env.int("CHARIOW_AMOUNT_TOLERANCE_PERCENT", default=5)))
# Délai maximal d'un paiement en attente (minutes, 5 au minimum).
PAYMENT_PENDING_MINUTES = max(5, env.int("PAYMENT_PENDING_MINUTES", default=60))
PAYMENT_MAX_OPEN_PER_USER = env.int("PAYMENT_MAX_OPEN_PER_USER", default=3)
PAYMENT_MAX_PER_DAY = env.int("PAYMENT_MAX_PER_DAY", default=15)
# Mobile Money : délai accordé pour valider la demande sur le téléphone (compte à rebours). Passé ce délai,
# la demande est marquée échouée (une validation tardive reste prise en compte) et une nouvelle peut être envoyée.
PAYMENT_PUSH_WAIT_SECONDS = min(600, max(30, env.int("PAYMENT_PUSH_WAIT_SECONDS", default=60)))
PAYMENT_WEBHOOK_MAX_BYTES = env.int("PAYMENT_WEBHOOK_MAX_BYTES", default=65536)
PAYMENT_ASYNC_PROCESSING = env.bool("PAYMENT_ASYNC_PROCESSING", default=True)
PAYMENT_SUCCESS_URL = env("PAYMENT_SUCCESS_URL", default="")
PAYMENT_ERROR_URL = env("PAYMENT_ERROR_URL", default="")

# ---------------------------------------------------------------- Production
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # En-têtes de sécurité : HTTPS imposé au navigateur, pas d'intégration dans une autre page.
    SECURE_HSTS_SECONDS = env.int("SECURE_HSTS_SECONDS", default=31536000)
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"
    # Pas d'interface « navigable » de DRF en production : uniquement du JSON (rien à explorer).
    REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"] = ["rest_framework.renderers.JSONRenderer"]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {"apps": {"handlers": ["console"], "level": "INFO"}},
}

# ---------------------------------------------------------------- Mesure d'audience
# Base GeoLite2-City (fichier .mmdb, MaxMind) pour trouver le pays et la ville des visiteurs de
# l'application mobile. Facultatif : le site web reçoit déjà ces informations de Vercel.
GEOIP_PATH = env("GEOIP_PATH", default="")
# Lire le pays dans l'en-tête CF-IPCountry (uniquement si l'API est derrière Cloudflare).
GEO_TRUST_CLOUDFLARE = env.bool("GEO_TRUST_CLOUDFLARE", default=False)
