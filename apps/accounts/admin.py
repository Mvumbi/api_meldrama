from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm
from django.utils import timezone

from . import lockout
from .models import PasswordResetCode, SocialAccount, User


class LockFilter(admin.SimpleListFilter):
    title = "sécurité"
    parameter_name = "securite"

    def lookups(self, request, model_admin):
        return [("locked", "Verrouillés"), ("blocked", "Bloqués 30 min"), ("unverified", "Email non confirmé")]

    def queryset(self, request, queryset):
        if self.value() == "locked":
            return queryset.filter(locked_at__isnull=False)
        if self.value() == "blocked":
            return queryset.filter(login_locked_until__gt=timezone.now())
        if self.value() == "unverified":
            return queryset.filter(email_verified_at__isnull=True, is_staff=False, is_superuser=False)
        return queryset


class MelUserCreationForm(UserCreationForm):
    class Meta:
        model = User
        fields = ("email", "full_name")


class MelUserChangeForm(UserChangeForm):
    class Meta:
        model = User
        fields = "__all__"


class SocialAccountInline(admin.TabularInline):
    model = SocialAccount
    extra = 0
    can_delete = True
    fields = ["provider", "email", "uid", "created_at", "last_login_at"]
    readonly_fields = ["provider", "email", "uid", "created_at", "last_login_at"]
    verbose_name = "compte relié (Google…)"

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    inlines = [SocialAccountInline]
    form = MelUserChangeForm
    add_form = MelUserCreationForm
    ordering = ["-date_joined"]
    list_display = ["email", "full_name", "phone", "is_active", "security", "is_staff", "date_joined", "last_login"]
    list_filter = [LockFilter, "is_active", "is_staff", "date_joined"]
    search_fields = ["email", "full_name", "phone"]
    readonly_fields = ["failed_login_attempts", "login_locked_until", "lockout_count", "locked_at", "lock_reason"]
    actions = ["unlock_accounts", "lock_accounts", "confirm_emails", "delete_unverified"]
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Informations", {"fields": ("full_name", "phone", "email_verified_at")}),
        ("Sécurité (débloquer avec l'action « Débloquer » de la liste)", {
            "fields": ("failed_login_attempts", "login_locked_until", "lockout_count", "locked_at", "lock_reason"),
        }),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Dates", {"fields": ("last_login", "date_joined")}),
    )

    @admin.display(description="Sécurité")
    def security(self, obj):
        if obj.locked_at:
            return "🔒 Verrouillé"
        if obj.lock_seconds_remaining:
            return f"⏳ Bloqué {max(1, obj.lock_seconds_remaining // 60)} min"
        if not obj.email_verified_at and not obj.is_staff:
            return "Email non confirmé"
        return "OK"

    @admin.action(description="Débloquer les comptes sélectionnés")
    def unlock_accounts(self, request, queryset):
        for user in queryset:
            lockout.unlock(user)
        self.message_user(request, f"{queryset.count()} compte(s) débloqué(s).", messages.SUCCESS)

    @admin.action(description="Verrouiller les comptes sélectionnés")
    def lock_accounts(self, request, queryset):
        users = [u for u in queryset if u.pk != request.user.pk and not u.is_superuser]
        for user in users:
            lockout.lock(user, f"Verrouillé par {request.user.email}")
        self.message_user(request, f"{len(users)} compte(s) verrouillé(s) (jamais vous-même ni un superutilisateur).")

    @admin.action(description="Marquer l'email comme confirmé")
    def confirm_emails(self, request, queryset):
        count = queryset.filter(email_verified_at__isnull=True).update(email_verified_at=timezone.now())
        self.message_user(request, f"{count} adresse(s) confirmée(s).", messages.SUCCESS)

    @admin.action(description="Supprimer les inscriptions jamais confirmées")
    def delete_unverified(self, request, queryset):
        targets = queryset.filter(email_verified_at__isnull=True, is_staff=False, is_superuser=False, transactions__isnull=True)
        count = targets.count()
        targets.delete()
        self.message_user(request, f"{count} inscription(s) non confirmée(s) supprimée(s).", messages.SUCCESS)
    add_fieldsets = (
        (None, {"classes": ("wide",), "fields": ("email", "full_name", "password1", "password2")}),
    )


@admin.register(PasswordResetCode)
class PasswordResetCodeAdmin(admin.ModelAdmin):
    list_display = ["user", "created_at", "expires_at", "attempts", "used_at"]
    search_fields = ["user__email"]
    readonly_fields = ["user", "code_hash", "created_at", "expires_at", "attempts", "used_at"]

    def has_add_permission(self, request):
        return False
