"""Réponses d'erreur de l'API (hors vues DRF) : toujours du JSON court, sans page HTML ni détail technique."""

from django.http import JsonResponse

MESSAGES = {
    400: "Requête invalide.",
    403: "Accès refusé.",
    404: "Ressource introuvable.",
    500: "Erreur interne. Réessayez dans un instant.",
}


def _json(status):
    response = JsonResponse({"detail": MESSAGES[status], "status": status}, status=status)
    response["Cache-Control"] = "no-store"
    return response


def bad_request(request, exception=None):
    return _json(400)


def permission_denied(request, exception=None):
    return _json(403)


def page_not_found(request, exception=None):
    return _json(404)


def server_error(request):
    return _json(500)
