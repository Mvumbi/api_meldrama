from django.urls import path

from . import views

urlpatterns = [
    path("countries/", views.CountriesView.as_view(), name="payment-countries"),
    path("checkout/", views.CheckoutView.as_view(), name="payment-checkout"),
    path("webhook/monerails/", views.MonerailsWebhookView.as_view(), name="payment-webhook"),
    path("webhook/geniuspay/", views.GeniusPayWebhookView.as_view(), name="payment-webhook-geniuspay"),
    path("callback/maishapay/<str:reference>/", views.MaishaPayCallbackView.as_view(), name="payment-callback-maishapay"),
    path("<uuid:public_id>/", views.TransactionStatusView.as_view(), name="payment-status"),
]
