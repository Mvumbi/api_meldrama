"""Protection de l'inscription contre les robots.

- Champ piège invisible (« website ») : un humain ne le voit pas, un robot le remplit.
- Adresses email jetables refusées (liste intégrée + BLOCKED_EMAIL_DOMAINS).
- Noms de spam refusés (liens, domaines, longues suites de chiffres) : les robots y glissent des publicités.
- Limite d'inscriptions par adresse IP : par heure (throttle « register ») et par jour (« register_day »).
- Confirmation obligatoire de l'adresse par un code à 6 chiffres (voir views.py) :
  sans confirmation, aucun jeton n'est délivré et le compte est supprimé après 48 h.
"""

import re

from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle

SPAM_NAME = re.compile(
    r"(https?|www\.|\.(com|net|org|ru|xyz|top|io|me|link|click|shop|site|online|info|biz)\b|t\.me|bit\.ly|\d{5,}|"
    r"(.)\3{5,}|casino|bitcoin|crypto|viagra|forex)",
    re.IGNORECASE,
)

HONEYPOT_FIELD = "website"

DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "guerrillamail.org", "sharklasers.com",
    "grr.la", "10minutemail.com", "10minutemail.net", "tempmail.com", "temp-mail.org", "temp-mail.io",
    "tempmailo.com", "tempr.email", "throwawaymail.com", "yopmail.com", "yopmail.fr", "yopmail.net",
    "getnada.com", "nada.email", "dispostable.com", "maildrop.cc", "mailnesia.com", "trashmail.com",
    "trashmail.de", "fakeinbox.com", "mintemail.com", "mohmal.com", "emailondeck.com", "spamgourmet.com",
    "mailcatch.com", "moakt.com", "tmail.ws", "tmpmail.org", "tmpmail.net", "burnermail.io",
    "33mail.com", "inboxkitten.com", "mail.tm", "mailsac.com", "spam4.me", "discard.email",
    "emailfake.com", "fakemail.net", "luxusmail.org", "byom.de", "crazymailing.com", "dropmail.me",
    "minuteinbox.com", "tempinbox.com", "mytemp.email", "1secmail.com", "1secmail.org", "1secmail.net",
    "harakirimail.com", "mailpoof.com", "anonaddy.me", "cock.li", "trbvm.com", "vomoto.com",
}


def honeypot_filled(data) -> bool:
    value = data.get(HONEYPOT_FIELD) if hasattr(data, "get") else None
    return bool(str(value or "").strip())


def spam_name(name: str) -> bool:
    """Nom contenant un lien, un domaine, une longue suite de chiffres ou des mots de spam courants."""
    return bool(name) and (len(name) > 80 or bool(SPAM_NAME.search(name)))


def disposable_email(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].strip().lower()
    blocked = DISPOSABLE_DOMAINS | {d.strip().lower() for d in settings.BLOCKED_EMAIL_DOMAINS if d.strip()}
    parts = domain.split(".")
    # « x.mailinator.com » est aussi refusé.
    return any(".".join(parts[i:]) in blocked for i in range(len(parts) - 1))


class RegisterIPThrottle(SimpleRateThrottle):
    """Inscriptions par adresse IP (en plus de la limite générale « auth »)."""

    scope = "register"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class RegisterDailyIPThrottle(RegisterIPThrottle):
    """Inscriptions par adresse IP et par jour (un réseau de robots qui patiente entre deux rafales)."""

    scope = "register_day"


class ResendIPThrottle(RegisterIPThrottle):
    scope = "verify_resend"
