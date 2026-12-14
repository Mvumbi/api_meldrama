"""CORS limité à une liste d'origines connues.

- Développement (DEBUG=True) : origines locales (Flutter Web, Nuxt sur http://localhost:<port>).
- Production : uniquement les origines listées dans CORS_ALLOWED_ORIGINS (ex. https://meldrama.com).

Aucune origine « * », aucun cookie partagé (pas de Allow-Credentials) : l'API s'authentifie
par jeton, et le site web passe par son propre serveur Nuxt (même origine) pour les appels connectés.
L'application mobile n'a pas besoin de CORS.
"""

import re

from django.conf import settings
from django.http import HttpResponse

LOCAL_ORIGIN = re.compile(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")

ALLOWED_HEADERS = "Accept, Authorization, Content-Type"
ALLOWED_METHODS = "GET, POST, PATCH, PUT, DELETE, OPTIONS"


def origin_allowed(origin):
    if not origin:
        return False
    if origin in settings.CORS_ALLOWED_ORIGINS:
        return True
    return settings.DEBUG and bool(LOCAL_ORIGIN.match(origin))


class DevLocalCorsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        origin = request.headers.get("Origin", "")
        allowed = origin_allowed(origin)

        if allowed and request.method == "OPTIONS" and "Access-Control-Request-Method" in request.headers:
            response = HttpResponse(status=200)
        else:
            response = self.get_response(request)

        if allowed:
            response["Access-Control-Allow-Origin"] = origin
            response["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
            response["Access-Control-Allow-Methods"] = ALLOWED_METHODS
            response["Access-Control-Expose-Headers"] = "Retry-After"
            response["Access-Control-Max-Age"] = "600"
        response["Vary"] = "Origin" if "Vary" not in response else response["Vary"] + ", Origin"
        return response
