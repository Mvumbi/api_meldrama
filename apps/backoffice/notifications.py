"""Notifications du tableau de bord, calculées à partir des données existantes.

Rien n'est dupliqué en base : chaque membre ne voit que les événements que ses permissions
lui autorisent (paiements, inscriptions, comptes verrouillés, vidéos). Seuls sont enregistrés
la date de « tout marquer comme lu » et les notifications ouvertes une à une (NotificationState).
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
        User = get_user_model()
        # Inscriptions confirmées seulement : les robots qui ne confirment jamais ne font pas de bruit.
        users = User.objects.filter(email_verified_at__gte=since).order_by("-email_verified_at")[:LIMIT]
        for u in users:
            items.append({
                "id": f"user-{u.pk}", "type": "signup", "level": "info",
                "title": "Nouvel inscrit", "body": _who(u),
                "at": u.email_verified_at, "link": f"/admin/utilisateurs/{u.pk}",
            })
        for u in User.objects.filter(locked_at__gte=since).order_by("-locked_at")[:LIMIT]:
            items.append({
                "id": f"lock-{u.pk}-{int(u.locked_at.timestamp())}", "type": "account_locked", "level": "danger",
                "title": "Compte verrouillé (tentatives répétées)", "body": _who(u),
                "at": u.locked_at, "link": f"/admin/utilisateurs/{u.pk}",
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
    read_ids = set(state.read_ids if state else [])
    items = build_feed(user, perms)
    for item in items:
        item["unread"] = (seen_at is None or item["at"] > seen_at) and item["id"] not in read_ids
        item["at"] = item["at"].isoformat()
    return {
        "unread": sum(1 for i in items if i["unread"]),
        "seen_at": seen_at.isoformat() if seen_at else None,
        "items": items,
    }


def mark_seen(user):
    """Tout marquer comme lu."""
    NotificationState.objects.update_or_create(user=user, defaults={"seen_at": timezone.now(), "read_ids": []})


MAX_READ_IDS = 300


def mark_read(user, item_id):
    """Une seule notification lue (ouverte depuis la cloche)."""
    item_id = str(item_id or "")[:80]
    if not item_id:
        return
    state, _ = NotificationState.objects.get_or_create(user=user)
    ids = [i for i in (state.read_ids or []) if i != item_id] + [item_id]
    state.read_ids = ids[-MAX_READ_IDS:]
    state.save(update_fields=["read_ids"])
