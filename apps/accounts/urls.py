from django.urls import path

from . import views

urlpatterns = [
    path("register/", views.RegisterView.as_view(), name="auth-register"),
    path("register/verify/", views.VerifyEmailView.as_view(), name="auth-register-verify"),
    path("register/resend/", views.ResendVerificationView.as_view(), name="auth-register-resend"),
    path("login/", views.LoginView.as_view(), name="auth-login"),
    path("google/", views.GoogleAuthView.as_view(), name="auth-google"),
    path("token/refresh/", views.RefreshView.as_view(), name="auth-refresh"),
    path("logout/", views.LogoutView.as_view(), name="auth-logout"),
    path("me/", views.MeView.as_view(), name="auth-me"),
    path("password/change/", views.ChangePasswordView.as_view(), name="auth-password-change"),
    path("password/reset/", views.PasswordResetRequestView.as_view(), name="auth-password-reset"),
    path("password/reset/verify/", views.PasswordResetVerifyView.as_view(), name="auth-password-reset-verify"),
    path("password/reset/confirm/", views.PasswordResetConfirmView.as_view(), name="auth-password-reset-confirm"),
]
