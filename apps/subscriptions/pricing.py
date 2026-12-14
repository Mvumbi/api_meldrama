"""Prix en dollars → montant débité en francs CFA (XAF = XOF).

Le dollar est la devise affichée ; GeniusPay débite en XOF. Le montant en francs est toujours
calculé ici, côté serveur, à partir du prix en dollars et du taux fixé dans le tableau de bord.
"""

from decimal import ROUND_HALF_UP, Decimal

from .models import CHARGE_CURRENCY, MIN_PAYMENT_AMOUNT, PricingSettings


def local_amount(price_usd, pricing=None) -> int:
    """Montant en F CFA, arrondi au pas choisi (50 F par défaut), jamais sous le minimum GeniusPay."""
    pricing = pricing or PricingSettings.load()
    step = Decimal(pricing.rounding_step or 1)
    raw = Decimal(str(price_usd)) * pricing.usd_rate
    rounded = int((raw / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step)
    return max(MIN_PAYMENT_AMOUNT, rounded)


def minimum_usd(pricing=None) -> Decimal:
    """Plus petit prix en dollars accepté (le montant en francs doit atteindre le minimum GeniusPay)."""
    pricing = pricing or PricingSettings.load()
    return (Decimal(MIN_PAYMENT_AMOUNT) / pricing.usd_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def recompute_plan_prices():
    """Après un changement de taux : recalcule le montant en francs de toutes les offres."""
    from .models import Plan

    pricing = PricingSettings.load()
    for plan in Plan.objects.all():
        amount = local_amount(plan.price_usd, pricing)
        if amount != plan.price or plan.currency != CHARGE_CURRENCY:
            Plan.objects.filter(pk=plan.pk).update(price=amount, currency=CHARGE_CURRENCY)


def plan_payload(plan, pricing=None):
    """Prix tel qu'affiché par le site et l'application."""
    pricing = pricing or PricingSettings.load()
    amount = local_amount(plan.price_usd, pricing)
    return {
        "code": plan.code,
        "name": plan.name,
        "duration_days": plan.duration_days,
        "price_usd": float(plan.price_usd),
        "display_currency": "USD",
        # Montant réellement débité (Mobile Money et carte), identique en XAF et en XOF.
        "price": amount,
        "currency": CHARGE_CURRENCY,
        "local_prices": {"XAF": amount, "XOF": amount},
        "usd_rate": float(pricing.usd_rate),
    }
