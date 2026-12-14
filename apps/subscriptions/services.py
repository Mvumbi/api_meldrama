from datetime import timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone


def _is_authenticated(user):
    return bool(user and getattr(user, "is_authenticated", False))


def has_active_subscription(user):
    """True si une période d'abonnement couvre l'instant présent."""
    if not _is_authenticated(user):
        return False
    from .models import Subscription

    return Subscription.objects.filter(user=user).active().exists()


def current_end_at(user):
    """Date de fin de l'accès en cours, en tenant compte des périodes déjà achetées à l'avance."""
    if not _is_authenticated(user):
        return None
    from .models import Subscription

    now = timezone.now()
    return Subscription.objects.filter(user=user, end_at__gt=now).aggregate(m=Max("end_at"))["m"]


def subscription_status(user):
    """Résumé utilisé par l'app pour afficher ou masquer les cadenas."""
    if not _is_authenticated(user):
        return {"is_active": False, "plan": None, "end_at": None}
    from .models import Subscription

    current = Subscription.objects.filter(user=user).active().select_related("plan").first()
    if not current:
        return {"is_active": False, "plan": None, "end_at": None}
    return {"is_active": True, "plan": current.plan.code, "end_at": current_end_at(user)}


@transaction.atomic
def grant_subscription(user, plan, amount_paid=0, source="payment"):
    """Ajoute une période d'abonnement.

    Si l'utilisateur est abonné en ce moment, la nouvelle période commence à la fin
    de l'accès en cours (il ne perd aucun jour en renouvelant en avance).
    S'il n'a pas d'accès en cours (même avec une période qui commence plus tard),
    l'accès démarre immédiatement : un client qui paie est débloqué tout de suite.
    """
    from .models import Subscription

    now = timezone.now()
    active_now = Subscription.objects.filter(user=user).active(now).exists()
    start = max(now, current_end_at(user) or now) if active_now else now
    return Subscription.objects.create(
        user=user,
        plan=plan,
        start_at=start,
        end_at=start + timedelta(days=plan.duration_days),
        amount_paid=amount_paid,
        source=source,
    )
