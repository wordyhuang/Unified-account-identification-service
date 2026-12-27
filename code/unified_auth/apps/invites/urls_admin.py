from django.urls import path
from . import admin_views

# 管理端 API：挂在 /api/v1/admin/ 下（与 apps.tags.urls 同样的 include 方式）
urlpatterns = [
    path("invite-codes", admin_views.invite_codes_view, name="admin-invite-codes"),
    path("invite-codes/<int:code_id>", admin_views.invite_code_detail_view, name="admin-invite-code-detail"),
    path("profile-completion-codes", admin_views.completion_codes_view, name="admin-completion-codes"),
    path("profile-completion-codes/<int:code_id>", admin_views.completion_code_detail_view, name="admin-completion-code-detail"),
    path("profile-completion-fields", admin_views.completion_fields_view, name="admin-completion-fields"),
    path("wechat-bind-codes", admin_views.wechat_bind_codes_view, name="admin-wechat-bind-codes"),
    path("wechat-bind-codes/<int:code_id>", admin_views.wechat_bind_code_detail_view, name="admin-wechat-bind-code-detail"),
    path("wechat-work-bind-codes", admin_views.wechat_work_bind_codes_view, name="admin-wechat-work-bind-codes"),
    path("wechat-work-bind-codes/<int:code_id>", admin_views.wechat_work_bind_code_detail_view, name="admin-wechat-work-bind-code-detail"),
    path("registration-applications", admin_views.registration_applications_view, name="admin-registration-applications"),
    path("registration-applications/<int:application_id>", admin_views.registration_application_detail_view, name="admin-registration-application-detail"),
    path("invite-brand", admin_views.invite_brand_view, name="admin-invite-brand"),
    path("completion-brand", admin_views.completion_brand_view, name="admin-completion-brand"),
    path("invite-fields", admin_views.invite_fields_registry_view, name="admin-invite-fields"),
    path("invite-appearance/preview", admin_views.appearance_preview_view, name="admin-invite-appearance-preview"),
]
