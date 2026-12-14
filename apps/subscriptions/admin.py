from datetime import timedelta

from django.contrib import admin
from django.utils import timezone

from .models import Plan, PricingSettings, Subscription
from .pricing import recompute_plan_prices
from .services import current_end_at


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ["name", "code", "price_usd", "montant_debite", "duration_days", "is_active", "order"]
    list_editable = ["price_usd", "is_active", "order"]
    readonly_fields = ["montant_debite"]

    @admin.display(description="montant débité")
    def montant_debite(self, obj):
        return f"{obj.price:,} F CFA (XAF/XOF)".replace(",", " ") if obj.pk else "—"


@admin.register(PricingSettings)
class PricingSettingsAdmin(admin.ModelAdmin):
    list_display = ["__str__", "rounding_step", "updated_at"]

    def has_add_permission(self, request):
        return not PricingSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        recompute_plan_prices()


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ["user", "plan", "start_at", "end_at", "amount_paid", "source", "en_cours"]
    list_filter = ["plan", "source"]
    search_fields = ["user__email", "user__full_name"]
    autocomplete_fields = ["user"]
    date_hierarchy = "end_at"

    @admin.display(boolean=True, description="en cours")
    def en_cours(self, obj):
        return obj.is_current

    def get_changeform_initial_data(self, request):
        now = timezone.now()
        return {"start_at": now, "end_at": now + timedelta(days=7), "source": Subscription.SOURCE_ADMIN}

    def save_model(self, request, obj, form, change):
        # Période offerte à un abonné déjà actif : on la place à la suite de son accès en cours.
        if not change and obj.source == Subscription.SOURCE_ADMIN:
            end = current_end_at(obj.user)
            if end and obj.start_at < end:
                duration = obj.end_at - obj.start_at
                obj.start_at = end
                obj.end_at = end + duration
        super().save_model(request, obj, form, change)
