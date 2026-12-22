from django.urls import path

from . import views

urlpatterns = [
    path("key/", views.PublicKeyView.as_view(), name="push-key"),
    path("subscribe/", views.SubscribeView.as_view(), name="push-subscribe"),
    path("unsubscribe/", views.UnsubscribeView.as_view(), name="push-unsubscribe"),
]
