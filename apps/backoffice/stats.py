"""Calcul des statistiques du tableau de bord (chiffres clés, courbes, classements)."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, Count, DateField, F, Q, Sum, When
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone

from apps.catalog.models import Episode, EpisodeView, Series
from apps.payments.models import Transaction, major_amount
from apps.subscriptions.models import Subscription

from .models import Visit

User = get_user_model()

MAX_RANGE_DAYS = 731
ALLOWED_DAYS = {1, 7, 30, 90, 365}


class Period:
    """Période d'analyse [start, end] (dates locales incluses)."""

    def __init__(self, start: date, end: date):
        self.start = start
        self.end = end
        tz = timezone.get_current_timezone()
        self.start_dt = timezone.make_aware(datetime.combine(start, time.min), tz)
        self.end_dt = timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min), tz)

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def monthly(self) -> bool:
        """Au-delà de 4 mois, les courbes sont regroupées par mois (plus lisibles)."""
        return self.days > 120

    def previous(self) -> "Period":
        span = timedelta(days=self.days)
        return Period(self.start - span, self.end - span)

    def as_dict(self):
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "days": self.days,
                "granularity": "month" if self.monthly else "day"}

    def buckets(self) -> list[date]:
        if self.monthly:
            out, cur = [], self.start.replace(day=1)
            while cur <= self.end:
                out.append(cur)
                cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
            return out
        return [self.start + timedelta(days=i) for i in range(self.days)]


def parse_period(params) -> Period:
    """Lit ?days=7|30|90|365 ou ?start=AAAA-MM-JJ&end=AAAA-MM-JJ (30 derniers jours par défaut)."""
    today = timezone.localdate()
    start_raw, end_raw = params.get("start"), params.get("end")
    if start_raw and end_raw:
        try:
            start, end = date.fromisoformat(start_raw), date.fromisoformat(end_raw)
        except ValueError:
            start = end = None
        if start and end and start <= end <= today + timedelta(days=1) and (end - start).days < MAX_RANGE_DAYS:
            return Period(start, end)
    try:
        days = int(params.get("days", 30))
    except (TypeError, ValueError):
        days = 30
    if days not in ALLOWED_DAYS:
        days = 30
    return Period(today - timedelta(days=days - 1), today)


def _bucket_key(value, monthly: bool) -> date:
    if isinstance(value, datetime):
        value = timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    return value.replace(day=1) if monthly else value


def _series_from(rows, period: Period, key="bucket", value="total"):
    data = defaultdict(int)
    for row in rows:
        if row[key] is None:
            continue
        data[_bucket_key(row[key], period.monthly)] += row[value] or 0
    return [{"date": b.isoformat(), "value": data.get(b, 0)} for b in period.buckets()]


def _trunc(field, period: Period):
    tz = timezone.get_current_timezone()
    return TruncMonth(field, tzinfo=tz) if period.monthly else TruncDate(field, tzinfo=tz)


def _visit_trunc(period: Period):
    # Le champ « day » est déjà une date : regroupement direct par jour, ou par mois.
    return TruncMonth("day", output_field=DateField()) if period.monthly else F("day")


def completed_in(period: Period):
    return Transaction.objects.filter(
        status=Transaction.STATUS_COMPLETED, completed_at__gte=period.start_dt, completed_at__lt=period.end_dt,
    )


def revenue_by_currency(qs):
    rows = qs.values("currency").annotate(
        amount=Sum("amount"), fees=Sum("fees"), net=Sum("net_amount"), count=Count("id"),
    ).order_by("-amount")
    return [
        {"currency": r["currency"], "amount": major_amount(r["amount"] or 0, r["currency"]),
         "fees": major_amount(r["fees"] or 0, r["currency"]),
         "net": major_amount(r["net"] or 0, r["currency"]), "count": r["count"]}
        for r in rows
    ]


# Encaissements séparés par canal : chaque devise n'est comptée qu'avec son moyen de paiement.
#  - Mobile Money (Reeserva) : francs CFA (XAF, XOF) et franc congolais (CDF) ;
#  - Carte bancaire (MaishaPay) : dollars (USD).
CHANNELS = [
    {"key": "mobile_money", "label": "Mobile Money", "provider": "Reeserva", "method": Transaction.METHOD_MOBILE_MONEY,
     "currencies": ["XAF", "XOF", "CDF"]},
    {"key": "card", "label": "Carte bancaire", "provider": "MaishaPay", "method": Transaction.METHOD_CARD,
     "currencies": ["USD"]},
    # Mobile Money par la page Chariow : montant réellement payé, dans la devise de la boutique Chariow.
    {"key": "partner", "label": "Mobile Money · Chariow", "provider": "Chariow", "method": Transaction.METHOD_PARTNER,
     "currencies": [settings.CHARIOW_CURRENCY or "USD"]},
]
CHANNEL_CURRENCIES = sorted({c for ch in CHANNELS for c in ch["currencies"]})


def channel_filter(qs):
    """Ne garde que les couples (moyen, devise) autorisés : MM en XAF/XOF/CDF, carte en USD."""
    q = Q()
    for ch in CHANNELS:
        q |= Q(method=ch["method"], currency__in=ch["currencies"])
    return qs.filter(q)


# Montant encaissé : prix de l'offre, sauf Chariow où l'on compte ce que le client a réellement payé
# (prix de la boutique Chariow, promotions comprises).
def _paid_expr():
    return Case(
        When(method=Transaction.METHOD_PARTNER, amount_received__isnull=False, then=F("amount_received")),
        default=F("amount"),
    )


def revenue_channels(qs):
    """Montants encaissés par canal puis par devise (toutes les devises du canal, même à zéro)."""
    rows = {
        (r["method"], r["currency"]): r
        for r in channel_filter(qs).values("method", "currency").annotate(
            amount=Sum(_paid_expr()), fees=Sum("fees"), net=Sum("net_amount"), count=Count("id"),
        )
    }
    result = []
    for ch in CHANNELS:
        currencies = []
        for cur in ch["currencies"]:
            r = rows.get((ch["method"], cur), {})
            amount, fees, net = r.get("amount") or 0, r.get("fees") or 0, r.get("net") or 0
            currencies.append({
                "currency": cur, "count": r.get("count") or 0,
                "amount": major_amount(amount, cur), "fees": major_amount(fees, cur),
                # Net connu après confirmation du prestataire ; sinon brut moins frais.
                "net": major_amount(net or max(0, amount - fees), cur),
            })
        result.append({
            "key": ch["key"], "label": ch["label"], "provider": ch["provider"],
            "count": sum(c["count"] for c in currencies), "currencies": currencies,
        })
    return result


def provider_totals():
    """Totaux depuis le début, par prestataire : Chariow (devise de la boutique) et MaishaPay (dollars)."""
    done = Transaction.objects.filter(status=Transaction.STATUS_COMPLETED)
    totals = []
    for key, label, method, currency in (
        ("partner", "Chariow", Transaction.METHOD_PARTNER, settings.CHARIOW_CURRENCY or "USD"),
        ("card", "MaishaPay", Transaction.METHOD_CARD, "USD"),
    ):
        r = done.filter(method=method, currency=currency).aggregate(
            amount=Sum(_paid_expr()), fees=Sum("fees"), net=Sum("net_amount"), count=Count("id"),
        )
        amount, fees, net = r["amount"] or 0, r["fees"] or 0, r["net"] or 0
        totals.append({
            "key": key, "label": label, "currency": currency, "count": r["count"] or 0,
            "amount": major_amount(amount, currency), "fees": major_amount(fees, currency),
            "net": major_amount(net or max(0, amount - fees), currency),
        })
    return totals


def confirmed_users():
    return User.objects.filter(Q(email_verified_at__isnull=False) | Q(is_staff=True) | Q(is_superuser=True))


def unique_visitors(period: Period) -> int:
    return Visit.objects.filter(day__gte=period.start, day__lte=period.end).values("visitor").distinct().count()


def _counts(period: Period):
    # Inscrits = comptes confirmés par email (les robots qui ne confirment jamais ne comptent pas).
    users_new = confirmed_users().filter(date_joined__gte=period.start_dt, date_joined__lt=period.end_dt).count()
    sales = completed_in(period).count()
    visits = Visit.objects.filter(day__gte=period.start, day__lte=period.end)
    return {
        "users_new": users_new,
        "sales": sales,
        "visitors": visits.values("visitor").distinct().count(),
        "pageviews": visits.aggregate(t=Sum("pageviews"))["t"] or 0,
        "views": EpisodeView.objects.filter(created_at__gte=period.start_dt, created_at__lt=period.end_dt).count(),
    }


def overview(period: Period) -> dict:
    now = timezone.now()
    current = _counts(period)
    previous = _counts(period.previous())

    tx_period = Transaction.objects.filter(created_at__gte=period.start_dt, created_at__lt=period.end_dt)
    finished = tx_period.filter(status__in=[
        Transaction.STATUS_COMPLETED, Transaction.STATUS_FAILED, Transaction.STATUS_CANCELLED, Transaction.STATUS_EXPIRED,
    ])
    finished_count = finished.count()
    success_rate = round(100 * finished.filter(status=Transaction.STATUS_COMPLETED).count() / finished_count, 1) \
        if finished_count else None

    revenue = revenue_by_currency(channel_filter(completed_in(period)))
    main_currency = revenue[0]["currency"] if revenue else "XAF"
    channels = revenue_channels(completed_in(period))

    signups = _series_from(
        confirmed_users().filter(date_joined__gte=period.start_dt, date_joined__lt=period.end_dt)
        .annotate(bucket=_trunc("date_joined", period)).values("bucket").annotate(total=Count("id")),
        period,
    )
    completed = completed_in(period).annotate(bucket=_trunc("completed_at", period)).values("bucket")
    sales_series = _series_from(completed.annotate(total=Count("id")), period)
    revenue_series = _series_from(
        completed.filter(currency=main_currency).annotate(total=Sum("amount")), period,
    )
    for point in revenue_series:  # dollars enregistrés en centimes
        point["value"] = major_amount(point["value"], main_currency)
    # Une courbe par devise autorisée (le tableau de bord affiche la devise choisie).
    # Une devise peut venir de deux canaux (CDF : Reeserva et Chariow) : leurs montants s'additionnent.
    revenue_by_cur = {}
    for cur in CHANNEL_CURRENCIES:
        q = Q()
        for ch in CHANNELS:
            if cur in ch["currencies"]:
                q |= Q(method=ch["method"])
        pts = _series_from(completed.filter(q, currency=cur).annotate(total=Sum(_paid_expr())), period)
        for point in pts:
            point["value"] = major_amount(point["value"], cur)
        revenue_by_cur[cur] = pts
    visitors_series = _series_from(
        Visit.objects.filter(day__gte=period.start, day__lte=period.end)
        .annotate(bucket=_visit_trunc(period)).values("bucket").annotate(total=Count("visitor", distinct=True)),
        period,
    )

    return {
        "period": period.as_dict(),
        "kpis": {
            "users_total": User.objects.count(),
            "users_new": current["users_new"],
            "users_new_prev": previous["users_new"],
            "subscribers_active": Subscription.objects.active(now).values("user").distinct().count(),
            "sales": current["sales"],
            "sales_prev": previous["sales"],
            "revenue": revenue,
            "main_currency": main_currency,
            "channels": channels,
            # Totaux depuis le début (toutes périodes) : Chariow et MaishaPay.
            "provider_totals": provider_totals(),
            "success_rate": success_rate,
            "visitors": current["visitors"],
            "visitors_prev": previous["visitors"],
            "pageviews": current["pageviews"],
            "views": current["views"],
            "views_prev": previous["views"],
            "series_published": Series.objects.filter(is_published=True).count(),
            "series_total": Series.objects.count(),
            "episodes_published": Episode.objects.filter(is_published=True, series__is_published=True).count(),
        },
        "charts": {
            "signups": signups,
            "sales": sales_series,
            "revenue": revenue_series,
            "revenue_by_currency": revenue_by_cur,
            "visitors": visitors_series,
        },
        "top_series": top_series(period, limit=8),
        "revenue_by_series": revenue_by_series(period, limit=8),
        "recent_transactions": [
            transaction_row(t) for t in Transaction.objects.select_related(
                "user", "plan", "series", "operator", "country",
            ).order_by("-created_at")[:8]
        ],
    }


def _cover(series: Series):
    try:
        return series.cover_vertical.url if series.cover_vertical else ""
    except ValueError:
        return ""


def top_series(period: Period, limit=10):
    rows = (
        EpisodeView.objects.filter(created_at__gte=period.start_dt, created_at__lt=period.end_dt)
        .values("series").annotate(views=Count("id")).order_by("-views")[:limit]
    )
    ids = [r["series"] for r in rows]
    by_id = {s.pk: s for s in Series.objects.filter(pk__in=ids)}
    result = [
        {"id": sid, "title": by_id[sid].title, "slug": by_id[sid].slug, "cover": _cover(by_id[sid]),
         "views_period": r["views"], "views_total": by_id[sid].view_count}
        for r in rows if (sid := r["series"]) in by_id
    ]
    if len(result) < limit:
        # Période calme : on complète avec les séries les plus vues de tous les temps.
        seen = {r["id"] for r in result}
        for s in Series.objects.exclude(pk__in=seen).order_by("-view_count", "-created_at")[: limit - len(result)]:
            result.append({"id": s.pk, "title": s.title, "slug": s.slug, "cover": _cover(s),
                           "views_period": 0, "views_total": s.view_count})
    return result


def revenue_by_series(period: Period, limit=10):
    rows = (
        channel_filter(completed_in(period)).values("series", "series__title", "series__slug", "currency")
        .annotate(amount=Sum("amount"), count=Count("id")).order_by("-amount")
    )
    out = [
        {"id": r["series"], "title": r["series__title"] or "Sans série (abonnement direct)",
         "slug": r["series__slug"] or "", "currency": r["currency"],
         "amount": major_amount(r["amount"] or 0, r["currency"]), "count": r["count"]}
        for r in rows
    ]
    return out[:limit]


# ---------------------------------------------------------------- Audience
def _breakdown(qs, field, limit=None, exclude_blank=False):
    rows = qs
    if exclude_blank:
        rows = rows.exclude(**{field: ""})
    rows = rows.values(field).annotate(
        visitors=Count("visitor", distinct=True), pageviews=Sum("pageviews"),
    ).order_by("-visitors")
    if limit:
        rows = rows[:limit]
    return [{"key": r[field] or "", "visitors": r["visitors"], "pageviews": r["pageviews"] or 0} for r in rows]


def audience(period: Period) -> dict:
    visits = Visit.objects.filter(day__gte=period.start, day__lte=period.end)
    cities = (
        visits.exclude(city="").values("country_code", "city")
        .annotate(visitors=Count("visitor", distinct=True), pageviews=Sum("pageviews"))
        .order_by("-visitors")[:25]
    )
    users_by_country = (
        visits.filter(user__isnull=False).values("country_code")
        .annotate(users=Count("user", distinct=True)).order_by("-users")[:25]
    )
    return {
        "period": period.as_dict(),
        "totals": {
            "visitors": visits.values("visitor").distinct().count(),
            "pageviews": visits.aggregate(t=Sum("pageviews"))["t"] or 0,
            "logged_in_users": visits.filter(user__isnull=False).values("user").distinct().count(),
            "unknown_location": visits.filter(country_code="").values("visitor").distinct().count(),
        },
        "visitors": _series_from(
            visits.annotate(bucket=_visit_trunc(period)).values("bucket").annotate(total=Count("visitor", distinct=True)),
            period,
        ),
        "pageviews": _series_from(
            visits.annotate(bucket=_visit_trunc(period)).values("bucket").annotate(total=Sum("pageviews")),
            period,
        ),
        "countries": _breakdown(visits, "country_code", limit=30),
        "cities": [
            {"country_code": r["country_code"], "city": r["city"], "visitors": r["visitors"],
             "pageviews": r["pageviews"] or 0}
            for r in cities
        ],
        "devices": _breakdown(visits, "device_type"),
        "os": _breakdown(visits, "os", limit=10, exclude_blank=True),
        "browsers": _breakdown(visits, "browser", limit=10, exclude_blank=True),
        "platforms": _breakdown(visits, "platform"),
        "referrers": _breakdown(visits, "referrer", limit=10, exclude_blank=True),
        "landing_pages": _breakdown(visits, "landing_path", limit=10, exclude_blank=True),
        "users_by_country": [{"key": r["country_code"] or "", "users": r["users"]} for r in users_by_country],
    }


# ---------------------------------------------------------------- Séries
def series_table(period: Period, search="", ordering="views"):
    qs = Series.objects.all()
    if search:
        qs = qs.filter(Q(title__icontains=search) | Q(slug__icontains=search))
    qs = qs.annotate(
        episodes_published=Count("episodes", filter=Q(episodes__is_published=True), distinct=True),
        episodes_total=Count("episodes", distinct=True),
    ).prefetch_related("categories")[:500]
    series = list(qs)
    ids = [s.pk for s in series]

    views = dict(
        EpisodeView.objects.filter(series__in=ids, created_at__gte=period.start_dt, created_at__lt=period.end_dt)
        .values("series").annotate(n=Count("id")).values_list("series", "n")
    )
    revenue = defaultdict(list)
    sales = defaultdict(int)
    for r in (completed_in(period).filter(series__in=ids).values("series", "currency")
              .annotate(amount=Sum("amount"), n=Count("id"))):
        revenue[r["series"]].append({"currency": r["currency"], "amount": major_amount(r["amount"] or 0, r["currency"])})
        sales[r["series"]] += r["n"]

    rows = [
        {
            "id": s.pk, "title": s.title, "slug": s.slug, "cover": _cover(s),
            "is_published": s.is_published,
            "categories": [c.name for c in s.categories.all()],
            "episodes_published": s.episodes_published, "episodes_total": s.episodes_total,
            "views_total": s.view_count, "views_period": views.get(s.pk, 0),
            "sales_period": sales.get(s.pk, 0), "revenue_period": revenue.get(s.pk, []),
            "created_at": s.created_at.isoformat(),
        }
        for s in series
    ]
    keys = {
        "views": lambda r: (r["views_period"], r["views_total"]),
        "views_total": lambda r: r["views_total"],
        "revenue": lambda r: sum(x["amount"] for x in r["revenue_period"]),
        "sales": lambda r: r["sales_period"],
        "recent": lambda r: r["created_at"],
        "title": lambda r: r["title"].lower(),
    }
    key = keys.get(ordering, keys["views"])
    rows.sort(key=key, reverse=ordering != "title")
    return rows


# ---------------------------------------------------------------- Transactions
def mask_phone(phone: str) -> str:
    if not phone or len(phone) < 6:
        return phone or ""
    return f"{phone[:4]}•••{phone[-3:]}"


def transaction_row(t: Transaction) -> dict:
    return {
        "id": str(t.public_id),
        "created_at": t.created_at.isoformat(),
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "user": {"id": t.user_id, "email": t.user.email, "name": t.user.full_name},
        "plan": t.plan.name if t.plan_id else "",
        "series": {"id": t.series_id, "title": t.series.title} if t.series_id else None,
        "method": t.method,
        "method_label": t.get_method_display(),
        "operator": t.operator.name if t.operator_id else "",
        "country_code": (t.country.code if t.country_id else t.country_code) or "",
        "phone": mask_phone(t.phone),
        "amount": major_amount(t.amount, t.currency),
        "currency": t.currency,
        "amount_usd": float(t.amount_usd) if t.amount_usd is not None else None,
        "usd_rate": float(t.usd_rate) if t.usd_rate is not None else None,
        "fees": major_amount(t.fees, t.currency),
        "net_amount": major_amount(t.net_amount, t.currency),
        "status": t.status,
        "status_label": t.get_status_display(),
        "reference": t.reference,
        "failure_reason": t.failure_reason,
    }


def filter_transactions(params, period: Period | None = None):
    qs = Transaction.objects.select_related("user", "plan", "series", "operator", "country")
    if period:
        qs = qs.filter(created_at__gte=period.start_dt, created_at__lt=period.end_dt)
    status = params.get("status")
    if status in dict(Transaction.STATUS_CHOICES):
        qs = qs.filter(status=status)
    method = params.get("method")
    if method:
        qs = qs.filter(method=method[:20])
    country = (params.get("country") or "").upper()
    if len(country) == 2:
        qs = qs.filter(Q(country__code=country) | Q(country_code=country))
    currency = (params.get("currency") or "").upper()
    if len(currency) == 3:
        qs = qs.filter(currency=currency)
    series = params.get("series")
    if series and str(series).isdigit():
        qs = qs.filter(series_id=int(series))
    search = (params.get("search") or "").strip()[:100]
    if search:
        cond = (Q(user__email__icontains=search) | Q(user__full_name__icontains=search)
                | Q(reference__icontains=search) | Q(phone__icontains=search))
        try:
            import uuid

            cond |= Q(public_id=uuid.UUID(search))
        except ValueError:
            pass
        qs = qs.filter(cond)
    return qs.order_by("-created_at")
