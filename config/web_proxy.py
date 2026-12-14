"""Adresse IP réelle des visiteurs du site web (meldrama.com).

Le site Nuxt appelle l'API depuis son serveur : sans ce mécanisme, tous les visiteurs du site
auraient l'IP du serveur Nuxt et partageraient les mêmes limites anti-abus.

Le serveur Nuxt envoie l'IP du visiteur dans X-MelDrama-Client-IP, accompagnée d'un secret
partagé (X-MelDrama-Proxy-Key = WEB_PROXY_SECRET). Sans le bon secret, l'en-tête est ignoré :
personne d'autre ne peut se faire passer pour un autre visiteur.

Avec le même secret, le serveur Nuxt transmet aussi l'origine géographique fournie par Vercel
(X-MelDrama-Country, X-MelDrama-Region, X-MelDrama-City, encodés en URL) pour la mesure d'audience.
Sans le bon secret, ces en-têtes sont également ignorés.
"""

import hmac
import ipaddress
import re
from urllib.parse import unquote

from django.conf import settings

CLIENT_IP_HEADER = "HTTP_X_MELDRAMA_CLIENT_IP"
PROXY_KEY_HEADER = "HTTP_X_MELDRAMA_PROXY_KEY"
GEO_HEADERS = {
    "country_code": "HTTP_X_MELDRAMA_COUNTRY",
    "region": "HTTP_X_MELDRAMA_REGION",
    "city": "HTTP_X_MELDRAMA_CITY",
}
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")


def _clean_text(value: str) -> str:
    text = unquote(value or "").strip()
    # Lettres, chiffres, espaces, tirets, apostrophes et points uniquement.
    text = re.sub(r"[^\w\s\-'.]", "", text)
    return text[:100]


class TrustedWebProxyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        meta = request.META
        claimed_ip = meta.pop(CLIENT_IP_HEADER, "")
        key = meta.pop(PROXY_KEY_HEADER, "")
        geo_raw = {name: meta.pop(header, "") for name, header in GEO_HEADERS.items()}
        secret = settings.WEB_PROXY_SECRET
        trusted = bool(secret and key and hmac.compare_digest(key.encode(), secret.encode()))
        if trusted:
            country = geo_raw["country_code"].strip().upper()
            if COUNTRY_RE.match(country):
                request.web_geo = {
                    "country_code": country,
                    "region": _clean_text(geo_raw["region"]),
                    "city": _clean_text(geo_raw["city"]),
                }
        if trusted and claimed_ip:
            try:
                ip = str(ipaddress.ip_address(claimed_ip.strip()))
            except ValueError:
                ip = ""
            if ip:
                meta["REMOTE_ADDR"] = ip
                # Les limites DRF lisent X-Forwarded-For quand NUM_PROXIES est défini.
                meta["HTTP_X_FORWARDED_FOR"] = ip
                request.via_web_proxy = True
        return self.get_response(request)
