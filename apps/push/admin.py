from django.contrib import admin

from .models import PushSubscription, SeriesBroadcast


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "is_active", "failures", "created_at", "last_success_at")
    list_filter = ("is_active",)
    search_fields = ("user__email",)
    readonly_fields = ("endpoint", "p256dh", "auth", "user_agent", "created_at", "last_success_at")


@admin.register(SeriesBroadcast)
class SeriesBroadcastAdmin(admin.ModelAdmin):
    list_display = ("series", "status", "sent_count", "failed_count", "requested_at", "sent_at")
    list_filter = ("status",)
    readonly_fields = ("requested_at", "sent_at", "sent_count", "failed_count")
