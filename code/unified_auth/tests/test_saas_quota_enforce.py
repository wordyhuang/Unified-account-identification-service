import json

import pytest
from django.core.cache import cache
from django.test.utils import override_settings

from apps.accounts.models import User
from apps.accounts.wechat_work_service import _create_user_and_social
from apps.applications.models import Application
from apps.invites.models import InviteCode
from common.errors import BusinessError, ErrorCode

pytestmark = pytest.mark.django_db


def _auth_url(path, app_token):
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}access_token={app_token}"


def _assert_quota_exceeded(resp, quota_key):
    assert resp.status_code == 403, resp.content.decode("utf-8")
    data = json.loads(resp.content)
    assert data["code"] == ErrorCode.QUOTA_EXCEEDED
    assert data["data"]["quota_key"] == quota_key
    assert "limit" in data["data"]
    assert "current" in data["data"]


class TestAppQuotaEnforce:
    """T5.1：应用数量配额拦截"""

    @override_settings(SAAS_FREE_MAX_APPS=1)
    def test_create_app_blocked_at_limit(
        self, api_client, tenant_default, staff_user, app, staff_auth_headers
    ):
        resp = api_client.post(
            "/api/v1/admin/applications",
            {"name": "超额应用"},
            content_type="application/json",
            **staff_auth_headers,
        )
        _assert_quota_exceeded(resp, "max_apps")
        assert Application.objects.filter(tenant=tenant_default).count() == 1

    @override_settings(SAAS_FREE_MAX_APPS=2)
    def test_create_app_allowed_under_limit(
        self, api_client, tenant_default, staff_user, app, staff_auth_headers
    ):
        resp = api_client.post(
            "/api/v1/admin/applications",
            {"name": "第二个应用"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 201
        assert json.loads(resp.content)["code"] == 0

    @override_settings(SAAS_FREE_MAX_APPS=1)
    def test_tenant_quota_overrides_platform_default(
        self, api_client, tenant_default, staff_user, app, staff_auth_headers
    ):
        tenant_default.quota_overrides = {"max_apps": 3}
        tenant_default.save(update_fields=["quota_overrides"])

        resp = api_client.post(
            "/api/v1/admin/applications",
            {"name": "覆盖配额应用"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 201
        assert json.loads(resp.content)["code"] == 0


class TestUserQuotaEnforce:
    """T5.1：用户数量配额拦截（管理端创建/导入、开放 API、邀请注册）"""

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_admin_create_user_blocked(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        resp = api_client.post(
            "/api/v1/admin/users",
            {"username": "quota_new_user", "password": "test1234", "user_type": "internal"},
            content_type="application/json",
            **staff_auth_headers,
        )
        _assert_quota_exceeded(resp, "max_users")
        assert not User.objects.filter(username="quota_new_user").exists()

    @override_settings(SAAS_FREE_MAX_USERS=2)
    def test_admin_create_user_allowed(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        resp = api_client.post(
            "/api/v1/admin/users",
            {"username": "quota_ok_user", "password": "test1234", "user_type": "internal"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 201
        assert json.loads(resp.content)["code"] == 0

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_tenant_quota_overrides_platform_default(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        tenant_default.quota_overrides = {"max_users": 5}
        tenant_default.save(update_fields=["quota_overrides"])

        resp = api_client.post(
            "/api/v1/admin/users",
            {"username": "quota_override_user", "password": "test1234", "user_type": "internal"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 201
        assert json.loads(resp.content)["code"] == 0

    @override_settings(SAAS_FREE_MAX_USERS=2)
    def test_import_users_rejected_when_exceeds_quota(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        csv_content = "用户名,密码\nimport_over_1,test1234\nimport_over_2,test1234\n"
        resp = api_client.post(
            "/api/v1/admin/users/import",
            {"csv_content": csv_content},
            content_type="application/json",
            **staff_auth_headers,
        )
        _assert_quota_exceeded(resp, "max_users")
        assert not User.objects.filter(username__startswith="import_over_").exists()

    @override_settings(SAAS_FREE_MAX_USERS=2)
    def test_import_users_allowed_within_quota(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        csv_content = "用户名,密码\nimport_ok_1,test1234\n"
        resp = api_client.post(
            "/api/v1/admin/users/import",
            {"csv_content": csv_content},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["created"] == 1

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_open_api_create_user_blocked(
        self, api_client, tenant_default, staff_user, app_with_all_perms, app_headers
    ):
        resp = api_client.post(
            "/api/v1/open/users",
            {"username": "open_quota_user", "password": "pass1234", "user_type": "internal"},
            content_type="application/json",
            **app_headers,
        )
        _assert_quota_exceeded(resp, "max_users")
        assert not User.objects.filter(username="open_quota_user").exists()

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_invite_register_blocked(
        self, api_client, tenant_default, staff_user
    ):
        invite_code = InviteCode.objects.create(
            tenant=tenant_default,
            code="q" * 32,
            short_code="quot1234",
            user_type="external",
        )
        resp = api_client.post(
            f"/api/v1/public/invite/{invite_code.code}/register",
            {"username": "invited_quota_user", "password": "pass123456"},
            content_type="application/json",
        )
        _assert_quota_exceeded(resp, "max_users")
        assert not User.objects.filter(username="invited_quota_user").exists()
        invite_code.refresh_from_db()
        assert invite_code.used_count == 0


class TestAutoCreateUserQuotaEnforce:
    """T5.1：登录自动建号超限阻断，已有用户登录不受影响"""

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_sms_login_auto_create_blocked(
        self, api_client, tenant_default, staff_user, app_access_token
    ):
        cache.set("sms:13900139000", "123456", timeout=300)
        resp = api_client.post(
            _auth_url("/api/v1/auth/sms/login", app_access_token),
            {"phone": "13900139000", "code": "123456"},
            content_type="application/json",
        )
        _assert_quota_exceeded(resp, "max_users")
        assert not User.objects.filter(phone="13900139000").exists()

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_sms_login_existing_user_allowed(
        self, api_client, tenant_default, staff_user, app_access_token
    ):
        staff_user.phone = "13900139000"
        staff_user.save(update_fields=["phone"])
        cache.set("sms:13900139000", "123456", timeout=300)

        resp = api_client.post(
            _auth_url("/api/v1/auth/sms/login", app_access_token),
            {"phone": "13900139000", "code": "123456"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["user_id"] == staff_user.id
        assert data["data"]["is_new"] is False

    @override_settings(MOCK_ENABLED=True, SAAS_FREE_MAX_USERS=1)
    def test_social_login_auto_create_blocked(
        self, api_client, tenant_default, staff_user, app_access_token
    ):
        resp = api_client.post(
            _auth_url("/api/v1/auth/social/login", app_access_token),
            {"provider": "wechat_mp", "code": "mock_code"},
            content_type="application/json",
        )
        _assert_quota_exceeded(resp, "max_users")

    @override_settings(SAAS_FREE_MAX_USERS=1)
    def test_wechat_work_auto_create_blocked(
        self, tenant_default, staff_user
    ):
        with pytest.raises(BusinessError) as exc_info:
            _create_user_and_social(
                tenant_default,
                "corp_quota",
                "userid_quota",
                "internal",
                "identity_quota",
                {"name": "企微用户"},
                "snsapi_base",
                "13800138000",
                "ww_openid_quota",
            )
        assert exc_info.value.code == ErrorCode.QUOTA_EXCEEDED
        assert exc_info.value.data["quota_key"] == "max_users"
        assert not User.objects.filter(username__startswith="wechat_work_corp_quota").exists()
