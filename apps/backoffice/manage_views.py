"""Sections du tableau de bord qui reprennent l'admin Django : catégories, bannières, réglages,
pays et opérateurs Mobile Money, abonnements (Premium offert ou retiré), journaux des prestataires.

Chaque modification est tracée dans le journal (AdminActionLog) et protégée par une permission.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response

from apps.catalog.models import Banner, Category, PlatformSettings, Series
from apps.payments import reeserva
from apps.payments.models import Country, Operator, ProviderCall, WebhookEvent
from apps.payments.services import mobile_money_provider_name
from apps.payments.views import COUNTRIES_CACHE_KEY
from apps.subscriptions.models import Plan, Subscription

from .access import log_action
from .content_views import _bool, _check_image, _image_url
from .views import AdminAPIView, _iso

User = get_user_model()
PHONE_KEYS = {"payerphone", "phone", "phone_number", "recipientphone", "msisdn"}


def _mask_phones(value):
    """Numéros masqués dans les contenus affichés (notifications des prestataires)."""
    if isinstance(value, dict):
        return {k: (f"{str(v)[:5]}•••{str(v)[-2:]}" if k.lower() in PHONE_KEYS and v else _mask_phones(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_phones(v) for v in value]
    return value


def _int(value, default=None, low=0, high=10_000):
    try:
        return min(max(int(value), low), high)
    except (TypeError, ValueError):
        return default


def _text(data, key, limit):
    return " ".join(str(data.get(key) or "").split())[:limit]


# ======================================================================== Réglages
class PlatformSettingsView(AdminAPIView):
    required_permission = {"GET": "series.view", "PATCH": "series.manage"}
    sensitive_methods = ("PATCH",)

    def get(self, request):
        s = PlatformSettings.load()
        return Response({"free_episodes_count": s.free_episodes_count})

    def patch(self, request):
        s = PlatformSettings.load()
        value = _int(request.data.get("free_episodes_count"), None, -1, 10_000)
        if value is None or not 0 <= value <= 50:
            return Response({"detail": "Nombre d'épisodes gratuits invalide (0 à 50)."}, status=400)
        if value != s.free_episodes_count:
            log_action(request, "settings.update", s, {"free_episodes_count": [s.free_episodes_count, value]})
            s.free_episodes_count = value
            s.save()
        return Response({"free_episodes_count": s.free_episodes_count})


# ======================================================================== Catégories
def _category(c, n=None):
    return {"id": c.pk, "name": c.name, "slug": c.slug, "order": c.order, "is_active": c.is_active,
            "series_count": n if n is not None else c.series.count()}


class CategoryCreateView(AdminAPIView):
    required_permission = {"GET": "series.view", "POST": "series.manage"}

    def get(self, request):
        rows = Category.objects.annotate(n=Count("series")).order_by("order", "name")
        return Response([_category(c, c.n) for c in rows])

    def post(self, request):
        name = _text(request.data, "name", 80)
        if len(name) < 2:
            return Response({"detail": "Nom de catégorie trop court."}, status=400)
        try:
            with transaction.atomic():
                c = Category.objects.create(name=name, order=_int(request.data.get("order"), 0, 0, 999),
                                            is_active=_bool(request.data.get("is_active", True)))
        except IntegrityError:
            return Response({"detail": "Cette catégorie existe déjà."}, status=400)
        log_action(request, "category.create", c)
        return Response(_category(c, 0), status=201)


class CategoryItemView(AdminAPIView):
    required_permission = "series.manage"

    def patch(self, request, pk):
        c = get_object_or_404(Category, pk=pk)
        changes = {}
        if "name" in request.data:
            name = _text(request.data, "name", 80)
            if len(name) < 2:
                return Response({"detail": "Nom de catégorie trop court."}, status=400)
            changes["name"] = [c.name, name]
            c.name = name
        if "order" in request.data:
            c.order = _int(request.data.get("order"), c.order, 0, 999)
        if "is_active" in request.data:
            changes["is_active"] = [c.is_active, _bool(request.data.get("is_active"))]
            c.is_active = changes["is_active"][1]
        try:
            c.save()
        except IntegrityError:
            return Response({"detail": "Une autre catégorie porte déjà ce nom."}, status=400)
        log_action(request, "category.update", c, changes)
        return Response(_category(c))

    def delete(self, request, pk):
        c = get_object_or_404(Category, pk=pk)
        log_action(request, "category.delete", c)
        c.delete()  # les séries restent, seule l'étiquette disparaît
        return Response(status=204)


# ======================================================================== Bannières
def _banner(request, b):
    now = timezone.now()
    live = b.is_active and (not b.starts_at or b.starts_at <= now) and (not b.ends_at or b.ends_at > now)
    return {
        "id": b.pk, "title": b.title, "subtitle": b.subtitle, "image": _image_url(request, b.image),
        "series": {"id": b.series_id, "title": b.series.title, "slug": b.series.slug} if b.series_id else None,
        "order": b.order, "is_active": b.is_active, "starts_at": _iso(b.starts_at), "ends_at": _iso(b.ends_at),
        "visible_now": live,
    }


def _apply_banner(request, b, creating):
    data, errors = request.data, {}
    if creating or "title" in data:
        b.title = _text(data, "title", 120)
        if len(b.title) < 2:
            errors["title"] = "Titre obligatoire."
    if "subtitle" in data:
        b.subtitle = _text(data, "subtitle", 200)
    if "order" in data:
        b.order = _int(data.get("order"), b.order or 0, 0, 999)
    if "is_active" in data:
        b.is_active = _bool(data.get("is_active"))
    if "series" in data:
        sid = _int(data.get("series"))
        b.series = Series.objects.filter(pk=sid).first() if sid else None
    for field in ("starts_at", "ends_at"):
        if field in data:
            raw = str(data.get(field) or "").strip()
            value = parse_datetime(raw) if raw else None
            if raw and value is None:
                errors[field] = "Date invalide."
            elif value is not None and timezone.is_naive(value):
                value = timezone.make_aware(value)
            setattr(b, field, value)
    if b.starts_at and b.ends_at and b.ends_at <= b.starts_at:
        errors["ends_at"] = "La fin doit être après le début."
    image = request.FILES.get("image")
    if image:
        problem = _check_image(image, "Image")
        if problem:
            errors["image"] = problem
        else:
            b.image = image
    elif creating:
        errors["image"] = "Image obligatoire (format paysage, ex. 1600×600)."
    return errors


class BannerListView(AdminAPIView):
    required_permission = {"GET": "series.view", "POST": "series.manage"}

    def get(self, request):
        return Response([_banner(request, b) for b in Banner.objects.select_related("series").order_by("order", "-id")])

    def post(self, request):
        b = Banner()
        errors = _apply_banner(request, b, creating=True)
        if errors:
            return Response({"detail": "Formulaire incomplet.", "errors": errors}, status=400)
        b.save()
        log_action(request, "banner.create", b)
        return Response(_banner(request, b), status=201)


class BannerItemView(AdminAPIView):
    required_permission = "series.manage"

    def patch(self, request, pk):
        b = get_object_or_404(Banner.objects.select_related("series"), pk=pk)
        errors = _apply_banner(request, b, creating=False)
        if errors:
            return Response({"detail": "Formulaire invalide.", "errors": errors}, status=400)
        b.save()
        log_action(request, "banner.update", b)
        return Response(_banner(request, b))

    def delete(self, request, pk):
        b = get_object_or_404(Banner, pk=pk)
        log_action(request, "banner.delete", b)
        b.delete()
        return Response(status=204)


# ======================================================================== Pays et opérateurs
def _operator(request, op, country_code):
    return {
        "id": op.pk, "code": op.code, "name": op.name, "prefixes": op.prefixes, "color": op.color,
        "logo": _image_url(request, op.logo), "is_active": op.is_active, "order": op.order,
        "payable": reeserva.supports(country_code, op) if mobile_money_provider_name() == reeserva.PROVIDER else True,
    }


def _country(request, c):
    route = reeserva.COVERAGE.get(c.code)
    return {
        "id": c.pk, "code": c.code, "name": c.name, "flag": c.flag, "dial_code": c.dial_code, "currency": c.currency,
        "phone_digits": c.phone_digits, "is_active": c.is_active, "mobile_money_enabled": c.mobile_money_enabled,
        "order": c.order, "covered": bool(route and route[0] == c.currency),
        "operators": [_operator(request, op, c.code) for op in c.operators.all()],
    }


class CountryListView(AdminAPIView):
    required_permission = "payments.manage"

    def get(self, request):
        rows = Country.objects.prefetch_related("operators").order_by("order", "name")
        return Response({"provider": mobile_money_provider_name(), "countries": [_country(request, c) for c in rows]})


class CountryItemView(AdminAPIView):
    required_permission = "payments.manage"
    sensitive_methods = ("PATCH",)

    def patch(self, request, pk):
        c = get_object_or_404(Country.objects.prefetch_related("operators"), pk=pk)
        changes = {}
        for field in ("is_active", "mobile_money_enabled"):
            if field in request.data:
                value = _bool(request.data.get(field))
                changes[field] = [getattr(c, field), value]
                setattr(c, field, value)
        if "phone_digits" in request.data:
            c.phone_digits = _int(request.data.get("phone_digits"), c.phone_digits, 6, 13)
        if "order" in request.data:
            c.order = _int(request.data.get("order"), c.order, 0, 999)
        c.save()
        cache.delete(COUNTRIES_CACHE_KEY)
        log_action(request, "country.update", c, changes)
        return Response(_country(request, c))


class OperatorItemView(AdminAPIView):
    required_permission = "payments.manage"
    sensitive_methods = ("PATCH",)

    def patch(self, request, pk):
        op = get_object_or_404(Operator.objects.select_related("country"), pk=pk)
        data, changes = request.data, {}
        if "name" in data:
            name = _text(data, "name", 60)
            if len(name) < 2:
                return Response({"detail": "Nom trop court."}, status=400)
            op.name = name
        if "is_active" in data:
            changes["is_active"] = [op.is_active, _bool(data.get("is_active"))]
            op.is_active = changes["is_active"][1]
        if "prefixes" in data:
            parts = [p.strip() for p in str(data.get("prefixes") or "").replace(" ", ",").split(",") if p.strip()]
            if any(not p.isdigit() or len(p) > 4 for p in parts):
                return Response({"detail": "Préfixes : chiffres séparés par des virgules (ex. 06 ou 81,82,83)."}, status=400)
            changes["prefixes"] = [op.prefixes, ",".join(parts)]
            op.prefixes = ",".join(parts)
        if "color" in data:
            color = str(data.get("color") or "")
            if len(color) == 7 and color.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in color[1:]):
                op.color = color
        if "order" in data:
            op.order = _int(data.get("order"), op.order, 0, 999)
        logo = request.FILES.get("logo")
        if logo:
            problem = _check_image(logo, "Logo")
            if problem:
                return Response({"detail": problem}, status=400)
            op.logo = logo
        if _bool(data.get("remove_logo", False)) and op.logo:
            op.logo.delete(save=False)
            op.logo = ""
        op.save()
        cache.delete(COUNTRIES_CACHE_KEY)
        log_action(request, "operator.update", op, changes)
        return Response(_operator(request, op, op.country.code))


# ======================================================================== Abonnements
def _subscription(s, now):
    return {
        "id": s.pk, "user": {"id": s.user_id, "email": s.user.email, "full_name": s.user.full_name},
        "plan": s.plan.name, "plan_code": s.plan.code, "start_at": _iso(s.start_at), "end_at": _iso(s.end_at),
        "source": s.source, "source_label": s.get_source_display(), "amount_paid": s.amount_paid,
        "state": "active" if s.start_at <= now < s.end_at else ("upcoming" if s.start_at > now else "ended"),
    }


def subscriptions_queryset(params, now=None):
    """Abonnements avec les filtres de la page Abonnements (partagée avec l'export PDF)."""
    now = now or timezone.now()
    qs = Subscription.objects.select_related("user", "plan").order_by("-start_at")
    state = params.get("state")
    if state == "active":
        qs = qs.filter(start_at__lte=now, end_at__gt=now)
    elif state == "ended":
        qs = qs.filter(end_at__lte=now)
    source = params.get("source")
    if source in dict(Subscription.SOURCE_CHOICES):
        qs = qs.filter(source=source)
    search = (params.get("search") or "").strip()[:100]
    if search:
        qs = qs.filter(Q(user__email__icontains=search) | Q(user__full_name__icontains=search))
    user_id = _int(params.get("user"))
    if user_id:
        qs = qs.filter(user_id=user_id)
    if params.get("started_days"):
        # Début de la période d'abonnement : aujourd'hui, 7, 30, 90 jours ou 12 mois.
        from .stats import parse_period

        started = parse_period({"days": params.get("started_days")})
        qs = qs.filter(start_at__gte=started.start_dt, start_at__lt=started.end_dt)
    return qs


class SubscriptionListView(AdminAPIView):
    required_permission = {"GET": "users.view", "POST": "subscriptions.manage"}
    sensitive_methods = ("POST",)

    def get(self, request):
        now = timezone.now()
        qs = subscriptions_queryset(request.query_params, now)
        response = self.paginate(request, qs, lambda s: _subscription(s, now))
        response.data["plans"] = [{"code": p.code, "name": p.name, "duration_days": p.duration_days}
                                  for p in Plan.objects.order_by("order", "duration_days")]
        response.data["active_count"] = Subscription.objects.active(now).values("user").distinct().count()
        return response

    def post(self, request):
        """Offre un accès Premium : une offre existante, ou un nombre de jours précis."""
        user = User.objects.filter(pk=_int(request.data.get("user"))).first()
        if user is None:
            return Response({"detail": "Utilisateur introuvable."}, status=400)
        plan = Plan.objects.filter(code=str(request.data.get("plan") or "")).first()
        if plan is None:
            return Response({"detail": "Choisis une offre."}, status=400)
        days = _int(request.data.get("days"), plan.duration_days, 1, 366)
        now = timezone.now()
        current_end = (Subscription.objects.filter(user=user, end_at__gt=now).order_by("-end_at")
                       .values_list("end_at", flat=True).first())
        start = max(now, current_end) if current_end else now
        sub = Subscription.objects.create(user=user, plan=plan, start_at=start, end_at=start + timedelta(days=days),
                                          amount_paid=0, source=Subscription.SOURCE_ADMIN)
        note = _text(request.data, "note", 150)
        log_action(request, "subscription.grant", user, {"plan": plan.code, "days": days, "note": note,
                                                         "until": _iso(sub.end_at)})
        return Response(_subscription(Subscription.objects.select_related("user", "plan").get(pk=sub.pk), now), status=201)


class SubscriptionItemView(AdminAPIView):
    required_permission = "subscriptions.manage"
    sensitive_methods = ("PATCH",)

    def patch(self, request, pk):
        """Retire l'accès : la période se termine maintenant (le paiement éventuel reste tracé)."""
        sub = get_object_or_404(Subscription.objects.select_related("user", "plan"), pk=pk)
        if request.data.get("action") != "revoke":
            return Response({"detail": "Action inconnue."}, status=400)
        now = timezone.now()
        if sub.end_at > now:
            old_end = sub.end_at
            sub.end_at = max(now, sub.start_at)
            sub.save(update_fields=["end_at"])
            log_action(request, "subscription.revoke", sub.user, {"plan": sub.plan.code, "was_until": _iso(old_end),
                                                                  "reason": _text(request.data, "reason", 150)})
        return Response(_subscription(sub, now))


# ======================================================================== Journaux des prestataires
class WebhookLogView(AdminAPIView):
    required_permission = "payments.manage"

    def get(self, request):
        qs = WebhookEvent.objects.order_by("-received_at")
        status_ = request.query_params.get("status")
        if status_ in dict(WebhookEvent.STATUS_CHOICES):
            qs = qs.filter(status=status_)
        search = (request.query_params.get("search") or "").strip()[:80]
        if search:
            qs = qs.filter(Q(reference__icontains=search) | Q(event_type__icontains=search))
        return self.paginate(request, qs, lambda w: {
            "id": w.pk, "event_type": w.event_type, "environment": w.environment, "reference": w.reference,
            "status": w.status, "status_label": w.get_status_display(), "signature_valid": w.signature_valid,
            "transaction": str(w.transaction.public_id) if w.transaction_id else None, "error": w.error,
            "received_at": _iso(w.received_at), "processed_at": _iso(w.processed_at), "payload": _mask_phones(w.payload),
        })


class ProviderCallLogView(AdminAPIView):
    required_permission = "payments.manage"

    def get(self, request):
        qs = ProviderCall.objects.select_related("transaction").order_by("-created_at")
        if request.query_params.get("failed") in ("1", "true"):
            qs = qs.filter(success=False)
        search = (request.query_params.get("search") or "").strip()[:80]
        if search:
            qs = qs.filter(Q(endpoint__icontains=search) | Q(error__icontains=search))
        return self.paginate(request, qs, lambda c: {
            "id": c.pk, "method": c.method, "endpoint": c.endpoint, "status_code": c.status_code, "success": c.success,
            "duration_ms": c.duration_ms, "error": c.error, "created_at": _iso(c.created_at),
            "transaction": str(c.transaction.public_id) if c.transaction_id else None,
            "request": c.request_body, "response": c.response_body,
        })
