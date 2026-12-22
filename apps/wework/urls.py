from django.urls import path

from . import views

urlpatterns = [
    path(
        "self_hosted/login_sessions",
        views.self_hosted_login_sessions,
        name="wework_self_hosted_login_sessions",
    ),
    path(
        "self_hosted/token_exchanges",
        views.self_hosted_token_exchanges,
        name="wework_self_hosted_token_exchanges",
    ),
    path(
        "self_hosted_qr/login_sessions",
        views.login_sessions,
        name="wework_self_hosted_qr_login_sessions",
    ),
    path(
        "self_hosted_qr/token_exchanges",
        views.token_exchanges,
        name="wework_self_hosted_qr_token_exchanges",
    ),
]
