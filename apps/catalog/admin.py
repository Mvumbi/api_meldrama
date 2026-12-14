from django.contrib import admin

from .models import Banner, Category, Episode, EpisodeView, PlatformSettings, Series, WatchProgress


@admin.register(PlatformSettings)
class PlatformSettingsAdmin(admin.ModelAdmin):
    list_display = ["__str__", "free_episodes_count"]

    def has_add_permission(self, request):
        return not PlatformSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "order", "is_active"]
    list_editable = ["order", "is_active"]
    prepopulated_fields = {"slug": ("name",)}


class EpisodeInline(admin.TabularInline):
    model = Episode
    extra = 1
    fields = ["number", "title", "duration_seconds", "hls_path", "status", "is_published"]


@admin.register(Series)
class SeriesAdmin(admin.ModelAdmin):
    list_display = ["title", "is_published", "episodes_total", "view_count", "play_count", "created_at"]
    list_filter = ["is_published", "categories"]
    search_fields = ["title", "synopsis"]
    prepopulated_fields = {"slug": ("title",)}
    filter_horizontal = ["categories"]
    inlines = [EpisodeInline]

    @admin.display(description="épisodes")
    def episodes_total(self, obj):
        return obj.episodes.count()


@admin.register(Episode)
class EpisodeAdmin(admin.ModelAdmin):
    list_display = ["__str__", "number", "status", "is_published", "duration_seconds", "view_count"]
    list_filter = ["status", "is_published", "series"]
    search_fields = ["series__title", "title", "bunny_video_id"]
    list_select_related = ["series"]
    readonly_fields = ["bunny_thumbnail", "encode_progress", "source_filename", "video_updated_at", "view_count"]


@admin.register(Banner)
class BannerAdmin(admin.ModelAdmin):
    list_display = ["title", "series", "order", "is_active", "starts_at", "ends_at"]
    list_editable = ["order", "is_active"]
    list_filter = ["is_active"]
    autocomplete_fields = ["series"]


@admin.register(WatchProgress)
class WatchProgressAdmin(admin.ModelAdmin):
    list_display = ["user", "series", "last_episode", "completed", "updated_at"]
    list_filter = ["completed", "series"]
    search_fields = ["user__email", "series__title"]
    readonly_fields = ["user", "series", "last_episode", "completed", "updated_at"]

    def has_add_permission(self, request):
        return False


@admin.register(EpisodeView)
class EpisodeViewAdmin(admin.ModelAdmin):
    """Journal des vues réelles (lecture seule). Aucune adresse IP n'est conservée."""

    list_display = ["created_at", "series", "episode", "user", "platform", "watched_seconds"]
    list_filter = ["platform", "series", "created_at"]
    search_fields = ["series__title", "user__email"]
    date_hierarchy = "created_at"
    list_select_related = ["series", "episode", "user"]
    readonly_fields = ["episode", "series", "user", "viewer", "platform", "watched_seconds", "created_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
