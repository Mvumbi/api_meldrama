from django.urls import path

from . import content_views, pricing_views, views

app_name = "backoffice"

urlpatterns = [
    path("me/", views.MeView.as_view(), name="me"),
    path("permissions/", views.PermissionsCatalogView.as_view(), name="permissions"),
    path("overview/", views.OverviewView.as_view(), name="overview"),
    path("audience/", views.AudienceView.as_view(), name="audience"),
    path("series/", content_views.SeriesCollectionView.as_view(), name="series"),
    path("series/<int:pk>/", content_views.SeriesDetailView.as_view(), name="series-detail"),
    path("series/<int:pk>/episodes/", content_views.EpisodeCollectionView.as_view(), name="series-episodes"),
    path("categories/", content_views.CategoryListView.as_view(), name="categories"),
    path("episodes/<int:pk>/", content_views.EpisodeDetailView.as_view(), name="episode-detail"),
    path("episodes/<int:pk>/upload/", content_views.EpisodeUploadView.as_view(), name="episode-upload"),
    path("episodes/<int:pk>/upload-failed/", content_views.EpisodeUploadFailedView.as_view(), name="episode-upload-failed"),
    path("episodes/<int:pk>/refresh/", content_views.EpisodeRefreshView.as_view(), name="episode-refresh"),
    path("video/config/", content_views.VideoConfigView.as_view(), name="video-config"),
    path("pricing/", pricing_views.PricingView.as_view(), name="pricing"),
    path("pricing/plans/<slug:code>/", pricing_views.PlanPriceView.as_view(), name="pricing-plan"),
    path("transactions/", views.TransactionListView.as_view(), name="transactions"),
    path("transactions/export.pdf", views.TransactionExportPDFView.as_view(), name="transactions-pdf"),
    path("transactions/export.csv", views.TransactionExportCSVView.as_view(), name="transactions-csv"),
    path("users/", views.UserListView.as_view(), name="users"),
    path("users/<int:pk>/", views.UserDetailView.as_view(), name="user-detail"),
    path("roles/", views.RoleListView.as_view(), name="roles"),
    path("roles/<int:pk>/", views.RoleDetailView.as_view(), name="role-detail"),
    path("staff/", views.StaffListView.as_view(), name="staff"),
    path("staff/<int:user_id>/", views.StaffDetailView.as_view(), name="staff-detail"),
    path("audit/", views.AuditLogView.as_view(), name="audit"),
    path("notifications/", views.NotificationsView.as_view(), name="notifications"),
]
