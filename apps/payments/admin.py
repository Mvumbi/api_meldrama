import csv
from datetime import timedelta

from django.contrib import admin, messages
from django.db.models import Count, F, IntegerField, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.http import HttpResponse
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.html import format_html

from .models import (
    Country,
    Operator,
    ProviderCall,
    RevenueReport,
    Transaction,
    TransactionEvent,
    WebhookEvent,
)
from .services import refresh_from_provider

STATUS_COLORS = {
    "completed": "#1a7f37",
    "pending": "#9a6700",
    "processing": "#9a6700",
    "failed": "#cf222e",
    "cancelled": "#6e7781",
    "expired": "#6e7781",
    "refunded": "#8250df",
}


class ReadOnlyAdminMixin:
    """Les traces ne se modifient pas et ne se suppriment pas depuis l'admin."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ------------------------------------------------------------------ Pays et opérateurs


def logo_preview(obj, size=34):
    if obj.logo:
        return format_html(
            '<img src="{}" style="height:{}px;width:{}px;object-fit:contain;border-radius:8px;background:#fff" alt="">',
            obj.logo.url, size, size,
        )
    initials = "".join(w[0] for w in obj.name.split()[:2]).upper()
    return format_html(
        '<span style="display:inline-flex;align-items:center;justify-content:center;height:{}px;width:{}px;'
        'border-radius:8px;background:{};color:#fff;font-weight:700;font-size:12px">{}</span>',
        size, size, obj.color, initials,
    )


class OperatorInline(admin.TabularInline):
    model = Operator
    extra = 0
    fields = ["preview", "name", "code", "gateway", "provider_code", "prefixes", "logo", "color", "is_active", "order"]
    readonly_fields = ["preview"]

    @admin.display(description="logo")
    def preview(self, obj):
        return logo_preview(obj) if obj.pk else "—"


@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = [
        "flag_name", "dial_code", "currency", "mobile_money_enabled", "mobile_money_gateway",
        "card_enabled", "operators_count", "is_active", "order",
    ]
    list_editable = ["mobile_money_enabled", "card_enabled", "is_active", "order"]
    list_filter = ["is_active", "mobile_money_enabled", "card_enabled", "mobile_money_gateway"]
    search_fields = ["name", "code", "dial_code"]
    inlines = [OperatorInline]

    @admin.display(description="pays", ordering="name")
    def flag_name(self, obj):
        return f"{obj.flag} {obj.name} ({obj.code})"

    @admin.display(description="opérateurs")
    def operators_count(self, obj):
        return obj.operators.filter(is_active=True).count()


@admin.register(Operator)
class OperatorAdmin(admin.ModelAdmin):
    list_display = ["preview", "name", "country", "code", "gateway", "provider_code", "prefixes", "is_active"]
    list_display_links = ["preview", "name"]
    list_filter = ["country", "is_active"]
    search_fields = ["name", "code", "provider_code", "country__name"]

    @admin.display(description="logo")
    def preview(self, obj):
        return logo_preview(obj)


# ------------------------------------------------------------------ Transactions et traces


class TransactionEventInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = TransactionEvent
    extra = 0
    fields = ["created_at", "type", "message", "data"]
    readonly_fields = fields
    can_delete = False


class ProviderCallInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = ProviderCall
    extra = 0
    fields = ["created_at", "method", "endpoint", "status_code", "success", "duration_ms", "error"]
    readonly_fields = fields
    can_delete = False
    show_change_link = True


class WebhookInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = WebhookEvent
    extra = 0
    fields = ["received_at", "event_type", "status", "environment", "error"]
    readonly_fields = fields
    can_delete = False
    show_change_link = True


@admin.register(Transaction)
class TransactionAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = [
        "created_at", "user", "plan", "amount_display", "fees", "net_amount", "method", "operator",
        "country_code", "series", "status_badge", "environment", "reference",
    ]
    list_filter = ["status", "method", "environment", "plan", "country", "operator", "gateway", "created_at"]
    search_fields = ["reference", "public_id", "user__email", "phone", "series__title", "client_reference"]
    date_hierarchy = "created_at"
    list_select_related = ["user", "plan", "operator", "series"]
    inlines = [TransactionEventInline, ProviderCallInline, WebhookInline]
    actions = ["export_csv", "recheck"]
    list_per_page = 50

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in Transaction._meta.fields]

    @admin.display(description="montant", ordering="amount")
    def amount_display(self, obj):
        if obj.currency == "USD":
            return f"{obj.amount / 100:.2f} USD".replace(".", ",")
        return f"{obj.amount:,} {obj.currency}".replace(",", " ")

    @admin.display(description="statut", ordering="status")
    def status_badge(self, obj):
        return format_html(
            '<b style="color:{}">{}</b>', STATUS_COLORS.get(obj.status, "#333"), obj.get_status_display()
        )

    @admin.action(description="Exporter en CSV")
    def export_csv(self, request, queryset):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="transactions-{timezone.now():%Y%m%d-%H%M}.csv"'
        response.write("﻿")
        writer = csv.writer(response, delimiter=";")
        writer.writerow([
            "date", "référence", "utilisateur", "offre", "montant", "frais", "net", "devise", "moyen",
            "opérateur", "pays", "série", "statut", "environnement", "payée le",
        ])
        for tx in queryset.select_related("user", "plan", "operator", "series"):
            writer.writerow([
                timezone.localtime(tx.created_at).strftime("%d/%m/%Y %H:%M"), tx.reference, tx.user.email,
                tx.plan.name, tx.amount, tx.fees or "", tx.net_amount or "", tx.currency, tx.get_method_display(),
                tx.operator.name if tx.operator else "", tx.country_code, tx.series.title if tx.series else "",
                tx.get_status_display(), tx.environment,
                timezone.localtime(tx.completed_at).strftime("%d/%m/%Y %H:%M") if tx.completed_at else "",
            ])
        return response

    @admin.action(description="Revérifier auprès du prestataire (Chariow, MaishaPay)")
    def recheck(self, request, queryset):
        done = 0
        for tx in queryset.filter(status__in=Transaction.OPEN_STATUSES)[:50]:
            refresh_from_provider(tx, min_interval_seconds=0, source="admin")
            done += 1
        self.message_user(request, f"{done} transaction(s) revérifiée(s).", messages.SUCCESS)


@admin.register(WebhookEvent)
class WebhookEventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ["received_at", "event_type", "status", "signature_valid", "environment", "reference", "transaction", "ip_address"]
    list_filter = ["status", "signature_valid", "event_type", "environment"]
    search_fields = ["reference", "event_id", "ip_address"]
    date_hierarchy = "received_at"
    readonly_fields = [f.name for f in WebhookEvent._meta.fields]


@admin.register(ProviderCall)
class ProviderCallAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ["created_at", "method", "endpoint", "status_code", "success", "duration_ms", "transaction"]
    list_filter = ["success", "method", "status_code"]
    search_fields = ["endpoint", "transaction__reference"]
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in ProviderCall._meta.fields]


# ------------------------------------------------------------------ Tableau des revenus

PERIODS = [("1", "Aujourd'hui"), ("7", "7 jours"), ("30", "30 jours"), ("90", "90 jours"), ("365", "12 mois"), ("all", "Tout")]
ENVIRONMENTS = [("all", "Tous"), ("live", "Production"), ("sandbox", "Test (sandbox)")]


def _money(qs):
    agg = qs.aggregate(
        t_revenue=Coalesce(Sum("amount"), Value(0), output_field=IntegerField()),
        t_fees=Coalesce(Sum("fees"), Value(0), output_field=IntegerField()),
        t_net=Coalesce(
            Sum(Coalesce(F("net_amount"), F("amount") - Coalesce(F("fees"), Value(0)))),
            Value(0),
            output_field=IntegerField(),
        ),
        t_count=Count("id"),
        t_subscribers=Count("user", distinct=True),
    )
    return {key[2:]: value for key, value in agg.items()}


def _breakdown(qs, field, label_field=None, empty="—"):
    rows = (
        qs.values(field, *( [label_field] if label_field else []))
        .annotate(r_revenue=Sum("amount"), r_count=Count("id"), r_net=Sum(Coalesce(F("net_amount"), F("amount"))))
        .order_by("-r_revenue")
    )
    total = sum(r["r_revenue"] or 0 for r in rows) or 1
    return [
        {
            "label": (r.get(label_field) if label_field else r[field]) or empty,
            "revenue": r["r_revenue"] or 0,
            "net": r["r_net"] or 0,
            "count": r["r_count"],
            "share": round(100 * (r["r_revenue"] or 0) / total),
        }
        for r in rows
    ]


@admin.register(RevenueReport)
class RevenueReportAdmin(admin.ModelAdmin):
    """Revenus des abonnements : par période, offre, série, pays, opérateur et passerelle."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_staff and (
            request.user.is_superuser or request.user.has_perm("payments.view_transaction")
        )

    def changelist_view(self, request, extra_context=None):
        period = request.GET.get("period", "30")
        env = request.GET.get("env", "all")
        now = timezone.now()
        base = Transaction.objects.all()
        if env in ("live", "sandbox"):
            base = base.filter(environment=env)
        attempts = base
        paid = base.filter(status=Transaction.STATUS_COMPLETED)
        if period != "all":
            days = int(period) if period.isdigit() else 30
            start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
            paid = paid.filter(completed_at__gte=start)
            attempts = attempts.filter(created_at__gte=start)

        totals = _money(paid)
        attempts_count = attempts.count()
        totals["conversion"] = round(100 * totals["count"] / attempts_count) if attempts_count else 0
        totals["attempts"] = attempts_count
        totals["average"] = round(totals["revenue"] / totals["count"]) if totals["count"] else 0

        day_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
        paid_all = base.filter(status=Transaction.STATUS_COMPLETED)
        quick = [
            ("Aujourd'hui", _money(paid_all.filter(completed_at__gte=day_start))["revenue"]),
            ("7 jours", _money(paid_all.filter(completed_at__gte=day_start - timedelta(days=6)))["revenue"]),
            ("30 jours", _money(paid_all.filter(completed_at__gte=day_start - timedelta(days=29)))["revenue"]),
            ("Depuis le début", _money(paid_all)["revenue"]),
        ]

        daily = list(
            paid_all.filter(completed_at__gte=day_start - timedelta(days=29))
            .annotate(day=TruncDate("completed_at"))
            .values("day")
            .annotate(d_revenue=Sum("amount"), d_count=Count("id"))
            .order_by("day")
        )
        daily = [{"day": d["day"], "revenue": d["d_revenue"], "count": d["d_count"]} for d in daily]
        peak = max((d["revenue"] for d in daily), default=0) or 1
        for d in daily:
            d["height"] = max(4, round(100 * d["revenue"] / peak))

        refunded = _money(base.filter(status=Transaction.STATUS_REFUNDED))
        status_counts = dict(attempts.values_list("status").annotate(n=Count("id")))

        context = {
            **self.admin_site.each_context(request),
            "title": "Revenus des abonnements",
            "opts": self.model._meta,
            "period": period,
            "env": env,
            "periods": PERIODS,
            "environments": ENVIRONMENTS,
            "totals": totals,
            "quick": quick,
            "daily": daily,
            "refunded": refunded,
            "status_counts": [
                (label, status_counts.get(code, 0), STATUS_COLORS.get(code, "#333"))
                for code, label in Transaction.STATUS_CHOICES
            ],
            "by_plan": _breakdown(paid, "plan__name"),
            "by_series": _breakdown(paid, "series__title", empty="Premium (sans série)"),
            "by_country": _breakdown(paid, "country__name", empty="Autre pays / carte"),
            "by_operator": _breakdown(paid, "operator__name", empty="Carte bancaire"),
            "by_gateway": _breakdown(paid, "gateway"),
            "currency": "XAF",
        }
        return TemplateResponse(request, "admin/payments/revenue_report.html", context)
