from django.contrib import admin

from .models import AdminActionLog, Role, StaffMember, Visit


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "is_system", "updated_at")
    search_fields = ("name",)


@admin.register(StaffMember)
class StaffMemberAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "is_active", "created_by", "created_at")
    list_filter = ("role", "is_active")
    search_fields = ("user__email", "user__full_name")
    raw_id_fields = ("user", "created_by")


@admin.register(AdminActionLog)
class AdminActionLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "action", "target_repr", "ip_address")
    list_filter = ("action",)
    search_fields = ("target_repr", "actor__email")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Visit)
class VisitAdmin(admin.ModelAdmin):
    list_display = ("day", "platform", "country_code", "city", "device_type", "os", "browser", "pageviews", "user")
    list_filter = ("platform", "device_type", "country_code")
    date_hierarchy = "day"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
