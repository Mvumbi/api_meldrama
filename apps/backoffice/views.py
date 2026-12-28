"""API du tableau de bord d'administration (/api/admin/...) et mesure d'audience (/api/analytics/visit/).

Chaque vue exige une permission précise du catalogue (voir permissions_catalog.py) et chaque
action sensible est enregistrée dans le journal (AdminActionLog).
"""

import csv
from datetime import timedelta
import secrets
import string

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction as db_transaction
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts import lockout
from apps.accounts.authentication import AccountJWTAuthentication
from apps.catalog.models import Series, WatchProgress
from apps.payments.models import Transaction
from apps.subscriptions.models import Subscription

from . import notifications, stats
from .access import (
    AdminSensitiveBurstThrottle,
    AdminSensitiveThrottle,
    AdminThrottle,
    HasAdminPermission,
    log_action,
    staff_member,
    user_permissions,
)
from .models import AdminActionLog, Role, StaffMember, Visit
from .permissions_catalog import ALL_CODES, catalog_as_list, clean_codes
from .reports import build_transactions_pdf
from .tracking import record_visit

User = get_user_model()


def absolutize_covers(request, rows):
    """Les affiches sont servies par l'API : adresse complète pour le site web."""
    for row in rows:
        cover = row.get("cover")
        if cover and cover.startswith("/"):
            row["cover"] = request.build_absolute_uri(cover)
    return rows


class AdminPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class AdminAPIView(APIView):
    permission_classes = [HasAdminPermission]
    throttle_classes = [AdminThrottle, AdminSensitiveBurstThrottle, AdminSensitiveThrottle]
    required_permission = None
    # Méthodes considérées comme sensibles (en plus de DELETE) : limites de requêtes plus strictes.
    sensitive_methods = ()

    def paginate(self, request, queryset, serialize):
        paginator = AdminPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response([serialize(obj) for obj in page])


def _iso(dt):
    return dt.isoformat() if dt else None


def _role_dict(role: Role, members_count=None):
    return {
        "id": role.pk,
        "name": role.name,
        "description": role.description,
        "permissions": clean_codes(role.permissions),
        "is_system": role.is_system,
        "members_count": members_count if members_count is not None else role.members.count(),
        "updated_at": _iso(role.updated_at),
    }


# ======================================================================== Mesure d'audience
class OptionalJWTAuthentication(AccountJWTAuthentication):
    """Un jeton invalide ou expiré ne bloque pas la mesure d'audience : la visite reste anonyme."""

    def authenticate(self, request):
        try:
            return super().authenticate(request)
        except Exception:
            return None


class VisitView(APIView):
    authentication_classes = [OptionalJWTAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "analytics_visit"

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        record_visit(request, data)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ======================================================================== Session de l'admin
class MeView(AdminAPIView):
    def get(self, request):
        user = request.user
        member = staff_member(user)
        perms = sorted(user_permissions(user))
        return Response({
            "id": user.pk,
            "email": user.email,
            "full_name": user.full_name,
            "is_superuser": user.is_superuser,
            "role": member.role.name if member else ("Super administrateur" if user.is_superuser else ""),
            "permissions": perms,
        })


class PermissionsCatalogView(AdminAPIView):
    def get(self, request):
        return Response(catalog_as_list())


# ======================================================================== Statistiques
class OverviewView(AdminAPIView):
    required_permission = "dashboard.view"

    def get(self, request):
        period = stats.parse_period(request.query_params)
        data = stats.overview(period)
        absolutize_covers(request, data["top_series"])
        perms = user_permissions(request.user)
        # Montants et transactions visibles seulement avec la permission « ventes ».
        if "transactions.view" not in perms:
            data["kpis"]["revenue"] = []
            data["charts"]["revenue"] = []
            data["revenue_by_series"] = []
            data["recent_transactions"] = []
        data["todo"] = _todo(perms)
        return Response(data)


def _todo(perms) -> list[dict]:
    """Points qui demandent une action de l'équipe, selon ses permissions (liste vide = tout va bien)."""
    from datetime import timedelta

    from apps.catalog.models import Episode

    items = []
    if "series.view" in perms:
        errors = Episode.objects.filter(status=Episode.STATUS_ERROR).count()
        if errors:
            items.append({"key": "video_error", "level": "danger", "count": errors,
                          "label": "vidéo(s) en échec d'encodage à renvoyer", "link": "/admin/series"})
        ready_hidden = Episode.objects.filter(status=Episode.STATUS_READY, is_published=False).count()
        if ready_hidden:
            items.append({"key": "ready_hidden", "level": "warning", "count": ready_hidden,
                          "label": "épisode(s) prêt(s) mais non publié(s)", "link": "/admin/series"})
        drafts = Series.objects.filter(is_published=False).count()
        if drafts:
            items.append({"key": "series_draft", "level": "info", "count": drafts,
                          "label": "série(s) en brouillon, invisible(s) du public", "link": "/admin/series"})
    if "transactions.view" in perms:
        since = timezone.now() - timedelta(days=1)
        failed = Transaction.objects.filter(status=Transaction.STATUS_FAILED, updated_at__gte=since).count()
        if failed:
            items.append({"key": "payments_failed", "level": "warning", "count": failed,
                          "label": "paiement(s) échoué(s) ces dernières 24 h", "link": "/admin/transactions"})
        pending = Transaction.objects.filter(
            status__in=[Transaction.STATUS_PENDING, Transaction.STATUS_PROCESSING],
            created_at__lt=timezone.now() - timedelta(minutes=30), created_at__gte=timezone.now() - timedelta(days=2),
        ).count()
        if pending:
            items.append({"key": "payments_pending", "level": "info", "count": pending,
                          "label": "paiement(s) en attente depuis plus de 30 min", "link": "/admin/transactions"})
    return items


class AudienceView(AdminAPIView):
    required_permission = "analytics.view"

    def get(self, request):
        return Response(stats.audience(stats.parse_period(request.query_params)))


# ======================================================================== Séries
class SeriesListView(AdminAPIView):
    required_permission = "series.view"

    def get(self, request):
        period = stats.parse_period(request.query_params)
        rows = stats.series_table(
            period,
            search=(request.query_params.get("search") or "").strip()[:100],
            ordering=request.query_params.get("ordering") or "views",
        )
        absolutize_covers(request, rows)
        if "transactions.view" not in user_permissions(request.user):
            for row in rows:
                row["revenue_period"] = []
                row["sales_period"] = None
        return Response({"period": period.as_dict(), "results": rows})


class SeriesUpdateView(AdminAPIView):
    required_permission = "series.manage"
    sensitive_methods = ("PATCH",)

    def patch(self, request, pk):
        series = get_object_or_404(Series, pk=pk)
        if "is_published" not in request.data:
            return Response({"detail": "Rien à modifier."}, status=400)
        value = bool(request.data.get("is_published"))
        if series.is_published != value:
            series.is_published = value
            series.save(update_fields=["is_published", "updated_at"])
            log_action(request, "series.publish" if value else "series.unpublish", series)
        return Response({"id": series.pk, "is_published": series.is_published})


# ======================================================================== Transactions
def _filters_label(params) -> str:
    parts = []
    labels = dict(Transaction.STATUS_CHOICES)
    if params.get("status") in labels:
        parts.append(f"statut « {labels[params['status']]} »")
    if params.get("method"):
        parts.append(f"moyen « {dict(Transaction.METHOD_CHOICES).get(params['method'], params['method'])} »")
    if params.get("country"):
        parts.append(f"pays {params['country'].upper()[:2]}")
    if params.get("currency"):
        parts.append(f"devise {params['currency'].upper()[:3]}")
    if params.get("search"):
        parts.append(f"recherche « {params['search'][:40]} »")
    return ", ".join(parts) or "aucun"


def _period_label(period) -> str:
    return f"du {period.start:%d/%m/%Y} au {period.end:%d/%m/%Y}"


class TransactionListView(AdminAPIView):
    required_permission = "transactions.view"

    def get(self, request):
        period = stats.parse_period(request.query_params)
        qs = stats.filter_transactions(request.query_params, period)
        summary = {
            "count": qs.count(),
            "completed": qs.filter(status=Transaction.STATUS_COMPLETED).count(),
            "revenue": stats.revenue_by_currency(stats.channel_filter(qs.filter(status=Transaction.STATUS_COMPLETED))),
            "channels": stats.revenue_channels(qs.filter(status=Transaction.STATUS_COMPLETED)),
        }
        response = self.paginate(request, qs, stats.transaction_row)
        response.data["summary"] = summary
        response.data["period"] = period.as_dict()
        return response


class TransactionExportPDFView(AdminAPIView):
    required_permission = ["transactions.view", "reports.export"]

    def get(self, request):
        period = stats.parse_period(request.query_params)
        qs = stats.filter_transactions(request.query_params, period)
        try:
            pdf = build_transactions_pdf(
                qs,
                period_label=_period_label(period),
                filters_label=_filters_label(request.query_params),
                generated_by=request.user.full_name or request.user.email,
            )
        except ImportError:
            return Response(
                {"detail": "Export PDF indisponible : installez le paquet « reportlab » sur le serveur."},
                status=503,
            )
        log_action(request, "report.pdf", target_type="transactions",
                   target_repr=_period_label(period), details={"filters": _filters_label(request.query_params)})
        filename = f"meldrama-transactions-{period.start:%Y%m%d}-{period.end:%Y%m%d}.pdf"
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        return response


class TransactionExportCSVView(AdminAPIView):
    required_permission = ["transactions.view", "reports.export"]

    def get(self, request):
        period = stats.parse_period(request.query_params)
        qs = stats.filter_transactions(request.query_params, period)[:20000]
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        filename = f"meldrama-transactions-{period.start:%Y%m%d}-{period.end:%Y%m%d}.csv"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        response.write("﻿")  # Excel ouvre correctement les accents
        writer = csv.writer(response, delimiter=";")
        writer.writerow(["Date", "Payée le", "Client", "Email", "Offre", "Série", "Moyen", "Opérateur", "Pays",
                         "Montant", "Devise", "Frais", "Net", "Statut", "Référence prestataire", "Identifiant"])
        for t in qs:
            writer.writerow([
                timezone.localtime(t.created_at).strftime("%d/%m/%Y %H:%M"),
                timezone.localtime(t.completed_at).strftime("%d/%m/%Y %H:%M") if t.completed_at else "",
                _csv_safe(t.user.full_name), _csv_safe(t.user.email), _csv_safe(t.plan.name if t.plan_id else ""),
                _csv_safe(t.series.title if t.series_id else ""), t.get_method_display(),
                _csv_safe(t.operator.name if t.operator_id else ""),
                (t.country.code if t.country_id else t.country_code) or "",
                _csv_amount(t.amount, t.currency), t.currency, _csv_amount(t.fees, t.currency),
                _csv_amount(t.net_amount, t.currency), t.get_status_display(), t.reference, t.public_id,
            ])
        log_action(request, "report.csv", target_type="transactions", target_repr=_period_label(period))
        return response


def _csv_safe(value) -> str:
    """Empêche l'injection de formules dans Excel (cellules commençant par = + - @)."""
    text = str(value or "")
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


# ======================================================================== Utilisateurs
def _latest_visit(field):
    return Subquery(
        Visit.objects.filter(user=OuterRef("pk")).exclude(**{field: ""}).order_by("-last_seen").values(field)[:1]
    )


class UserListView(AdminAPIView):
    required_permission = {"GET": "users.view", "POST": "users.manage"}
    sensitive_methods = ("POST",)

    def post(self, request):
        """Création d'un compte client depuis le tableau de bord (jamais un membre de l'équipe : page Équipe)."""
        data, errors = _clean_user_input(request.data, creating=True)
        if errors:
            return Response(errors, status=400)
        with db_transaction.atomic():
            u = User(email=data["email"], full_name=data.get("full_name", ""), phone=data.get("phone", ""),
                     is_active=data.get("is_active", True))
            u.email_verified_at = timezone.now() if data.get("email_verified", True) else None
            if data.get("password"):
                u.set_password(data["password"])
            else:
                u.set_unusable_password()  # la personne définit son mot de passe avec « Mot de passe oublié »
            u.save()
        log_action(request, "user.create", u, {
            "with_password": bool(data.get("password")), "email_verified": u.email_verified_at is not None,
        })
        return Response(_user_row(u), status=201)

    def get(self, request):
        return self.paginate(request, users_queryset(request.query_params), _user_row)


USER_FILTER_LABELS = {
    "subscribed": "abonnés", "inactive": "comptes désactivés", "staff": "équipe", "buyers": "acheteurs",
    "never_bought": "jamais acheté", "unverified": "email non confirmé", "locked": "comptes bloqués",
    "google": "inscrits avec Google",
}


def users_queryset(params):
    """Liste des utilisateurs avec les filtres de la page Utilisateurs (partagée avec l'export PDF)."""
    now = timezone.now()
    qs = User.objects.annotate(
        is_subscribed=Exists(Subscription.objects.active(now).filter(user=OuterRef("pk"))),
        purchases=Count("transactions", filter=Q(transactions__status=Transaction.STATUS_COMPLETED), distinct=True),
        last_country=_latest_visit("country_code"),
        last_city=_latest_visit("city"),
        last_device=_latest_visit("device_type"),
        last_visit=Subquery(Visit.objects.filter(user=OuterRef("pk")).order_by("-last_seen").values("last_seen")[:1]),
        via_google=_via_google(),
    ).select_related("staff_profile__role")
    search = (params.get("search") or "").strip()[:100]
    if search:
        qs = qs.filter(Q(email__icontains=search) | Q(full_name__icontains=search) | Q(phone__icontains=search))
    flt = params.get("filter")
    if flt == "subscribed":
        qs = qs.filter(is_subscribed=True)
    elif flt == "inactive":
        qs = qs.filter(is_active=False)
    elif flt == "staff":
        qs = qs.filter(Q(staff_profile__isnull=False) | Q(is_superuser=True))
    elif flt == "buyers":
        qs = qs.filter(purchases__gt=0)
    elif flt == "never_bought":
        qs = qs.filter(purchases=0)
    elif flt == "unverified":
        qs = qs.filter(email_verified_at__isnull=True)
    elif flt == "locked":
        qs = qs.filter(Q(locked_at__isnull=False) | Q(login_locked_until__gt=now))
    elif flt == "google":
        qs = qs.filter(via_google=True)
    country = (params.get("country") or "").upper()
    if len(country) == 2 and country.isalpha():
        qs = qs.filter(last_country=country)
    if params.get("joined_days") or params.get("joined_start"):
        joined = stats.parse_period({"days": params.get("joined_days"),
                                     "start": params.get("joined_start"),
                                     "end": params.get("joined_end")})
        qs = qs.filter(date_joined__gte=joined.start_dt, date_joined__lt=joined.end_dt)
    ordering = {"recent": "-date_joined", "oldest": "date_joined", "login": "-last_login",
                "purchases": "-purchases"}.get(params.get("ordering"), "-date_joined")
    return qs.order_by(ordering, "-pk")


USER_EDITABLE = ("email", "full_name", "phone", "email_verified", "is_active", "password")


def _clean_user_input(payload, creating=False, user=None):
    """Valide les champs d'un compte saisis dans le tableau de bord. Renvoie (données propres, erreurs)."""
    from rest_framework import serializers as drf_serializers

    from apps.accounts.validators import clean_full_name, normalize_phone

    data, errors = {}, {}
    if not isinstance(payload, dict):
        return {}, {"detail": "Données invalides."}
    if creating or "email" in payload:
        email = str(payload.get("email") or "").strip().lower()[:254]
        try:
            validate_email(email)
        except DjangoValidationError:
            errors["email"] = "Adresse email invalide."
        else:
            taken = User.objects.filter(email__iexact=email)
            if user is not None:
                taken = taken.exclude(pk=user.pk)
            if taken.exists():
                errors["email"] = "Un compte existe déjà avec cette adresse email."
            data["email"] = email
    for field, cleaner in (("full_name", clean_full_name), ("phone", normalize_phone)):
        if field in payload:
            try:
                data[field] = cleaner(payload.get(field))
            except drf_serializers.ValidationError as exc:
                errors[field] = str(exc.detail[0]) if isinstance(exc.detail, list) else str(exc.detail)
    for field in ("email_verified", "is_active"):
        if field in payload:
            if not isinstance(payload[field], bool):
                errors[field] = "Valeur invalide."
            else:
                data[field] = payload[field]
    password = payload.get("password")
    if password not in (None, ""):
        if not isinstance(password, str) or len(password) > 128:
            errors["password"] = "Mot de passe invalide."
        else:
            candidate = user or User(email=data.get("email", ""), full_name=data.get("full_name", ""))
            try:
                validate_password(password, user=candidate)
                data["password"] = password
            except DjangoValidationError as exc:
                errors["password"] = " ".join(exc.messages)
    return data, errors


def _team_account(u):
    return u.is_superuser or u.is_staff or StaffMember.objects.filter(user=u).exists()


def _via_google():
    """Annotation : le compte est-il relié à Google (« Continuer avec Google ») ?"""
    from apps.accounts.models import SocialAccount

    return Exists(SocialAccount.objects.filter(user=OuterRef("pk"), provider=SocialAccount.PROVIDER_GOOGLE))


def _security(u):
    """État de sécurité du compte pour le tableau de bord."""
    if u.locked_at:
        return {"state": "locked", "since": _iso(u.locked_at), "reason": u.lock_reason}
    if u.lock_seconds_remaining:
        return {"state": "blocked", "until": _iso(u.login_locked_until), "minutes": max(1, -(-u.lock_seconds_remaining // 60))}
    return {"state": "ok", "failed_attempts": u.failed_login_attempts}


def _last_seen(u):
    """Dernière activité réelle : connexion (mot de passe, code, renouvellement) ou dernière visite connectée."""
    dates = [d for d in (u.last_login, getattr(u, "last_visit", None)) if d]
    return max(dates) if dates else None


def _user_row(u):
    try:
        member = u.staff_profile
    except StaffMember.DoesNotExist:
        member = None
    return {
        "id": u.pk, "email": u.email, "full_name": u.full_name, "phone": stats.mask_phone(u.phone),
        "date_joined": _iso(u.date_joined), "last_login": _iso(_last_seen(u)), "is_active": u.is_active,
        "email_verified": u.email_verified_at is not None, "security": _security(u),
        "is_subscribed": getattr(u, "is_subscribed", False), "purchases": getattr(u, "purchases", 0),
        "country_code": getattr(u, "last_country", "") or "", "city": getattr(u, "last_city", "") or "",
        "device_type": getattr(u, "last_device", "") or "",
        "role": "Super administrateur" if u.is_superuser else (member.role.name if member else ""),
        "auth_providers": ["google"] if getattr(u, "via_google", False) else [],
    }


class UserDetailView(AdminAPIView):
    required_permission = {"GET": "users.view", "PATCH": "users.manage", "DELETE": "users.manage"}
    sensitive_methods = ("PATCH",)

    def get(self, request, pk):
        u = get_object_or_404(User.objects.select_related("staff_profile__role").annotate(
            last_visit=Subquery(Visit.objects.filter(user=OuterRef("pk")).order_by("-last_seen").values("last_seen")[:1]),
            via_google=_via_google(),
        ), pk=pk)
        now = timezone.now()
        subs = Subscription.objects.filter(user=u).select_related("plan").order_by("-start_at")[:20]
        txs = Transaction.objects.filter(user=u).select_related("plan", "series", "operator", "country").order_by("-created_at")[:20]
        visits = Visit.objects.filter(user=u).order_by("-last_seen")[:15]
        perms = user_permissions(request.user)
        data = _user_row(u)
        data["phone"] = u.phone if "users.manage" in perms else stats.mask_phone(u.phone)
        data["is_subscribed"] = Subscription.objects.active(now).filter(user=u).exists()
        data["subscriptions"] = [
            {"id": s.pk, "plan": s.plan.name, "start_at": _iso(s.start_at), "end_at": _iso(s.end_at), "source": s.get_source_display(),
             "amount_paid": s.amount_paid, "active": s.start_at <= now < s.end_at}
            for s in subs
        ]
        data["transactions"] = [stats.transaction_row(t) for t in txs] if "transactions.view" in perms else []
        data["visits"] = [
            {"day": v.day.isoformat(), "platform": v.platform, "country_code": v.country_code, "city": v.city,
             "device_type": v.device_type, "os": v.os, "browser": v.browser, "pageviews": v.pageviews}
            for v in visits
        ]
        data["series_started"] = WatchProgress.objects.filter(user=u).count()
        data["has_password"] = u.has_usable_password()
        return Response(data)

    def patch(self, request, pk):
        u = get_object_or_404(User, pk=pk)
        action = str(request.data.get("action") or "")
        if action:
            return self._security_action(request, u, action)
        if any(f in request.data for f in USER_EDITABLE if f != "is_active"):
            return self._edit(request, u)
        if "is_active" not in request.data:
            return Response({"detail": "Rien à modifier."}, status=400)
        if u.pk == request.user.pk:
            return Response({"detail": "Vous ne pouvez pas désactiver votre propre compte."}, status=400)
        if u.is_superuser or StaffMember.objects.filter(user=u).exists():
            return Response({"detail": "Ce compte appartient à l'équipe : gérez-le depuis la page Équipe."}, status=403)
        value = bool(request.data.get("is_active"))
        if u.is_active != value:
            u.is_active = value
            u.save(update_fields=["is_active"])
            if not value:
                from apps.accounts.sessions import revoke_all_sessions

                revoke_all_sessions(u)  # compte désactivé : déconnecté de tous les appareils
            log_action(request, "user.activate" if value else "user.deactivate", u)
        return Response({"id": u.pk, "is_active": u.is_active})

    def _edit(self, request, u):
        """Modifier un compte client : nom, email, téléphone, email confirmé, actif, nouveau mot de passe."""
        if u.pk == request.user.pk:
            return Response({"detail": "Modifiez votre propre compte depuis votre profil."}, status=400)
        if _team_account(u):
            return Response({"detail": "Ce compte appartient à l'équipe : gérez-le depuis la page Équipe."}, status=403)
        payload = {k: request.data[k] for k in USER_EDITABLE if k in request.data}
        data, errors = _clean_user_input(payload, user=u)
        if errors:
            return Response(errors, status=400)
        changed, sign_out = [], False
        with db_transaction.atomic():
            for field in ("full_name", "phone", "is_active"):
                if field in data and getattr(u, field) != data[field]:
                    setattr(u, field, data[field])
                    changed.append(field)
            if "email" in data and data["email"] != u.email:
                u.email = data["email"]
                changed.append("email")
                sign_out = True  # adresse de connexion changée : toutes les sessions sont fermées
            if "email_verified" in data and data["email_verified"] != (u.email_verified_at is not None):
                u.email_verified_at = timezone.now() if data["email_verified"] else None
                changed.append("email_verified")
            if data.get("password"):
                u.set_password(data["password"])
                changed.append("password")
                sign_out = True
            if changed:
                u.save()
        if sign_out or ("is_active" in changed and not u.is_active):
            from apps.accounts.views import logout_everywhere

            logout_everywhere(u)
        if changed:
            # Jamais la valeur d'un mot de passe dans le journal : seulement le nom des champs modifiés.
            log_action(request, "user.update", u, {"fields": changed})
        row = _user_row(u)
        row["phone"] = u.phone
        row["has_password"] = u.has_usable_password()
        return Response({**row, "changed": changed})

    def delete(self, request, pk):
        """Supprimer un compte client. Confirmation obligatoire : l'adresse email du compte.

        Sans paiement : suppression complète. Avec des paiements (à garder pour la comptabilité) :
        le compte est anonymisé (email, nom, téléphone effacés), désactivé et déconnecté partout.
        """
        u = get_object_or_404(User, pk=pk)
        if u.pk == request.user.pk:
            return Response({"detail": "Vous ne pouvez pas supprimer votre propre compte."}, status=400)
        if _team_account(u):
            return Response({"detail": "Ce compte appartient à l'équipe : retirez-le d'abord depuis la page Équipe."}, status=403)
        confirm = str(request.data.get("confirm") or "").strip().lower() if isinstance(request.data, dict) else ""
        if not confirm or confirm != u.email.lower():
            return Response({"confirm": "Saisissez l'adresse email du compte pour confirmer la suppression."}, status=400)
        email, user_id = u.email, u.pk
        from apps.accounts.views import logout_everywhere

        with db_transaction.atomic():
            if Transaction.objects.filter(user=u).exists():
                logout_everywhere(u)
                u.email = f"supprime-{u.pk}-{secrets.token_hex(4)}@deleted.meldrama.invalid"
                u.full_name = ""
                u.phone = ""
                u.is_active = False
                u.email_verified_at = None
                u.set_unusable_password()
                u.save()
                u.social_accounts.all().delete()
                WatchProgress.objects.filter(user=u).delete()
                mode = "anonymized"
            else:
                u.delete()
                mode = "deleted"
        log_action(request, "user.delete", target_type="user", target_repr=email,
                   details={"id": user_id, "mode": mode})
        return Response({"deleted": True, "mode": mode})

    def _security_action(self, request, u, action):
        """Débloquer / verrouiller un compte, confirmer son email (mêmes actions que l'admin Django)."""
        protected = u.pk == request.user.pk or u.is_superuser or StaffMember.objects.filter(user=u).exists()
        if action == "unlock":
            lockout.unlock(u)
            log_action(request, "user.unlock", u)
        elif action == "lock":
            if protected:
                return Response({"detail": "Impossible de verrouiller votre compte ou celui d'un membre de l'équipe."}, status=403)
            reason = str(request.data.get("reason") or "").strip()[:150] or "Verrouillé depuis le tableau de bord"
            lockout.lock(u, reason)
            log_action(request, "user.lock", u, {"reason": reason})
        elif action == "confirm_email":
            if u.email_verified_at is None:
                u.email_verified_at = timezone.now()
                u.save(update_fields=["email_verified_at"])
                log_action(request, "user.confirm_email", u)
        else:
            return Response({"detail": "Action inconnue."}, status=400)
        u.refresh_from_db()
        return Response({"id": u.pk, "security": _security(u), "email_verified": u.email_verified_at is not None})


class UnverifiedPurgeView(AdminAPIView):
    """Supprime les inscriptions jamais confirmées (robots), plus vieilles que N heures, sans aucun paiement."""

    required_permission = "users.manage"
    sensitive_methods = ("POST",)

    def _queryset(self, hours):
        return User.objects.filter(
            email_verified_at__isnull=True, is_staff=False, is_superuser=False, staff_profile__isnull=True,
            date_joined__lt=timezone.now() - timedelta(hours=hours), transactions__isnull=True,
        )

    def _hours(self, request):
        try:
            return min(max(int(request.data.get("hours", request.query_params.get("hours", 1))), 1), 24 * 30)
        except (TypeError, ValueError):
            return 1

    def get(self, request):
        return Response({"count": self._queryset(self._hours(request)).count()})

    def post(self, request):
        hours = self._hours(request)
        ids = list(self._queryset(hours).values_list("pk", flat=True)[:5000])
        User.objects.filter(pk__in=ids).delete()
        log_action(request, "user.purge_unverified", target_type="users", target_repr=f"{len(ids)} compte(s)",
                   details={"count": len(ids), "older_than_hours": hours})
        return Response({"deleted": len(ids)})


# ======================================================================== Rôles
def _check_grantable(request, codes) -> str | None:
    """Anti-escalade : on ne peut donner que des permissions qu'on possède soi-même."""
    if request.user.is_superuser:
        return None
    mine = user_permissions(request.user)
    missing = set(codes) - set(mine)
    if missing:
        return "Vous ne pouvez pas attribuer des permissions que vous n'avez pas vous-même."
    return None


class RoleListView(AdminAPIView):
    required_permission = {"GET": "staff.manage", "POST": "roles.manage"}
    sensitive_methods = ("POST",)

    def get(self, request):
        roles = Role.objects.annotate(n=Count("members"))
        return Response([_role_dict(r, r.n) for r in roles])

    def post(self, request):
        name = str(request.data.get("name") or "").strip()[:60]
        if len(name) < 2:
            return Response({"name": ["Donnez un nom au rôle (2 caractères minimum)."]}, status=400)
        if Role.objects.filter(name__iexact=name).exists():
            return Response({"name": ["Un rôle porte déjà ce nom."]}, status=400)
        codes = clean_codes(request.data.get("permissions"))
        if not codes:
            return Response({"permissions": ["Choisissez au moins une permission."]}, status=400)
        if error := _check_grantable(request, codes):
            return Response({"detail": error}, status=403)
        role = Role.objects.create(
            name=name, description=str(request.data.get("description") or "")[:255], permissions=codes,
        )
        log_action(request, "role.create", role, {"permissions": codes})
        return Response(_role_dict(role, 0), status=201)


class RoleDetailView(AdminAPIView):
    required_permission = "roles.manage"
    sensitive_methods = ("PATCH",)

    def patch(self, request, pk):
        role = get_object_or_404(Role, pk=pk)
        if role.is_system and not request.user.is_superuser:
            return Response({"detail": "Seul un super administrateur peut modifier ce rôle système."}, status=403)
        member = staff_member(request.user)
        if member and member.role_id == role.pk and not request.user.is_superuser:
            return Response({"detail": "Vous ne pouvez pas modifier votre propre rôle."}, status=403)
        changes = {}
        if "name" in request.data:
            name = str(request.data.get("name") or "").strip()[:60]
            if len(name) < 2:
                return Response({"name": ["Donnez un nom au rôle (2 caractères minimum)."]}, status=400)
            if Role.objects.filter(name__iexact=name).exclude(pk=role.pk).exists():
                return Response({"name": ["Un rôle porte déjà ce nom."]}, status=400)
            changes["name"] = [role.name, name]
            role.name = name
        if "description" in request.data:
            role.description = str(request.data.get("description") or "")[:255]
        if "permissions" in request.data:
            codes = clean_codes(request.data.get("permissions"))
            if not codes:
                return Response({"permissions": ["Choisissez au moins une permission."]}, status=400)
            if error := _check_grantable(request, codes):
                return Response({"detail": error}, status=403)
            changes["permissions"] = [role.permissions, codes]
            role.permissions = codes
        role.save()
        log_action(request, "role.update", role, changes)
        return Response(_role_dict(role))

    def delete(self, request, pk):
        role = get_object_or_404(Role, pk=pk)
        if role.is_system:
            return Response({"detail": "Ce rôle système ne peut pas être supprimé."}, status=403)
        if role.members.exists():
            return Response({"detail": "Ce rôle est encore attribué : changez d'abord le rôle de ses membres."}, status=400)
        log_action(request, "role.delete", role)
        role.delete()
        return Response(status=204)


# ======================================================================== Équipe
def _member_dict(user, member):
    return {
        "user_id": user.pk,
        "email": user.email,
        "full_name": user.full_name,
        "is_superuser": user.is_superuser,
        "role": {"id": member.role.pk, "name": member.role.name} if member else None,
        "is_active": (member.is_active if member else True) and user.is_active,
        "added_at": _iso(member.created_at) if member else _iso(user.date_joined),
        "added_by": (member.created_by.email if member and member.created_by else ""),
        "last_login": _iso(user.last_login),
    }


def _random_password(length=14) -> str:
    alphabet = string.ascii_letters + string.digits + "@#%+=?!"
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.islower() for c in pwd) and any(c.isupper() for c in pwd) and any(c.isdigit() for c in pwd):
            return pwd


class StaffListView(AdminAPIView):
    required_permission = "staff.manage"
    sensitive_methods = ("POST",)

    def get(self, request):
        members = StaffMember.objects.select_related("user", "role", "created_by")
        rows = [_member_dict(m.user, m) for m in members]
        member_ids = {m.user_id for m in members}
        for su in User.objects.filter(is_superuser=True).exclude(pk__in=member_ids):
            rows.insert(0, _member_dict(su, None))
        return Response(rows)

    def post(self, request):
        email = str(request.data.get("email") or "").strip().lower()[:254]
        full_name = str(request.data.get("full_name") or "").strip()[:150]
        password = str(request.data.get("password") or "")
        role_id = request.data.get("role_id")
        try:
            validate_email(email)
        except DjangoValidationError:
            return Response({"email": ["Adresse email invalide."]}, status=400)
        role = Role.objects.filter(pk=role_id).first() if str(role_id or "").isdigit() else None
        if not role:
            return Response({"role_id": ["Choisissez un rôle."]}, status=400)
        if error := _check_grantable(request, role.permissions):
            return Response({"detail": error}, status=403)

        generated = ""
        with db_transaction.atomic():
            user = User.objects.select_for_update().filter(email=email).first()
            created = user is None
            if user:
                if user.is_superuser or StaffMember.objects.filter(user=user).exists():
                    return Response({"email": ["Cette personne fait déjà partie de l'équipe."]}, status=400)
                if not user.is_active:
                    return Response({"email": ["Ce compte est désactivé : réactivez-le d'abord."]}, status=400)
            else:
                if not password:
                    password = generated = _random_password()
                candidate = User(email=email, full_name=full_name)
                try:
                    validate_password(password, user=candidate)
                except DjangoValidationError as exc:
                    return Response({"password": list(exc.messages)}, status=400)
                user = User.objects.create_user(email=email, password=password, full_name=full_name,
                                                email_verified_at=timezone.now())  # créé par un administrateur
            member = StaffMember.objects.create(user=user, role=role, created_by=request.user)
        log_action(request, "staff.add", user, {"role": role.name, "new_account": created})
        data = _member_dict(user, member)
        data["created_account"] = created
        if generated:
            # Affiché une seule fois à l'administrateur, jamais enregistré en clair.
            data["temporary_password"] = generated
        return Response(data, status=201)


class StaffDetailView(AdminAPIView):
    required_permission = "staff.manage"
    sensitive_methods = ("PATCH",)

    def _get(self, request, user_id):
        member = get_object_or_404(StaffMember.objects.select_related("user", "role"), user_id=user_id)
        if member.user_id == request.user.pk:
            return None, Response({"detail": "Vous ne pouvez pas modifier votre propre accès."}, status=403)
        if member.user.is_superuser and not request.user.is_superuser:
            return None, Response({"detail": "Seul un super administrateur peut modifier ce compte."}, status=403)
        if not request.user.is_superuser and _check_grantable(request, member.role.permissions):
            return None, Response({"detail": "Ce membre a plus de droits que vous : action impossible."}, status=403)
        return member, None

    def patch(self, request, user_id):
        member, error = self._get(request, user_id)
        if error:
            return error
        changes = {}
        if "role_id" in request.data:
            role = Role.objects.filter(pk=request.data.get("role_id")).first() \
                if str(request.data.get("role_id") or "").isdigit() else None
            if not role:
                return Response({"role_id": ["Rôle introuvable."]}, status=400)
            if err := _check_grantable(request, role.permissions):
                return Response({"detail": err}, status=403)
            changes["role"] = [member.role.name, role.name]
            member.role = role
        if "is_active" in request.data:
            member.is_active = bool(request.data.get("is_active"))
            changes["is_active"] = member.is_active
        member.save()
        log_action(request, "staff.update", member.user, changes)
        return Response(_member_dict(member.user, member))

    def delete(self, request, user_id):
        member, error = self._get(request, user_id)
        if error:
            return error
        user = member.user
        log_action(request, "staff.remove", user, {"role": member.role.name})
        member.delete()
        return Response(status=204)


# ======================================================================== Journal
class AuditLogView(AdminAPIView):
    required_permission = "audit.view"

    def get(self, request):
        qs = AdminActionLog.objects.select_related("actor")
        params = request.query_params
        action = params.get("action")
        if action:
            qs = qs.filter(action__startswith=action[:40])
        search = (params.get("search") or "").strip()[:100]
        if search:
            cond = Q(actor__email__icontains=search) | Q(target_repr__icontains=search)
            if _looks_like_ip(search):
                cond |= Q(ip_address__startswith=search)
            qs = qs.filter(cond)
        if params.get("days") or params.get("start"):
            period = stats.parse_period(params)
            qs = qs.filter(created_at__gte=period.start_dt, created_at__lt=period.end_dt)
        return self.paginate(request, qs, lambda a: {
            "id": a.pk, "created_at": _iso(a.created_at), "action": a.action,
            "actor": a.actor.email if a.actor else "—", "target_type": a.target_type,
            "target": a.target_repr, "details": a.details, "ip": a.ip_address,
        })


def _csv_amount(value, currency):
    """Montant lisible dans Excel : dollars (carte) avec virgule décimale, francs en entiers."""
    if value is None:
        return ""
    if currency == "USD":
        return f"{value / 100:.2f}".replace(".", ",")
    return value


def _looks_like_ip(value: str) -> bool:
    return all(c.isdigit() or c in ".:abcdefABCDEF" for c in value) and any(c in ".:" for c in value)


# ======================================================================== Notifications
class NotificationsView(AdminAPIView):
    """GET : notifications du membre (selon ses permissions).
    POST {"id": "..."} : une notification lue ; POST sans id : tout marquer comme lu."""

    required_permission = None

    def get(self, request):
        return Response(notifications.payload(request.user, user_permissions(request.user)))

    def post(self, request):
        item_id = request.data.get("id") if hasattr(request.data, "get") else None
        if item_id:
            notifications.mark_read(request.user, item_id)
        else:
            notifications.mark_seen(request.user)
        return Response(notifications.payload(request.user, user_permissions(request.user)))
