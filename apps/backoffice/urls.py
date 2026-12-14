from django.urls import path

from . import views

app_name = "backoffice"

urlpatterns = [
    path("me/", views.MeView.as_view(), name="me"),
    path("permissions/", views.PermissionsCatalogView.as_view(), name="permissions"),
    path("overview/", views.OverviewView.as_view(), name="overview"),
    path("audience/", views.AudienceView.as_view(), name="audience"),
    path("series/", views.SeriesListView.as_view(), name="series"),
    path("series/<int:pk>/", views.SeriesUpdateView.as_view(), name="series-detail"),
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
]
