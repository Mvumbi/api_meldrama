"""Tarifs depuis le tableau de bord : taux dollar → F CFA et prix des offres en dollars."""

from decimal import Decimal, InvalidOperation

from django.db import transaction
from rest_framework.response import Response

from apps.subscriptions.models import Plan, PricingSettings
from apps.subscriptions.pricing import local_amount, minimum_usd, recompute_plan_prices

from .access import log_action
from .views import AdminAPIView


def _decimal(value):
    try:
        return Decimal(str(value).replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        return None


def pricing_payload():
    pricing = PricingSettings.load()
    return {
        "usd_rate": float(pricing.usd_rate),
        "rounding_step": pricing.rounding_step,
        "rounding_choices": [c for c, _ in PricingSettings.STEP_CHOICES],
        "cdf_rate": float(pricing.cdf_rate),
        "cdf_rounding_step": pricing.cdf_rounding_step,
        "cdf_rounding_choices": [c for c, _ in PricingSettings.CDF_STEP_CHOICES],
        "minimum_usd": float(minimum_usd(pricing)),
        "updated_at": pricing.updated_at.isoformat() if pricing.updated_at else None,
        "plans": [
            {
                "code": p.code, "name": p.name, "duration_days": p.duration_days, "is_active": p.is_active,
                "price_usd": float(p.price_usd), "price_local": local_amount(p.price_usd, pricing),
                "price_cdf": local_amount(p.price_usd, pricing, "CDF"),
            }
            for p in Plan.objects.all()
        ],
    }


class PricingView(AdminAPIView):
    required_permission = "pricing.manage"
    sensitive_methods = ("PATCH",)

    def get(self, request):
        return Response(pricing_payload())

    def patch(self, request):
        pricing = PricingSettings.load()
        before = {
            "usd_rate": str(pricing.usd_rate), "rounding_step": pricing.rounding_step,
            "cdf_rate": str(pricing.cdf_rate), "cdf_rounding_step": pricing.cdf_rounding_step,
        }
        if "usd_rate" in request.data:
            rate = _decimal(request.data.get("usd_rate"))
            if rate is None or not Decimal("100") <= rate <= Decimal("2000"):
                return Response({"detail": "Taux invalide : entre 100 et 2000 F pour 1 $."}, status=400)
            pricing.usd_rate = rate.quantize(Decimal("0.01"))
        if "rounding_step" in request.data:
            try:
                step = int(request.data.get("rounding_step"))
            except (TypeError, ValueError):
                step = 0
            if step not in dict(PricingSettings.STEP_CHOICES):
                return Response({"detail": "Arrondi invalide."}, status=400)
            pricing.rounding_step = step
        if "cdf_rate" in request.data:
            rate = _decimal(request.data.get("cdf_rate"))
            if rate is None or not Decimal("500") <= rate <= Decimal("20000"):
                return Response({"detail": "Taux invalide : entre 500 et 20 000 FC pour 1 $."}, status=400)
            pricing.cdf_rate = rate.quantize(Decimal("0.01"))
        if "cdf_rounding_step" in request.data:
            try:
                cdf_step = int(request.data.get("cdf_rounding_step"))
            except (TypeError, ValueError):
                cdf_step = 0
            if cdf_step not in dict(PricingSettings.CDF_STEP_CHOICES):
                return Response({"detail": "Arrondi invalide."}, status=400)
            pricing.cdf_rounding_step = cdf_step
        with transaction.atomic():
            pricing.save()
            recompute_plan_prices()
        log_action(request, "pricing.update", None, target_type="pricing", target_repr=str(pricing), details={
            "avant": before, "après": {
                "usd_rate": str(pricing.usd_rate), "rounding_step": pricing.rounding_step,
                "cdf_rate": str(pricing.cdf_rate), "cdf_rounding_step": pricing.cdf_rounding_step,
            },
        })
        return Response(pricing_payload())


class PlanPriceView(AdminAPIView):
    required_permission = "pricing.manage"
    sensitive_methods = ("PATCH",)

    def patch(self, request, code):
        plan = Plan.objects.filter(code=code).first()
        if plan is None:
            return Response({"detail": "Offre inconnue."}, status=404)
        before = {"price_usd": str(plan.price_usd), "is_active": plan.is_active, "name": plan.name}
        if "price_usd" in request.data:
            usd = _decimal(request.data.get("price_usd"))
            minimum = minimum_usd()
            if usd is None or usd < minimum or usd > Decimal("1000"):
                return Response({"detail": f"Prix invalide : au moins {minimum} $ (200 F CFA minimum)."}, status=400)
            plan.price_usd = usd.quantize(Decimal("0.01"))
        if "is_active" in request.data:
            plan.is_active = str(request.data.get("is_active")).lower() in {"true", "1", "on"}
        if "name" in request.data:
            name = str(request.data.get("name") or "").strip()[:60]
            if not name:
                return Response({"detail": "Le nom est obligatoire."}, status=400)
            plan.name = name
        if not plan.is_active and not Plan.objects.filter(is_active=True).exclude(pk=plan.pk).exists():
            return Response({"detail": "Gardez au moins une offre en vente."}, status=400)
        plan.save()
        log_action(request, "pricing.plan_update", plan, details={
            "offre": plan.code, "avant": before,
            "après": {"price_usd": str(plan.price_usd), "is_active": plan.is_active, "name": plan.name},
        })
        return Response(pricing_payload())
