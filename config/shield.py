"""Bouclier anti-scan de l'API.

Les robots qui « scannent » un serveur cherchent toujours les mêmes adresses : /.env, /.git,
/wp-admin, /phpmyadmin, fichiers .php, sauvegardes .sql… MelDrama n'en a aucune.

- Ces adresses reçoivent une réponse 404 vide, sans rien révéler (ni version, ni technologie).
- Chaque essai compte comme une « faute » pour l'adresse IP ; au-delà de SHIELD_MAX_STRIKES fautes en
  SHIELD_WINDOW_SECONDS, l'IP est bloquée SHIELD_BAN_SECONDS sur toute l'API (403 vide).
- Les connexions réellement locales (Nginx, serveur Nuxt) ne sont jamais bloquées, pour ne pas couper
  tout le monde si l'IP réelle n'est pas transmise (vérifier NUM_PROXIES derrière Nginx). Une adresse
  privée simplement annoncée dans un en-tête ne protège pas (sinon un attaquant se déclarerait « 127.0.0.1 »).

Injections (SQL, scripts, Log4Shell…) dans l'adresse ou les paramètres : refusées (400 vide) et comptées
comme des fautes. C'est une barrière de plus : toutes les requêtes en base passent déjà par l'ORM de
Django, qui sépare toujours les données de la requête SQL (aucune requête SQL écrite à la main).

Le compteur vit dans le cache Django : avec plusieurs processus Gunicorn, un cache partagé
(Redis ou base de données) rend le blocage commun à tous.
"""

import hashlib
import ipaddress
import logging
import re
from urllib.parse import unquote_plus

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


# Signatures d'attaques dans l'adresse ou les paramètres (jamais dans le corps : un mot de passe peut tout contenir).
INJECTION_PATTERNS = re.compile(
    r"""(
        \bunion\b[\s\S]{0,40}\bselect\b
      | \bselect\b[\s\S]{0,80}\b(information_schema|pg_catalog|pg_user|sqlite_master|mysql\.user)\b
      | \b(pg_sleep|sleep|benchmark)\s*\(\s*\d | \bwaitfor\s+delay\b
      | ['"`]\s*(or|and)\s+['"`]?\w+['"`]?\s*(=|like)\s*['"`]?\w+
      | ;\s*(drop|delete|insert|update|alter|truncate|create|exec)\s
      | \bxp_cmdshell\b | \bload_file\s*\( | \binto\s+(out|dump)file\b
      | <\s*script | javascript\s*: | \bon(error|load)\s*=
      | \$\{\s*jndi\s*: | \x00
    )""",
    re.IGNORECASE | re.VERBOSE,
)


def is_injection(request) -> bool:
    raw = f"{request.path}?{request.META.get('QUERY_STRING', '')}"
    try:
        decoded = unquote_plus(unquote_plus(raw))
    except Exception:
        return True
    return bool(INJECTION_PATTERNS.search(decoded))


def _strike(ip: str):
    strikes_key = _key("strikes", ip)
    cache.add(strikes_key, 0, timeout=settings.SHIELD_WINDOW_SECONDS)
    try:
        strikes = cache.incr(strikes_key)
    except ValueError:
        strikes = 1
        cache.set(strikes_key, 1, timeout=settings.SHIELD_WINDOW_SECONDS)
    if strikes >= settings.SHIELD_MAX_STRIKES:
        cache.set(_key("ban", ip), 1, timeout=settings.SHIELD_BAN_SECONDS)
        logger.warning("Bouclier : IP %s bloquée après %s essais suspects", ip, strikes)


def _ip(request) -> tuple[str, bool]:
    """(IP du client, lue dans un en-tête ?). X-Forwarded-For n'est lu que derrière un proxy déclaré."""
    proxies = settings.REST_FRAMEWORK.get("NUM_PROXIES")
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if proxies and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-min(proxies, len(parts))], True
    return request.META.get("REMOTE_ADDR", "") or "", False


def _protected(ip: str, from_header: bool = False) -> bool:
    """Connexion réellement locale (Nginx, serveur Nuxt, réseau interne) : jamais bloquée.

    Une adresse locale ou privée ANNONCÉE dans un en-tête (X-Forwarded-For) n'est pas protégée : un
    attaquant qui se déclare « 127.0.0.1 » pour ne jamais être banni est traité comme n'importe qui."""
    if from_header:
        return False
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
        ip, from_header = _ip(request)
        protected = _protected(ip, from_header)
        if not protected and cache.get(_key("ban", ip)):
            return empty(403)

        if is_scan(request.path):
            if not protected:
                _strike(ip)
            return empty(404)

        if is_injection(request):
            logger.warning("Bouclier : tentative d'injection refusée depuis %s sur %s", ip, request.path[:120])
            if not protected:
                _strike(ip)
            return empty(400)

        response = self.get_response(request)
        # Ne rien révéler de la technologie du serveur.
        for header in ("Server", "X-Powered-By"):
            if header in response:
                del response[header]
        return response
