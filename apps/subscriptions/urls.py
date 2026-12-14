from django.urls import path

from . import views

urlpatterns = [
    path("plans/", views.PlanListView.as_view(), name="subscription-plans"),
    path("me/", views.MySubscriptionView.as_view(), name="subscription-me"),
]
