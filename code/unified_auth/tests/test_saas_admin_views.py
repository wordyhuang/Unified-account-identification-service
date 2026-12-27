import json

import pytest

from apps.accounts.models import Tenant

pytestmark = pytest.mark.django_db


class TestSuperadminTenantExtendedFields:
    """T6.1：超管租户列表/详情扩展字段"""

    def test_tenant_list_includes_saas_fields(
        self, api_client, superadmin_headers, tenant_default, staff_user, app
    ):
        tenant_default.source = "self_service"
        tenant_default.contact_email = "owner@example.com"
        tenant_default.contact_phone = "13800138000"
        tenant_default.save(update_fields=["source", "contact_email", "contact_phone"])

        resp = api_client.get("/api/v1/superadmin/tenants", **superadmin_headers)
        assert resp.status_code == 200
        tenants = json.loads(resp.content)["data"]["tenants"]
        item = next(t for t in tenants if t["id"] == tenant_default.id)

        assert item["source"] == "self_service"
        assert item["contact_email"] == "owner@example.com"
        assert item["contact_phone"] == "13800138000"
        assert item["admin_username"] == staff_user.username
        assert item["user_count"] == 1
        assert item["app_count"] == 1
        assert item["quota_usage"]["users"]["used"] == 1
        assert item["quota_usage"]["apps"]["used"] == 1
        assert "limit" in item["quota_usage"]["users"]
        assert item["created_at"]

    def test_tenant_detail_includes_saas_fields(
        self, api_client, superadmin_headers, tenant_default, staff_user, app
    ):
        tenant_default.source = "self_service"
        tenant_default.contact_email = "owner@example.com"
        tenant_default.contact_phone = "13800138000"
        tenant_default.terms_version = "v1.0"
        tenant_default.registered_ip = "203.0.113.10"
        tenant_default.suspend_reason = "违规使用"
        tenant_default.quota_overrides = {"max_apps": 9, "max_users": 30}
        tenant_default.save()

        resp = api_client.get(
            f"/api/v1/superadmin/tenants/{tenant_default.id}", **superadmin_headers
        )
        assert resp.status_code == 200
        data = json.loads(resp.content)["data"]

        assert data["source"] == "self_service"
        assert data["contact_email"] == "owner@example.com"
        assert data["contact_phone"] == "13800138000"
        assert data["admin_username"] == staff_user.username
        assert data["terms_version"] == "v1.0"
        assert data["registered_ip"] == "203.0.113.10"
        assert data["suspend_reason"] == "违规使用"
        assert data["quota_overrides"] == {"max_apps": 9, "max_users": 30}
        assert data["quota_usage"]["apps"] == {"used": 1, "limit": 9}
        assert data["quota_usage"]["users"] == {"used": 1, "limit": 30}

    def test_manual_tenant_defaults(
        self, api_client, superadmin_headers, tenant_b
    ):
        resp = api_client.get(
            f"/api/v1/superadmin/tenants/{tenant_b.id}", **superadmin_headers
        )
        data = json.loads(resp.content)["data"]
        assert data["source"] == Tenant._meta.get_field("source").default
        assert data["admin_username"] == ""
        assert data["user_count"] == 0
        assert data["app_count"] == 0


class TestSuperadminPlatformConfigSaas:
    """T6.3：超管平台配置新增 SaaS 只读分组"""

    def test_config_contains_saas_group(self, api_client, superadmin_headers):
        resp = api_client.get("/api/v1/superadmin/platform-config", **superadmin_headers)
        assert resp.status_code == 200
        groups = json.loads(resp.content)["data"]["configs"]
        saas_group = next((g for g in groups if g["group"] == "SaaS 开放注册"), None)
        assert saas_group is not None
        keys = {item["key"] for item in saas_group["items"]}
        expected_keys = {
            "SAAS_SIGNUP_ENABLED",
            "SAAS_SIGNUP_PHONE_REQUIRED",
            "SAAS_SIGNUP_CAPTCHA_ENABLED",
            "SAAS_SIGNUP_DAILY_SMS_TOTAL",
            "SAAS_FREE_MAX_APPS",
            "SAAS_FREE_MAX_USERS",
            "SAAS_FREE_DAILY_API_CALLS",
            "SAAS_FREE_DAILY_SMS",
            "PLATFORM_TERMS_VERSION",
            "邮件服务状态",
            "平台短信状态",
        }
        assert expected_keys.issubset(keys)
        assert all(isinstance(item["value"], str) for item in saas_group["items"])


class TestAdminPanelTemplatesRender:
    """T6.2/T6.4/T6.5：页面模板渲染包含新增区域"""

    def test_dashboard_has_onboarding_and_quota(self, api_client):
        resp = api_client.get("/admin-panel/dashboard/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "快速上手" in html
        assert "免费版配额使用概览" in html
        assert "/api/v1/admin/onboarding" in html
        assert "/api/v1/admin/tenant-quota" in html

    def test_applications_page_has_empty_and_limit_hint(self, api_client):
        resp = api_client.get("/admin-panel/applications/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "还没有应用" in html
        assert "quota-limit-hint" in html
        assert "tenant-quota" in html

    def test_applications_page_wechat_work_config_guide_is_current(self, api_client):
        resp = api_client.get("/admin-panel/applications/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "以上三项须全部填写后才能发起企业微信登录与企业微信绑定" in html
        assert "WECHAT_WORK_BIND_CALLBACK_URL" in html
        assert "需配置项" in html
        assert "按业务选择接入方式" in html
        assert "扫码登录 redirect_uri" in html
        assert "扫码绑定 redirect_uri" in html
        assert "/api/v1/wework/public/login_sessions" in html
        assert "/api/v1/wework/public/bind_sessions" in html
        assert "/api/v1/wework/self_hosted/callback" in html
        assert "/api/v1/wework/public/token_exchanges" in html
        assert "document/apis/API_06_WEWORK.md" in html
        assert "document/apis/API_01_AUTH.md" in html
        assert "document/apis/API_03_ADMIN.md" in html
        assert ".wechat-guide-tabs .el-tabs__content { height: 420px; overflow-y: auto;" in html

    def test_users_page_has_empty_and_limit_hint(self, api_client):
        resp = api_client.get("/admin-panel/users/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "还没有用户" in html
        assert "quota-limit-hint" in html
        assert "tenant-quota" in html

    def test_superadmin_tenants_page_has_suspend_resume_and_detail(self, api_client):
        resp = api_client.get("/admin-panel/superadmin/tenants/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "租户详情" in html
        assert "/suspend" in html
        assert "/resume" in html
        assert "租户配额覆盖" in html
        assert "自助注册" in html
