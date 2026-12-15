"""Notifications du tableau de bord, calculées à partir des données existantes.

Rien n'est dupliqué en base : chaque membre ne voit que les événements que ses permissions
lui autorisent (paiements, inscriptions, vidéos), et seule la date de sa dernière lecture
est enregistrée (NotificationState).
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.catalog.models import Episode
from apps.payments.models import Transaction

from .models import NotificationState

WINDOW_DAYS = 14
LIMIT = 40
CURRENCY_LABELS = {"XAF": "FCFA", "XOF": "FCFA", "CDF": "FC"}


def money(amount, currency) -> str:
    if currency == "USD":  # carte : centimes de dollar
        try:
            return f"{int(amount) / 100:.2f}".replace(".", ",") + " $"
        except (TypeError, ValueError):
            return f"{amount} $"
    try:
        value = f"{int(amount):,}".replace(",", " ")
    except (TypeError, ValueError):
        value = str(amount)
    return f"{value} {CURRENCY_LABELS.get(currency, currency)}"


def _who(user) -> str:
    if not user:
        return "Client supprimé"
    return user.full_name or user.email


def build_feed(user, perms) -> list[dict]:
    since = timezone.now() - timedelta(days=WINDOW_DAYS)
    items = []

    if "transactions.view" in perms:
        completed = (Transaction.objects.select_related("user", "plan", "series")
                     .filter(status=Transaction.STATUS_COMPLETED, completed_at__gte=since)
                     .order_by("-completed_at")[:LIMIT])
        for t in completed:
            offer = t.series.title if t.series_id else (t.plan.name if t.plan_id else "Achat")
            items.append({
                "id": f"pay-{t.pk}", "type": "payment", "level": "success",
                "title": f"Paiement reçu · {money(t.amount, t.currency)}",
                "body": f"{_who(t.user)} — {offer}",
                "at": t.completed_at, "link": f"/admin/transactions?search={t.public_id}",
            })
        failed = (Transaction.objects.select_related("user")
                  .filter(status=Transaction.STATUS_FAILED, updated_at__gte=since)
                  .order_by("-updated_at")[:LIMIT])
        for t in failed:
            reason = (t.failure_reason or "").strip()
            items.append({
                "id": f"fail-{t.pk}", "type": "payment_failed", "level": "danger",
                "title": f"Paiement échoué · {money(t.amount, t.currency)}",
                "body": f"{_who(t.user)}" + (f" — {reason[:90]}" if reason else ""),
                "at": t.updated_at, "link": f"/admin/transactions?search={t.public_id}",
            })

    if "users.view" in perms:
        users = get_user_model().objects.filter(date_joined__gte=since).order_by("-date_joined")[:LIMIT]
        for u in users:
            items.append({
                "id": f"user-{u.pk}", "type": "signup", "level": "info",
                "title": "Nouvel inscrit", "body": _who(u),
                "at": u.date_joined, "link": f"/admin/utilisateurs/{u.pk}",
            })

    if "series.view" in perms:
        episodes = (Episode.objects.select_related("series")
                    .filter(video_updated_at__gte=since, status__in=[Episode.STATUS_READY, Episode.STATUS_ERROR])
                    .order_by("-video_updated_at")[:LIMIT])
        for e in episodes:
            ok = e.status == Episode.STATUS_READY
            items.append({
                "id": f"ep-{e.pk}-{e.status}", "type": "video_ready" if ok else "video_error",
                "level": "success" if ok else "danger",
                "title": "Vidéo prête" if ok else "Échec de l'encodage vidéo",
                "body": f"{e.series.title} — épisode {e.number}",
                "at": e.video_updated_at, "link": f"/admin/series/{e.series_id}",
            })

    items.sort(key=lambda i: i["at"], reverse=True)
    return items[:LIMIT]


def payload(user, perms) -> dict:
    state = NotificationState.objects.filter(user=user).first()
    seen_at = state.seen_at if state else None
    items = build_feed(user, perms)
    for item in items:
        item["unread"] = seen_at is None or item["at"] > seen_at
        item["at"] = item["at"].isoformat()
    return {
        "unread": sum(1 for i in items if i["unread"]),
        "seen_at": seen_at.isoformat() if seen_at else None,
        "items": items,
    }


def mark_seen(user):
    NotificationState.objects.update_or_create(user=user, defaults={"seen_at": timezone.now()})
