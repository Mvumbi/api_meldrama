"""Exports PDF des pages Utilisateurs, Abonnements et Tarifs du tableau de bord."""

from django.db.models import OuterRef, Subquery
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.response import Response

from apps.payments.models import Transaction
from apps.subscriptions.models import Subscription

from . import stats
from .access import log_action
from .list_reports import AMBER, BLUE, GOLD, GREEN, RED, Cell, Column, ListReport, TableSpec, build_list_pdf
from .manage_views import subscriptions_queryset
from .pricing_views import pricing_payload
from .reports import money
from .views import USER_FILTER_LABELS, AdminAPIView, _last_seen, users_queryset

MAX_ROWS = 3000


def _n(value):
    return f"{int(value or 0):,}".replace(",", " ")


def _date(dt, fmt="%d/%m/%Y"):
    return timezone.localtime(dt).strftime(fmt) if dt else "—"


def _author(request):
    return request.user.full_name or request.user.email


def _pdf_response(request, pdf, filename, action, label, details=None):
    log_action(request, action, target_type="report", target_repr=label, details=details or {})
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    return response


def _unavailable():
    return Response({"detail": "Export PDF indisponible : installez le paquet « reportlab » sur le serveur."}, status=503)


def _users_filters_label(params):
    parts = []
    if params.get("filter") in USER_FILTER_LABELS:
        parts.append(USER_FILTER_LABELS[params["filter"]])
    if params.get("country"):
        parts.append(f"pays {params['country'].upper()[:2]}")
    if params.get("joined_days") or params.get("joined_start"):
        period = stats.parse_period({"days": params.get("joined_days"), "start": params.get("joined_start"),
                                     "end": params.get("joined_end")})
        parts.append(f"inscrits du {period.start:%d/%m/%Y} au {period.end:%d/%m/%Y}")
    if params.get("search"):
        parts.append(f"recherche « {params['search'][:40]} »")
    return ", ".join(parts) or "aucun"


class UserExportPDFView(AdminAPIView):
    required_permission = ["users.view", "reports.export"]

    def get(self, request):
        params = request.query_params
        users = list(users_queryset(params)[: MAX_ROWS + 1])
        truncated = len(users) > MAX_ROWS
        users = users[:MAX_ROWS]
        subscribed = sum(1 for u in users if getattr(u, "is_subscribed", False))
        buyers = sum(1 for u in users if getattr(u, "purchases", 0))
        verified = sum(1 for u in users if u.email_verified_at)

        rows = []
        for u in users:
            if not u.is_active:
                state = Cell("Désactivé", color=RED, bold=True)
            elif u.locked_at:
                state = Cell("Bloqué", color=RED, bold=True)
            elif not u.email_verified_at:
                state = Cell("Email à confirmer", color=AMBER, bold=True)
            else:
                state = Cell("Actif", color=GREEN, bold=True)
            place = ", ".join(x for x in (getattr(u, "last_city", ""), getattr(u, "last_country", "")) if x)
            rows.append([
                Cell(u.full_name or u.email.split("@")[0], sub=u.email, bold=True),
                stats.mask_phone(u.phone) or "—",
                place or "—",
                Cell("VIP", color=GOLD, bold=True) if getattr(u, "is_subscribed", False) else Cell("Gratuit", color="#6B6F7B"),
                _n(getattr(u, "purchases", 0)),
                _date(u.date_joined),
                _date(_last_seen(u), "%d/%m/%Y %H:%M"),
                state,
            ])

        report = ListReport(
            title="Liste des utilisateurs",
            doc_prefix="USR",
            subtitle="Comptes clients et équipe enregistrés sur MelDrama, avec les filtres de la page Utilisateurs.",
            meta=[("Généré par", _author(request)), ("Filtres appliqués", _users_filters_label(params)),
                  ("Utilisateurs inclus", _n(len(users)) + (" (limite atteinte)" if truncated else ""))],
            kpis=[("Utilisateurs", _n(len(users)), None), ("Abonnés VIP", _n(subscribed), GOLD),
                  ("Acheteurs", _n(buyers), GREEN), ("Emails confirmés", _n(verified), BLUE)],
            tables=[TableSpec(
                heading="Détail des comptes",
                columns=[Column("Utilisateur", 2.6), Column("Téléphone", 1.2), Column("Dernier lieu", 1.4),
                         Column("Statut", 0.8, "center"), Column("Achats", 0.7, "right"),
                         Column("Inscrit le", 0.9), Column("Dernière activité", 1.2), Column("Compte", 1.1)],
                rows=rows,
                empty="Aucun utilisateur pour ces filtres.",
                note="Les numéros de téléphone sont masqués partiellement pour protéger les données des clients.",
            )],
            notes=[f"Le document est limité aux {_n(MAX_ROWS)} premiers comptes : ajoutez des filtres pour le reste."]
            if truncated else [],
            landscape=True,
        )
        try:
            pdf = build_list_pdf(report)
        except ImportError:
            return _unavailable()
        return _pdf_response(request, pdf, f"meldrama-utilisateurs-{timezone.localdate():%Y%m%d}.pdf",
                             "report.pdf", "utilisateurs", {"filters": _users_filters_label(params)})


SUB_STATES = {"active": ("En cours", GREEN), "upcoming": ("À venir", BLUE), "ended": ("Terminé", "#6B6F7B")}


class SubscriptionExportPDFView(AdminAPIView):
    required_permission = ["users.view", "reports.export"]

    def get(self, request):
        params = request.query_params
        now = timezone.now()
        qs = subscriptions_queryset(params, now).annotate(
            paid_currency=Subquery(Transaction.objects.filter(subscription=OuterRef("pk")).values("currency")[:1]),
        )
        subs = list(qs[: MAX_ROWS + 1])
        truncated = len(subs) > MAX_ROWS
        subs = subs[:MAX_ROWS]

        rows, active, offered = [], 0, 0
        for s in subs:
            state = "active" if s.start_at <= now < s.end_at else ("upcoming" if s.start_at > now else "ended")
            active += state == "active"
            offered += s.source == Subscription.SOURCE_ADMIN
            label, color = SUB_STATES[state]
            if s.source == Subscription.SOURCE_ADMIN:
                amount = Cell("Offert", color=BLUE, bold=True)
            elif s.paid_currency:
                amount = Cell(money(s.amount_paid, s.paid_currency), bold=True)
            else:
                amount = "—"
            rows.append([
                Cell(s.user.full_name or s.user.email.split("@")[0], sub=s.user.email, bold=True),
                Cell(s.plan.name, bold=True),
                _date(s.start_at, "%d/%m/%Y %H:%M"),
                _date(s.end_at, "%d/%m/%Y %H:%M"),
                s.get_source_display(),
                amount,
                Cell(label, color=color, bold=True),
            ])

        filters = []
        if params.get("state") in ("active", "ended"):
            filters.append("en cours" if params["state"] == "active" else "terminés")
        if params.get("source") in dict(Subscription.SOURCE_CHOICES):
            filters.append(dict(Subscription.SOURCE_CHOICES)[params["source"]].lower())
        if params.get("started_days"):
            started = stats.parse_period({"days": params.get("started_days")})
            filters.append(f"commencés du {started.start:%d/%m/%Y} au {started.end:%d/%m/%Y}")
        if params.get("search"):
            filters.append(f"recherche « {params['search'][:40]} »")
        filters_label = ", ".join(filters) or "aucun"

        report = ListReport(
            title="Liste des abonnements",
            doc_prefix="ABO",
            subtitle="Accès Premium accordés par paiement ou offerts par l'administration.",
            meta=[("Généré par", _author(request)), ("Filtres appliqués", filters_label),
                  ("Abonnements inclus", _n(len(subs)) + (" (limite atteinte)" if truncated else ""))],
            kpis=[("Abonnements", _n(len(subs)), None), ("En cours", _n(active), GREEN),
                  ("Payés", _n(len(subs) - offered), GOLD), ("Offerts", _n(offered), BLUE),
                  ("Abonnés actifs (total)", _n(Subscription.objects.active(now).values("user").distinct().count()), RED)],
            tables=[TableSpec(
                heading="Détail des abonnements",
                columns=[Column("Client", 2.6), Column("Offre", 1.1), Column("Début", 1.2), Column("Fin", 1.2),
                         Column("Origine", 1.5), Column("Montant", 1.1, "right"), Column("État", 0.9, "center")],
                rows=rows,
                empty="Aucun abonnement pour ces filtres.",
                note="Montant : prix payé dans la devise du paiement (dollars pour la carte, devise de la boutique pour Chariow).",
            )],
            notes=[f"Le document est limité aux {_n(MAX_ROWS)} abonnements les plus récents."] if truncated else [],
            landscape=True,
        )
        try:
            pdf = build_list_pdf(report)
        except ImportError:
            return _unavailable()
        return _pdf_response(request, pdf, f"meldrama-abonnements-{timezone.localdate():%Y%m%d}.pdf",
                             "report.pdf", "abonnements", {"filters": filters_label})


def _fmt_number(value, decimals=0):
    text = f"{value:,.{decimals}f}".replace(",", " ")
    return text.replace(".", ",") if decimals else text


class PricingExportPDFView(AdminAPIView):
    required_permission = ["pricing.manage", "reports.export"]

    def get(self, request):
        data = pricing_payload()
        plans = sorted(data["plans"], key=lambda p: p["duration_days"])
        rows = []
        for p in plans:
            per_day = p["price_usd"] / p["duration_days"] if p["duration_days"] else 0
            rows.append([
                Cell(p["name"], sub=p["code"], bold=True),
                f"{_n(p['duration_days'])} jour{'s' if p['duration_days'] > 1 else ''}",
                Cell(f"{_fmt_number(p['price_usd'], 2)} $", bold=True),
                Cell(f"{_n(p['price_local'])} F CFA", bold=True),
                Cell(f"{_n(p['price_cdf'])} FC", bold=True),
                f"{_fmt_number(per_day, 3)} $",
                Cell("Active", color=GREEN, bold=True) if p["is_active"] else Cell("Masquée", color="#6B6F7B", bold=True),
            ])
        updated = data.get("updated_at")
        updated_label = "—"
        if updated:
            from django.utils.dateparse import parse_datetime

            dt = parse_datetime(updated)
            updated_label = _date(dt, "%d/%m/%Y à %H:%M") if dt else "—"

        report = ListReport(
            title="Grille tarifaire",
            doc_prefix="TAR",
            subtitle="Prix des offres MelDrama en dollars, convertis en francs CFA et en francs congolais.",
            meta=[("Généré par", _author(request)), ("Taux mis à jour le", updated_label)],
            kpis=[
                ("1 $ en franc CFA", f"{_fmt_number(data['usd_rate'], 2)} F", GOLD),
                ("1 $ en franc congolais", f"{_fmt_number(data['cdf_rate'], 2)} FC", BLUE),
                ("Prix minimum", f"{_fmt_number(data['minimum_usd'], 2)} $", RED),
                ("Offres actives", _n(sum(1 for p in plans if p["is_active"])), GREEN),
            ],
            tables=[
                TableSpec(
                    heading="Offres et prix",
                    columns=[Column("Offre", 1.6), Column("Durée", 0.9), Column("Prix (USD)", 1.0, "right"),
                             Column("F CFA (XAF / XOF)", 1.3, "right"), Column("Franc congolais", 1.2, "right"),
                             Column("Prix par jour", 1.0, "right"), Column("État", 0.8, "center")],
                    rows=rows,
                    empty="Aucune offre.",
                ),
                TableSpec(
                    heading="Règles de conversion",
                    columns=[Column("Devise", 1.6), Column("Taux pour 1 $", 1.2, "right"), Column("Arrondi", 1.2, "right")],
                    rows=[
                        [Cell("Franc CFA (XAF, XOF)", bold=True), f"{_fmt_number(data['usd_rate'], 2)} F",
                         f"au {_n(data['rounding_step'])} F le plus proche"],
                        [Cell("Franc congolais (CDF)", bold=True), f"{_fmt_number(data['cdf_rate'], 2)} FC",
                         f"au {_n(data['cdf_rounding_step'])} FC le plus proche"],
                    ],
                    note="Les prix locaux sont recalculés automatiquement à partir du prix en dollars, du taux et de l'arrondi.",
                ),
            ],
        )
        try:
            pdf = build_list_pdf(report)
        except ImportError:
            return _unavailable()
        return _pdf_response(request, pdf, f"meldrama-tarifs-{timezone.localdate():%Y%m%d}.pdf", "report.pdf", "tarifs")
