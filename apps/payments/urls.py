from django.urls import path

from . import views

urlpatterns = [
    path("countries/", views.CountriesView.as_view(), name="payment-countries"),
    path("checkout/", views.CheckoutView.as_view(), name="payment-checkout"),
    path("webhook/monerails/", views.MonerailsWebhookView.as_view(), name="payment-webhook"),
    path("webhook/chariow/", views.ChariowWebhookView.as_view(), name="payment-webhook-chariow"),
    path("webhook/reeserva/", views.ReeservaWebhookView.as_view(), name="payment-webhook-reeserva"),
    path("callback/maishapay/<str:reference>/", views.MaishaPayCallbackView.as_view(), name="payment-callback-maishapay"),
    path("<uuid:public_id>/", views.TransactionStatusView.as_view(), name="payment-status"),
    path("<uuid:public_id>/cancel/", views.TransactionCancelView.as_view(), name="payment-cancel"),
    path("<uuid:public_id>/retry/", views.TransactionRetryView.as_view(), name="payment-retry"),
]
