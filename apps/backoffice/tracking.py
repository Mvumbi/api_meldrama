"""Mesure d'audience : visiteurs uniques, pays, villes, appareils.

Respect de la vie privée :
- aucune adresse IP n'est enregistrée, seulement une empreinte irréversible (HMAC) du visiteur ;
- les robots (moteurs de recherche, aperçus de liens, navigateurs automatisés…) sont ignorés ;
- une seule ligne par visiteur, par jour et par plateforme (le nombre de pages vues est cumulé).

Origine géographique, par ordre de priorité :
1. le site web (meldrama.com) transmet le pays et la ville fournis par Vercel, avec le secret
   partagé du proxy (en-têtes refusés sans ce secret, voir config/web_proxy.py) ;
2. Cloudflare (`CF-IPCountry`) si GEO_TRUST_CLOUDFLARE=True ;
3. une base GeoLite2 locale si GEOIP_PATH est renseigné et le paquet `geoip2` installé ;
4. sinon : « inconnu ».
"""

import hashlib
import hmac
import re
from urllib.parse import urlparse

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.catalog.views_counter import is_bot

from .models import Visit

PATH_RE = re.compile(r"^/[\w\-./%]{0,199}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")


# ---------------------------------------------------------------- Appareil
def parse_user_agent(ua: str) -> dict:
    """Analyse simple et sans dépendance du user-agent : type d'appareil, système, navigateur."""
    ua = (ua or "").replace("MelDramaWeb/1.0", "").strip()
    low = ua.lower()

    if "ipad" in low or ("android" in low and "mobile" not in low) or "tablet" in low:
        device = "tablet"
    elif any(k in low for k in ("iphone", "ipod", "android", "mobile", "windows phone")):
        device = "mobile"
    elif any(k in low for k in ("windows", "macintosh", "mac os x", "x11", "linux", "cros")):
        device = "desktop"
    else:
        device = "other"

    if "windows phone" in low:
        os_name = "Windows Phone"
    elif "android" in low:
        os_name = "Android"
    elif any(k in low for k in ("iphone", "ipad", "ipod")):
        os_name = "iOS"
    elif "cros" in low:
        os_name = "ChromeOS"
    elif "mac os x" in low or "macintosh" in low:
        os_name = "macOS"
    elif "windows" in low:
        os_name = "Windows"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = ""

    if "edg/" in low or "edga/" in low or "edgios/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "samsungbrowser" in low:
        browser = "Samsung Internet"
    elif "ucbrowser" in low:
        browser = "UC Browser"
    elif "firefox/" in low or "fxios/" in low:
        browser = "Firefox"
    elif "chrome/" in low or "crios/" in low:
        browser = "Chrome"
    elif "safari/" in low:
        browser = "Safari"
    elif "dart/" in low:
        browser = "Application"
    else:
        browser = ""
    return {"device_type": device, "os": os_name, "browser": browser}


# ---------------------------------------------------------------- Géographie
_geoip_reader = None
_geoip_loaded = False


def _geoip():
    global _geoip_reader, _geoip_loaded
    if _geoip_loaded:
        return _geoip_reader
    _geoip_loaded = True
    path = getattr(settings, "GEOIP_PATH", "")
    if not path:
        return None
    try:
        import geoip2.database  # type: ignore

        _geoip_reader = geoip2.database.Reader(path)
    except Exception:  # base absente ou paquet non installé : on continue sans
        _geoip_reader = None
    return _geoip_reader


def resolve_geo(request) -> dict:
    geo = getattr(request, "web_geo", None)
    if geo and geo.get("country_code"):
        return geo
    if getattr(settings, "GEO_TRUST_CLOUDFLARE", False):
        cc = request.headers.get("CF-IPCountry", "").upper()
        if COUNTRY_RE.match(cc) and cc not in ("XX", "T1"):
            return {"country_code": cc, "region": "", "city": ""}
    reader = _geoip()
    ip = request.META.get("REMOTE_ADDR", "")
    if reader and ip:
        try:
            r = reader.city(ip)
            return {
                "country_code": (r.country.iso_code or "")[:2],
                "region": (r.subdivisions.most_specific.name or "")[:100],
                "city": (r.city.name or "")[:100],
            }
        except Exception:
            pass
    return {"country_code": "", "region": "", "city": ""}


# ---------------------------------------------------------------- Visiteur
def visitor_key(request, client_id: str) -> str:
    """Empreinte irréversible du visiteur : identifiant aléatoire du navigateur/de l'app, sinon IP + appareil."""
    if client_id:
        raw = f"id:{client_id}"
    else:
        raw = f"anon:{request.META.get('REMOTE_ADDR', '')}:{request.headers.get('User-Agent', '')[:200]}"
    return hmac.new(settings.SECRET_KEY.encode(), raw.encode(), hashlib.sha256).hexdigest()


def referrer_domain(value: str) -> str:
    if not value:
        return ""
    try:
        host = (urlparse(value).hostname or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    site_hosts = {h.lower().lstrip(".") for h in getattr(settings, "ALLOWED_HOSTS", [])}
    if host in site_hosts or host.endswith("meldrama.com") or host in ("localhost", "127.0.0.1"):
        return ""
    return host[:120]


def record_visit(request, data: dict) -> bool:
    """Enregistre (ou complète) la visite du jour. Retourne False pour un robot ou une requête invalide."""
    if is_bot(request):
        return False
    platform = data.get("platform") if data.get("platform") in (Visit.PLATFORM_WEB, Visit.PLATFORM_APP) else "web"
    client_id = str(data.get("visitor_id") or "")[:64]
    if client_id and not re.fullmatch(r"[A-Za-z0-9\-_]{8,64}", client_id):
        client_id = ""
    path = str(data.get("path") or "")[:200]
    if path and not PATH_RE.match(path):
        path = ""

    info = parse_user_agent(request.headers.get("User-Agent", ""))
    if platform == Visit.PLATFORM_APP:
        # L'application précise son système (le user-agent de Dart ne le dit pas).
        os_hint = str(data.get("os") or "")
        if os_hint in ("Android", "iOS"):
            info["os"] = os_hint
            info["browser"] = "Application"
        device_hint = str(data.get("device_type") or "")
        if device_hint in ("mobile", "tablet"):
            info["device_type"] = device_hint
        elif info["device_type"] == "other":
            info["device_type"] = "mobile"

    geo = resolve_geo(request)
    user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
    key = visitor_key(request, client_id)
    today = timezone.localdate()

    updated = Visit.objects.filter(visitor=key, day=today, platform=platform).update(
        pageviews=F("pageviews") + 1, last_seen=timezone.now(),
    )
    if updated:
        if user:
            Visit.objects.filter(visitor=key, day=today, platform=platform, user__isnull=True).update(user=user)
        return True
    try:
        with transaction.atomic():
            Visit.objects.create(
                visitor=key, day=today, platform=platform, user=user,
                country_code=geo.get("country_code", "")[:2],
                region=geo.get("region", "")[:100],
                city=geo.get("city", "")[:100],
                device_type=info["device_type"], os=info["os"], browser=info["browser"],
                referrer=referrer_domain(str(data.get("referrer") or "")),
                landing_path=path,
            )
    except IntegrityError:
        # Deux requêtes simultanées du même visiteur : la ligne existe déjà.
        Visit.objects.filter(visitor=key, day=today, platform=platform).update(pageviews=F("pageviews") + 1)
    return True
