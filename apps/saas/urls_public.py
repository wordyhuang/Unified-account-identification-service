from django.urls import path

from . import views

# 公开 API：挂在 /api/v1/public/ 下，无需登录（TokenAuthenticationMiddleware 跳过）
urlpatterns = [
    path("platform/signup-config", views.signup_config, name="public-platform-signup-config"),
    path("platform/signup/check-slug", views.signup_check_slug, name="public-platform-signup-check-slug"),
    path("platform/signup/code", views.signup_send_code, name="public-platform-signup-code"),
    path("platform/signup", views.signup_create, name="public-platform-signup"),
]
