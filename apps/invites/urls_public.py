from django.urls import path
from apps.wework import public_views as wework_public_views
from . import views

# 公开 API：挂在 /api/v1/public/ 下，无需登录（TokenAuthenticationMiddleware 跳过）
urlpatterns = [
    path("invite/<str:code>", views.invite_info, name="public-invite-info"),
    path("invite/<str:code>/register", views.invite_register, name="public-invite-register"),
    path("profile-completion/<str:code>", views.completion_info, name="public-completion-info"),
    path("profile-completion/<str:code>/verify", views.completion_send_sms, name="public-completion-verify"),
    path("profile-completion/<str:code>/login", views.completion_login, name="public-completion-login"),
    path("profile-completion/<str:code>/submit", views.completion_submit, name="public-completion-submit"),
    path("wecom-bind/confirm", wework_public_views.public_bind_confirm, name="public-wecom-bind-confirm"),
    path("wecom-bind/<str:code>/login", views.wecom_bind_code_login, name="public-wecom-bind-login"),
    path("wecom-bind/<str:code>/sms/send", views.wecom_bind_code_sms_send, name="public-wecom-bind-sms-send"),
    path("wecom-bind/<str:code>/sms/login", views.wecom_bind_code_sms_login, name="public-wecom-bind-sms-login"),
    path("wecom-bind/<str:code>/start", views.wecom_bind_code_start, name="public-wecom-bind-start"),
]
