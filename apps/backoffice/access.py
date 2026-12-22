"""Contrôle d'accès du tableau de bord.

- Un super-utilisateur Django a toutes les permissions.
- Un membre de l'équipe actif a les permissions de son rôle.
- Tous les autres comptes n'ont aucun accès (réponse 403).

Le front-end n'est jamais la source de vérité : chaque vue vérifie la permission ici.
"""

from rest_framework.permissions import BasePermission
from rest_framework.throttling import UserRateThrottle

from .models import AdminActionLog, StaffMember
from .permissions_catalog import ALL_CODES


def staff_member(user):
    if not user or not user.is_authenticated:
        return None
    try:
        member = user.staff_profile
    except StaffMember.DoesNotExist:
        return None
    return member if member.is_active else None


def user_permissions(user) -> frozenset:
    if not user or not user.is_authenticated or not user.is_active:
        return frozenset()
    if user.is_superuser:
        return ALL_CODES
    member = staff_member(user)
    if not member:
        return frozenset()
    return member.role.permission_set


def has_dashboard_access(user) -> bool:
    return bool(user_permissions(user))


class AdminThrottle(UserRateThrottle):
    scope = "admin"


def is_sensitive(request, view) -> bool:
    """Action sensible : toute suppression, plus les méthodes listées dans `sensitive_methods` de la vue
    (tarifs, équipe, rôles, comptes, abonnements offerts, moyens de paiement…)."""
    method = request.method.upper()
    return method == "DELETE" or method in getattr(view, "sensitive_methods", ())


class AdminSensitiveThrottle(UserRateThrottle):
    """Actions sensibles : limite horaire par membre de l'équipe (un compte volé ne peut pas tout casser d'un coup)."""

    scope = "admin_sensitive"

    def allow_request(self, request, view):
        if not is_sensitive(request, view):
            return True
        return super().allow_request(request, view)


class AdminSensitiveBurstThrottle(AdminSensitiveThrottle):
    """Actions sensibles : pas plus de quelques-unes par minute (anti-clics répétés et scripts)."""

    scope = "admin_sensitive_burst"


class HasAdminPermission(BasePermission):
    """Vérifie `required_permission` (ou un dictionnaire par méthode HTTP) sur la vue."""

    message = "Vous n'avez pas l'autorisation d'accéder à cette partie du tableau de bord."

    def has_permission(self, request, view):
        perms = user_permissions(request.user)
        if not perms:
            return False
        required = getattr(view, "required_permission", None)
        if isinstance(required, dict):
            method = "GET" if request.method == "HEAD" else request.method
            required = required.get(method, required.get("*"))
            if required is None:
                # Méthode absente du dictionnaire : refusée par défaut (jamais ouverte par oubli).
                return request.method == "OPTIONS"
        if required is None:
            return True
        if isinstance(required, (list, tuple, set)):
            return all(code in perms for code in required)
        return required in perms


def client_ip(request):
    ip = request.META.get("REMOTE_ADDR", "")
    return ip or None


def log_action(request, action, target=None, details=None, target_type="", target_repr=""):
    """Enregistre une action sensible dans le journal (qui, quoi, sur quoi, quand, depuis où)."""
    if target is not None:
        target_type = target_type or target._meta.model_name
        target_repr = target_repr or str(target)
    AdminActionLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action,
        target_type=target_type[:40],
        target_id=str(getattr(target, "pk", "") or "")[:64],
        target_repr=str(target_repr)[:200],
        details=details or {},
        ip_address=client_ip(request),
    )
