from django.contrib import admin
from django.urls import path, include, re_path
from django.shortcuts import render
from django.http import HttpResponseRedirect, JsonResponse
from django.views import defaults
from common.errors import ErrorCode
from common.response import api_response, is_api_path
from apps.admin_panel import views as admin_views
from apps.invites import views as invites_views
from apps.accounts import views as accounts_views
from apps.accounts import wechat_work_pending_views
from apps.saas import views as saas_views
from apps.wework import bind_views as wework_bind_views
from apps.wework import public_views as wework_public_views


def admin_panel_index(request):
    return HttpResponseRedirect("/admin-panel/dashboard/")


def admin_panel_page(request, template):
    """管理后台页面视图：仅渲染模板，认证守卫在前端（common.js requireAuth）"""
    return render(request, "admin_panel/{}.html".format(template))


# 管理后台多页路由：页面路径 → 模板名（不含扩展名）
ADMIN_PANEL_ROUTES = [
    ("login/", "login", "admin-panel-login"),
    ("dashboard/", "dashboard", "admin-panel-dashboard"),
    ("users/", "users", "admin-panel-users"),
    ("applications/", "applications", "admin-panel-applications"),
    ("roles/", "roles", "admin-panel-roles"),
    ("departments/", "departments", "admin-panel-departments"),
    ("audit/", "audit", "admin-panel-audit"),
    ("system-settings/", "system_settings", "admin-panel-system-settings"),
    ("code-center/", "code_center", "admin-panel-code-center"),
    ("registration-reviews/", "registration_reviews", "admin-panel-registration-reviews"),
    ("superadmin/dashboard/", "superadmin_dashboard", "admin-panel-superadmin-dashboard"),
    ("superadmin/tenants/", "superadmin_tenants", "admin-panel-superadmin-tenants"),
    ("superadmin/audit/", "superadmin_audit", "admin-panel-superadmin-audit"),
    ("superadmin/report/", "superadmin_report", "admin-panel-superadmin-report"),
    ("superadmin/api-stats/", "superadmin_api_stats", "admin-panel-superadmin-api-stats"),
    ("superadmin/config/", "superadmin_config", "admin-panel-superadmin-config"),
    ("superadmin/workdesktop-version/", "superadmin_workdesktop_version", "admin-panel-superadmin-workdesktop-version"),
]


def favicon_view(request):
    return HttpResponseRedirect("/static/admin_panel/favicon.svg")


def api_not_found(request):
    """未匹配的 API 路径统一返回带错误码的 JSON"""
    return JsonResponse(api_response(ErrorCode.PARAM_INVALID, message="接口不存在"), status=404)


def server_error(request):
    """未捕获异常兜底：API 路径返回带错误码的 JSON"""
    if is_api_path(request.path):
        return JsonResponse(api_response(ErrorCode.INTERNAL_ERROR), status=500)
    return defaults.server_error(request)


handler500 = server_error


# 自助凭证码公开页面 + 短链（无需登录，认证守卫在页面 JS 侧校验码有效性）
urlpatterns = [
    path('favicon.ico', favicon_view),
    path('admin/', admin.site.urls),
    path('admin-panel/', admin_panel_index, name="admin-panel"),
] + [
    path('admin-panel/' + route, admin_panel_page, {"template": template}, name=name)
    for route, template, name in ADMIN_PANEL_ROUTES
] + [
    path('invite/<str:code>', invites_views.invite_page, name="invite-page"),
    path('profile-completion/<str:code>', invites_views.completion_page, name="completion-page"),
    path('wecom-login/choice', wechat_work_pending_views.pending_login_choice_page, name="wecom-login-choice-page"),
    path('wecom-bind/result', invites_views.wecom_bind_result_page, name="wecom-bind-result"),
    path('wecom-bind/confirm', wework_public_views.bind_confirm_page, name="wecom-bind-confirm"),
    path('wecom-bind/error', wework_public_views.bind_error_page, name="wecom-bind-error"),
    path('wecom-bind/<str:code>', invites_views.wecom_bind_page, name="wecom-bind-page"),
    path('s/<str:short_code>', invites_views.short_link, name="invite-short-link"),
    path('appearance-preview/<str:token>', invites_views.appearance_preview_page, name="appearance-preview"),
    path('password-change', accounts_views.password_change_page, name="password-change-page"),
    path('wework/bind', wework_bind_views.bind_page, name="wework-bind-page"),
    path('wework/bind/verify/password', wework_bind_views.bind_verify_password, name="wework-bind-verify-password"),
    path('wework/bind/sms/send', wework_bind_views.bind_sms_send, name="wework-bind-sms-send"),
    path('wework/bind/verify/sms', wework_bind_views.bind_verify_sms, name="wework-bind-verify-sms"),
    path('wework/bind/start', wework_bind_views.bind_start, name="wework-bind-start"),
    path('wework/bind/callback', wework_bind_views.bind_callback, name="wework-bind-callback"),
    path('signup', saas_views.signup_page, name="platform-signup-page"),
    path('terms', saas_views.terms_page, name="platform-terms-page"),
    path('privacy', saas_views.privacy_page, name="platform-privacy-page"),
] + [
    path('api/v1/auth/', include('apps.accounts.urls')),
    path('api/v1/wework/', include('apps.wework.urls')),
    path('api/v1/open/', include('apps.openapi.urls')),
    path('api/v1/public/', include('apps.invites.urls_public')),
    path('api/v1/public/', include('apps.accounts.urls_public')),
    path('api/v1/public/', include('apps.saas.urls_public')),
    path('oauth/', include('apps.oauth2.urls')),
    path('api/v1/admin/', include('apps.admin_panel.urls')),
    path('api/v1/admin/', include('apps.tags.urls')),
    path('api/v1/admin/', include('apps.invites.urls_admin')),
    path('api/v1/superadmin/global-stats', admin_views.superadmin_global_stats, name="superadmin-global-stats"),
    path('api/v1/superadmin/platform-config', admin_views.superadmin_platform_config, name="superadmin-platform-config"),
    path('api/v1/superadmin/tenants', admin_views.superadmin_tenants_view, name="superadmin-tenants"),
    path('api/v1/superadmin/tenants/<int:tenant_id>', admin_views.superadmin_tenant_detail_view, name="superadmin-tenant-detail"),
    path('api/v1/superadmin/tenants/<int:tenant_id>/suspend', admin_views.superadmin_tenant_suspend_view, name="superadmin-tenant-suspend"),
    path('api/v1/superadmin/tenants/<int:tenant_id>/resume', admin_views.superadmin_tenant_resume_view, name="superadmin-tenant-resume"),
    path('api/v1/superadmin/impersonate/<int:tenant_id>', admin_views.superadmin_impersonate, name="superadmin-impersonate"),
    path('api/v1/superadmin/impersonate/exit', admin_views.superadmin_impersonate_exit, name="superadmin-impersonate-exit"),
    path('api/v1/superadmin/audit-logs', admin_views.superadmin_audit_logs_view, name="superadmin-audit-logs"),
    path('api/v1/superadmin/audit-logs/export', admin_views.audit_logs_export_view, name="superadmin-audit-logs-export"),
    path('api/v1/superadmin/api-stats', admin_views.superadmin_api_stats_view, name="superadmin-api-stats"),
    path('api/v1/superadmin/stats/tenant-growth', admin_views.superadmin_tenant_growth_view, name="superadmin-stats-tenant-growth"),
    path('api/v1/superadmin/stats/tenant-activity-ranking', admin_views.superadmin_tenant_activity_ranking_view, name="superadmin-stats-tenant-activity-ranking"),
    path('api/v1/superadmin/stats/global-user-growth', admin_views.superadmin_global_user_growth_view, name="superadmin-stats-global-user-growth"),
    path('api/v1/superadmin/stats/global-login-trend', admin_views.superadmin_global_login_trend_view, name="superadmin-stats-global-login-trend"),
    path('api/v1/superadmin/stats/global-login-distribution', admin_views.superadmin_global_login_distribution_view, name="superadmin-stats-global-login-distribution"),
    path('api/v1/superadmin/stats/app-call-ranking', admin_views.superadmin_app_call_ranking_view, name="superadmin-stats-app-call-ranking"),
    path('api/v1/superadmin/report/tenants', admin_views.superadmin_report_tenants, name="superadmin-report-tenants"),
    path('api/v1/superadmin/report/apps', admin_views.superadmin_report_apps, name="superadmin-report-apps"),
    path('api/v1/superadmin/report/endpoint-stats', admin_views.superadmin_report_endpoint_stats, name="superadmin-report-endpoint-stats"),
    path('api/v1/superadmin/workdesktop-version', admin_views.workdesktop_version_view, name="superadmin-workdesktop-version"),
    path('api/v1/superadmin/workdesktop-version/install', admin_views.workdesktop_version_install_view, name="superadmin-workdesktop-version-install"),
    re_path(r"^api/.*$", api_not_found, name="api-not-found"),
]
