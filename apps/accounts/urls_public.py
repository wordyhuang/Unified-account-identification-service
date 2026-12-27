from django.urls import path
from . import views
from . import wechat_work_pending_views

# 公开接口：挂在 /api/v1/public/ 下，无需登录（TokenAuthenticationMiddleware 跳过）
urlpatterns = [
    path("password-change/exchange", views.public_password_change_exchange, name="public-password-change-exchange"),
    path("password-change/submit", views.public_password_change_submit, name="public-password-change-submit"),
    path("wecom-login/<str:token>", wechat_work_pending_views.pending_login_info, name="public-wecom-login-info"),
    path("wecom-login/<str:token>/login", wechat_work_pending_views.pending_login_password, name="public-wecom-login-password"),
    path("wecom-login/<str:token>/new-account", wechat_work_pending_views.pending_login_new_account, name="public-wecom-login-new-account"),
    path("wecom-login/<str:token>/sms/send", wechat_work_pending_views.pending_login_sms_send, name="public-wecom-login-sms-send"),
    path("wecom-login/<str:token>/sms/verify", wechat_work_pending_views.pending_login_sms_verify, name="public-wecom-login-sms-verify"),
]
