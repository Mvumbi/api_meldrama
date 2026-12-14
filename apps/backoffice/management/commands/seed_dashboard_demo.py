"""Données de démonstration pour essayer le tableau de bord en local.

    python manage.py seed_dashboard_demo          # crée des inscrits, ventes, visites et vues fictifs
    python manage.py seed_dashboard_demo --clear  # supprime uniquement ces données de démonstration

Les comptes créés ont une adresse en @demo.meldrama.local. Refusé si DEBUG=False (sauf --force).
"""

import random
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, F
from django.db.models.functions import Greatest
from django.utils import timezone

from apps.catalog.models import Episode, EpisodeView, Series
from apps.payments.models import Country, Operator, Transaction
from apps.subscriptions.models import Plan

from ...models import Visit

DEMO_DOMAIN = "demo.meldrama.local"
PLACES = [
    ("CG", "Brazzaville", 30), ("CG", "Pointe-Noire", 14), ("CD", "Kinshasa", 26), ("CD", "Lubumbashi", 6),
    ("CM", "Douala", 7), ("CI", "Abidjan", 8), ("SN", "Dakar", 5), ("GA", "Libreville", 4),
    ("FR", "Paris", 6), ("BE", "Bruxelles", 3), ("", "", 4),
]
DEVICES = [
    ("mobile", "Android", "Chrome", 52), ("mobile", "iOS", "Safari", 16), ("desktop", "Windows", "Chrome", 14),
    ("desktop", "macOS", "Safari", 4), ("tablet", "Android", "Chrome", 4), ("mobile", "Android", "Samsung Internet", 6),
    ("desktop", "Windows", "Edge", 4),
]
REFERRERS = ["facebook.com", "facebook.com", "facebook.com", "tiktok.com", "google.com", "google.com", "", "", "", ""]
NAMES = ["Grâce", "Merveille", "Christelle", "Exaucé", "Prince", "Divine", "Benedicte", "Jonathan", "Ruth", "Patrick",
         "Nadia", "Glody", "Sarah", "Junior", "Ornella", "Cédric", "Esther", "Fiston", "Laetitia", "Héritier"]


def pick(weighted):
    return random.choices(weighted, weights=[w[-1] for w in weighted])[0]


class Command(BaseCommand):
    help = "Crée (ou supprime avec --clear) des données fictives pour essayer le tableau de bord."

    def add_arguments(self, parser):
        parser.add_argument("--clear", action="store_true", help="Supprimer les données de démonstration.")
        parser.add_argument("--force", action="store_true", help="Autoriser même si DEBUG=False.")
        parser.add_argument("--days", type=int, default=60)

    def handle(self, *args, **opts):
        if not settings.DEBUG and not opts["force"]:
            raise CommandError("Refusé en production (DEBUG=False). Ajoutez --force si vous êtes sûr.")
        User = get_user_model()
        demo_users = User.objects.filter(email__endswith=f"@{DEMO_DOMAIN}")
        if opts["clear"]:
            Transaction.objects.filter(user__in=demo_users).delete()
            demo_views = EpisodeView.objects.filter(viewer__startswith="demo")
            for row in demo_views.values("series").annotate(n=Count("id")):
                Series.objects.filter(pk=row["series"]).update(view_count=Greatest(F("view_count") - row["n"], 0))
            demo_views.delete()
            Visit.objects.filter(visitor__startswith="demo").delete()
            n = demo_users.count()
            demo_users.delete()
            self.stdout.write(self.style.SUCCESS(f"Données de démonstration supprimées ({n} comptes)."))
            return

        random.seed(42)
        now = timezone.now()
        days = max(7, min(opts["days"], 365))
        plans = list(Plan.objects.filter(is_active=True)) or list(Plan.objects.all())
        series = list(Series.objects.filter(is_published=True))
        episodes = {s.pk: list(Episode.objects.filter(series=s, is_published=True)) for s in series}
        countries = {c.code: c for c in Country.objects.all()}
        if not plans or not series:
            raise CommandError("Il faut au moins une offre et une série publiée (lancez seed_demo d'abord).")

        users = []
        for i in range(120):
            joined = now - timedelta(days=random.random() ** 1.6 * days, minutes=random.randint(0, 1400))
            u, created = User.objects.get_or_create(
                email=f"membre{i:03d}@{DEMO_DOMAIN}",
                defaults={"full_name": f"{random.choice(NAMES)} {chr(65 + i % 26)}.", "date_joined": joined},
            )
            if created:
                u.set_unusable_password()
                u.last_login = joined + timedelta(days=random.random() * (now - joined).days)
                u.save()
            users.append(u)

        tx_count = 0
        for u in users:
            if random.random() > 0.45:
                continue
            for _ in range(random.choice([1, 1, 1, 2, 3])):
                when = u.date_joined + timedelta(hours=random.randint(1, 24 * 10))
                if when > now:
                    when = now - timedelta(hours=random.randint(1, 48))
                plan = random.choice(plans)
                cc = pick([(c, w) for c, _city, w in PLACES if c in countries] or [("CG", 1)])[0]
                country = countries.get(cc)
                op = Operator.objects.filter(country=country, is_active=True).first() if country else None
                status_ = random.choices(["completed", "failed", "expired", "cancelled", "pending"],
                                         weights=[70, 12, 8, 6, 4])[0]
                method = "card" if random.random() < 0.12 else "mobile_money"
                t = Transaction.objects.create(
                    user=u, plan=plan, series=random.choice(series + [None]), method=method,
                    country=country, country_code=cc, operator=op if method == "mobile_money" else None,
                    phone="+242061234567" if method == "mobile_money" else "", amount=plan.price, currency=plan.currency,
                    fees=round(plan.price * 0.03) if status_ == "completed" else None,
                    net_amount=plan.price - round(plan.price * 0.03) if status_ == "completed" else None,
                    status=status_, reference=f"MTX{random.randint(10**8, 10**9)}",
                    completed_at=when if status_ == "completed" else None,
                )
                Transaction.objects.filter(pk=t.pk).update(created_at=when)
                tx_count += 1

        visits = 0
        for d in range(days):
            day = timezone.localdate() - timedelta(days=d)
            for v in range(int(40 + 30 * random.random() + (days - d) * 0.8)):
                cc, city, _w = pick(PLACES)
                device, os_name, browser, _w2 = pick(DEVICES)
                Visit.objects.get_or_create(
                    visitor=f"demo{d:03d}{v:04d}".ljust(64, "0"), day=day,
                    platform="app" if random.random() < 0.3 else "web",
                    defaults={
                        "user": random.choice(users) if random.random() < 0.25 else None,
                        "pageviews": random.randint(1, 12), "country_code": cc, "city": city,
                        "device_type": device, "os": os_name,
                        "browser": browser, "referrer": random.choice(REFERRERS),
                        "landing_path": random.choice(["/", "/", "/explorer", "/premium"] +
                                                      [f"/serie/{s.slug}" for s in series]),
                    },
                )
                visits += 1

        weights = [random.random() ** 2 for _ in series]
        views = 0
        added = {}
        for _ in range(days * 25):
            s = random.choices(series, weights=weights)[0]
            eps = episodes.get(s.pk)
            if not eps:
                continue
            ev = EpisodeView.objects.create(
                episode=random.choice(eps), series=s, viewer=f"demo{random.randint(0, 10**9)}".ljust(64, "0"),
                watched_seconds=random.randint(10, 120),
            )
            EpisodeView.objects.filter(pk=ev.pk).update(created_at=now - timedelta(days=random.random() * days))
            views += 1
            added[s.pk] = added.get(s.pk, 0) + 1
        for pk, n in added.items():
            Series.objects.filter(pk=pk).update(view_count=F("view_count") + n)

        self.stdout.write(self.style.SUCCESS(
            f"Démo prête : {len(users)} inscrits, {tx_count} transactions, {visits} visites, {views} vues."
        ))
