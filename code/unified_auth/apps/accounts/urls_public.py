from django.urls import path
from . import views

# 公开改密接口：挂在 /api/v1/public/ 下，无需登录（TokenAuthenticationMiddleware 跳过）
urlpatterns = [
    path("password-change/exchange", views.public_password_change_exchange, name="public-password-change-exchange"),
    path("password-change/submit", views.public_password_change_submit, name="public-password-change-submit"),
]
