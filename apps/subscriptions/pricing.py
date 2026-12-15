"""Prix en dollars → montant débité dans la devise du client.

Le dollar est la devise affichée. Le débit se fait en XAF ou XOF (même montant en francs CFA)
ou en CDF pour la RD Congo. Le montant est toujours calculé ici, côté serveur, à partir du prix
en dollars et des taux fixés dans le tableau de bord.
"""

from decimal import ROUND_HALF_UP, Decimal

from .models import CHARGE_CURRENCY, MIN_PAYMENT_AMOUNT, MIN_PAYMENT_CDF, PricingSettings


def rate_for(currency, pricing=None):
    """Taux utilisé pour une devise (F CFA pour XAF/XOF, francs congolais pour CDF)."""
    pricing = pricing or PricingSettings.load()
    return pricing.cdf_rate if currency == "CDF" else pricing.usd_rate


def local_amount(price_usd, pricing=None, currency=CHARGE_CURRENCY) -> int:
    """Montant en unités entières de la devise, arrondi au pas choisi, jamais sous le minimum."""
    pricing = pricing or PricingSettings.load()
    if currency == "CDF":
        rate, step, minimum = pricing.cdf_rate, pricing.cdf_rounding_step, MIN_PAYMENT_CDF
    else:
        rate, step, minimum = pricing.usd_rate, pricing.rounding_step, MIN_PAYMENT_AMOUNT
    step = Decimal(step or 1)
    raw = Decimal(str(price_usd)) * rate
    rounded = int((raw / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step)
    return max(minimum, rounded)


def minimum_usd(pricing=None) -> Decimal:
    """Plus petit prix en dollars accepté (le montant en francs CFA doit atteindre le minimum de 200 F)."""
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
    amount_cdf = local_amount(plan.price_usd, pricing, "CDF")
    return {
        "code": plan.code,
        "name": plan.name,
        "duration_days": plan.duration_days,
        "price_usd": float(plan.price_usd),
        "display_currency": "USD",
        # Montant en francs CFA (identique en XAF et en XOF) ; local_prices donne le montant par devise.
        "price": amount,
        "currency": CHARGE_CURRENCY,
        "local_prices": {"XAF": amount, "XOF": amount, "CDF": amount_cdf},
        "usd_rate": float(pricing.usd_rate),
        "cdf_rate": float(pricing.cdf_rate),
    }
