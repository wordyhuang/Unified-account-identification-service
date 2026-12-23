from django.urls import path
from . import views
from . import wechat_work_views

urlpatterns = [
    path("wechat_work/authorize", wechat_work_views.authorize, name="auth-wechat-work-authorize"),
    path("wechat_work/callback", wechat_work_views.callback, name="auth-wechat-work-callback"),
    path("login", views.login, name="auth-login"),
    path("sms/send", views.sms_send, name="auth-sms-send"),
    path("sms/verify", views.sms_verify, name="auth-sms-verify"),
    path("sms/send/pwd", views.send_pwd_code, name="auth-sms-send-pwd"),
    path("me/password/reset", views.reset_password, name="auth-password-reset"),
    path("sms/login", views.sms_login, name="auth-sms-login"),
    path("social/login", views.social_login, name="auth-social-login"),
    path("wechat/login", views.wechat_login, name="auth-wechat-login"),
    path("token/refresh", views.refresh, name="auth-refresh"),
    path("logout", views.logout, name="auth-logout"),
    path("me", views.userinfo, name="auth-me"),
    path("me/social-accounts", views.social_accounts_view, name="auth-me-social-accounts"),
    path("me/social-accounts/<int:social_id>", views.social_account_detail_view, name="auth-me-social-account-detail"),
    path("me/password", views.change_password, name="auth-change-password"),
    path("me/password/entry", views.password_change_entry, name="auth-password-change-entry"),
    path("me/profile", views.profile, name="auth-profile"),
]
