"""Bouclier anti-scan de l'API.

Les robots qui « scannent » un serveur cherchent toujours les mêmes adresses : /.env, /.git,
/wp-admin, /phpmyadmin, fichiers .php, sauvegardes .sql… MelDrama n'en a aucune.

- Ces adresses reçoivent une réponse 404 vide, sans rien révéler (ni version, ni technologie).
- Chaque essai compte comme une « faute » pour l'adresse IP ; au-delà de SHIELD_MAX_STRIKES fautes en
  SHIELD_WINDOW_SECONDS, l'IP est bloquée SHIELD_BAN_SECONDS sur toute l'API (403 vide).
- Les adresses locales ou privées (Nginx, serveur Nuxt) ne sont jamais bloquées, pour ne pas couper
  tout le monde si l'IP réelle n'est pas transmise (vérifier NUM_PROXIES derrière Nginx).

Le compteur vit dans le cache Django : avec plusieurs processus Gunicorn, un cache partagé
(Redis ou base de données) rend le blocage commun à tous.
"""

import hashlib
import ipaddress
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse

logger = logging.getLogger("apps.security")

# Adresses que seul un robot demande (MelDrama n'expose que /api/, /media/ et l'admin Django).
SCAN_PATTERNS = re.compile(
    r"""(
        /\.(env|git|svn|hg|aws|ssh|docker|vscode|idea|htaccess|htpasswd|ds_store|npmrc|bash_history)
      | \.(php\d?|phtml|asp|aspx|jsp|cgi|pl|sql|bak|old|swp|tar|tgz|gz|zip|rar|7z|ini|log|conf|yml|yaml|pem|key)$
      | /(wp-admin|wp-login|wp-content|wp-includes|wp-json|xmlrpc|wordpress)
      | /(phpmyadmin|pma|myadmin|adminer|mysql|sqlite|dbadmin|cpanel|webmail)
      | /(cgi-bin|vendor/phpunit|boaform|solr|actuator|jmx-console|manager/html|console|telescope|_ignition)
      | /(server-status|server-info|owa|autodiscover|remote/login|hnap1|setup\.cgi)
      | /(config\.json|credentials|secrets?|backup|dump|database|\.well-known/security\.txt\.bak)
      | \.\./ | %2e%2e | /etc/passwd | /proc/self
    )""",
    re.IGNORECASE | re.VERBOSE,
)


def _ip(request) -> str:
    proxies = settings.REST_FRAMEWORK.get("NUM_PROXIES")
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if proxies and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-min(proxies, len(parts))]
    return request.META.get("REMOTE_ADDR", "") or ""


def _protected(ip: str) -> bool:
    """IP locale ou privée : jamais bloquée (proxy, serveur Nuxt, réseau interne)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_unspecified


def _key(kind: str, ip: str) -> str:
    return f"shield:{kind}:{hashlib.sha256(ip.encode()).hexdigest()[:32]}"


def is_scan(path: str) -> bool:
    return bool(SCAN_PATTERNS.search(path or ""))


def empty(status):
    response = HttpResponse(b"", status=status, content_type="text/plain")
    response["Cache-Control"] = "no-store"
    return response


class ScannerShieldMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not settings.SHIELD_ENABLED:
            return self.get_response(request)
        ip = _ip(request)
        protected = _protected(ip)
        if not protected and cache.get(_key("ban", ip)):
            return empty(403)

        if is_scan(request.path):
            if not protected:
                strikes_key = _key("strikes", ip)
                cache.add(strikes_key, 0, timeout=settings.SHIELD_WINDOW_SECONDS)
                try:
                    strikes = cache.incr(strikes_key)
                except ValueError:
                    strikes = 1
                    cache.set(strikes_key, 1, timeout=settings.SHIELD_WINDOW_SECONDS)
                if strikes >= settings.SHIELD_MAX_STRIKES:
                    cache.set(_key("ban", ip), 1, timeout=settings.SHIELD_BAN_SECONDS)
                    logger.warning("Bouclier : IP %s bloquée après %s essais de scan", ip, strikes)
            return empty(404)

        response = self.get_response(request)
        # Ne rien révéler de la technologie du serveur.
        for header in ("Server", "X-Powered-By"):
            if header in response:
                del response[header]
        return response
