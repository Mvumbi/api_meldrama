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
if DEBUG or CORS_ALLOWED_ORIGINS:
    # Local (Flutter Web, Nuxt) + origines de production listées. Jamais « * ».
    MIDDLEWARE.insert(1, "config.dev_cors.DevLocalCorsMiddleware")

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
        # Vues d'épisodes : envoi limité par IP (anti-gonflage)
        "episode_view": env("RATE_EPISODE_VIEW", default="120/hour"),
        # Paiements : limites anti-abus (par compte et par adresse IP)
        "payment_burst": env("RATE_PAYMENT_BURST", default="5/min"),
        "payment_hourly": env("RATE_PAYMENT_HOURLY", default="20/hour"),
        "payment_ip": env("RATE_PAYMENT_IP", default="30/hour"),
        "payment_status": env("RATE_PAYMENT_STATUS", default="40/min"),
        "payment_countries": env("RATE_PAYMENT_COUNTRIES", default="30/min"),
        "payment_webhook": env("RATE_PAYMENT_WEBHOOK", default="120/min"),
        # Tableau de bord d'administration (par membre de l'équipe) et mesure d'audience (par IP)
        "admin": env("RATE_ADMIN", default="600/min"),
        "analytics_visit": env("RATE_ANALYTICS_VISIT", default="300/hour"),
        # Notifications Bunny Stream (encodage des vidéos)
        "bunny_webhook": env("RATE_BUNNY_WEBHOOK", default="300/min"),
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
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="MelDrama <no-reply@meldrama.com>")

# ---------------------------------------------------------------- MelDrama
PASSWORD_RESET_CODE_TTL_MINUTES = env.int("PASSWORD_RESET_CODE_TTL_MINUTES", default=15)
PASSWORD_RESET_MAX_ATTEMPTS = env.int("PASSWORD_RESET_MAX_ATTEMPTS", default=5)
# Blocage du compte après trop d'échecs de connexion
LOGIN_MAX_FAILURES = env.int("LOGIN_MAX_FAILURES", default=5)
LOGIN_LOCK_MINUTES = env.int("LOGIN_LOCK_MINUTES", default=15)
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
BUNNY_PLAY_TTL = env.int("BUNNY_PLAY_TTL", default=4 * 3600)
# Taille maximale d'une vidéo envoyée depuis le tableau de bord (octets)
BUNNY_MAX_UPLOAD_BYTES = env.int("BUNNY_MAX_UPLOAD_BYTES", default=4 * 1024 ** 3)

# ---------------------------------------------------------------- Vues des épisodes
# Une vue compte après VIEW_MIN_SECONDS de visionnage (ou la moitié d'un épisode très court),
# une seule fois par personne et par épisode sur VIEW_DEDUP_HOURS. Robots exclus.
VIEW_MIN_SECONDS = env.int("VIEW_MIN_SECONDS", default=10)
VIEW_DEDUP_HOURS = env.int("VIEW_DEDUP_HOURS", default=24)
VIEW_TOKEN_MAX_AGE = env.int("VIEW_TOKEN_MAX_AGE", default=6 * 3600)

# ---------------------------------------------------------------- Paiement GeniusPay
GENIUSPAY_BASE_URL = env("GENIUSPAY_BASE_URL", default="https://geniuspay.ci/api/v1/merchant")
GENIUSPAY_API_KEY = env("GENIUSPAY_API_KEY", default="")
GENIUSPAY_API_SECRET = env("GENIUSPAY_API_SECRET", default="")
GENIUSPAY_WEBHOOK_SECRET = env("GENIUSPAY_WEBHOOK_SECRET", default="")
# Devise : les prix sont en dollars, le débit toujours en XOF (= XAF), calculé avec le taux du
# tableau de bord (apps/subscriptions/pricing.py). Ce réglage n'est plus utilisé, gardé pour compatibilité.
GENIUSPAY_CURRENCY = env("GENIUSPAY_CURRENCY", default="XOF")
GENIUSPAY_TIMEOUT = env.int("GENIUSPAY_TIMEOUT", default=20)
GENIUSPAY_WEBHOOK_TOLERANCE = env.int("GENIUSPAY_WEBHOOK_TOLERANCE", default=300)  # secondes
# Carte bancaire : payment_method envoyé ("card"). Passerelle imposée : vide par défaut,
# GeniusPay refuse "stripe" dans le champ gateway et choisit lui-même la passerelle carte active.
GENIUSPAY_CARD_GATEWAY = env("GENIUSPAY_CARD_GATEWAY", default="")
GENIUSPAY_CARD_PAYMENT_METHOD = env("GENIUSPAY_CARD_PAYMENT_METHOD", default="card")
# True : le client est toujours envoyé sur la page de paiement sécurisée GeniusPay (checkout_url).
# False : mode direct (passerelle imposée, demande envoyée directement à l'opérateur).
GENIUSPAY_HOSTED_CHECKOUT = env.bool("GENIUSPAY_HOSTED_CHECKOUT", default=True)
# Le lien de paiement GeniusPay expire après 24 h.
PAYMENT_PENDING_MINUTES = env.int("PAYMENT_PENDING_MINUTES", default=1440)
PAYMENT_MAX_OPEN_PER_USER = env.int("PAYMENT_MAX_OPEN_PER_USER", default=3)
PAYMENT_MAX_PER_DAY = env.int("PAYMENT_MAX_PER_DAY", default=15)
PAYMENT_WEBHOOK_MAX_BYTES = env.int("PAYMENT_WEBHOOK_MAX_BYTES", default=65536)
PAYMENT_ASYNC_PROCESSING = env.bool("PAYMENT_ASYNC_PROCESSING", default=True)
PAYMENT_SUCCESS_URL = env("PAYMENT_SUCCESS_URL", default="")
PAYMENT_ERROR_URL = env("PAYMENT_ERROR_URL", default="")

# ---------------------------------------------------------------- Production
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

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
