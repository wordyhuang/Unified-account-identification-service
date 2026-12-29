import json

import pytest
from django.test import Client
from django.test.utils import override_settings

from apps.oauth2.utils import generate_auth_code
from common.errors import ErrorCode

pytestmark = pytest.mark.django_db

OAUTH_CALLBACK = "http://example.com/callback"


def _auth_url(path, app_token):
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}access_token={app_token}"


def _disable(tenant):
    tenant.status = False
    tenant.save(update_fields=["status"])


def _enable(tenant):
    tenant.status = True
    tenant.save(update_fields=["status"])


def _bearer(token):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


def _admin_login(client, username="staff_user", password="test1234"):
    return client.post(
        "/api/v1/admin/login",
        {"username": username, "password": password},
        content_type="application/json",
    )


class TestLoginEntriesRejectDisabledTenant:
    """T4.1：租户停用后全部登录入口拒绝，恢复后可正常登录"""

    def test_admin_login_cache_unavailable_returns_503(self, api_client, tenant_default, staff_user):
        with override_settings(ALLOW_LOCAL_SECURITY_CACHE=False):
            resp = _admin_login(api_client)
        assert resp.status_code == 503
        body = json.loads(resp.content)
        assert "缓存" in body["message"]

    def test_admin_login_rejected_then_restored(self, api_client, tenant_default, staff_user):
        _disable(tenant_default)

        resp = _admin_login(api_client)
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

        _enable(tenant_default)
        resp = _admin_login(api_client)
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["access_token"]

    def test_password_login_rejected(self, api_client, tenant_default, staff_user, app_access_token):
        _disable(tenant_default)

        resp = api_client.post(
            _auth_url("/api/v1/auth/login", app_access_token),
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_sms_login_rejected(self, api_client, tenant_default, app_access_token):
        from django.core.cache import cache

        _disable(tenant_default)
        cache.set("sms:13900139000", "123456", timeout=300)

        resp = api_client.post(
            _auth_url("/api/v1/auth/sms/login", app_access_token),
            {"phone": "13900139000", "code": "123456"},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    @override_settings(MOCK_ENABLED=True)
    def test_social_login_rejected(self, api_client, tenant_default, app_access_token):
        _disable(tenant_default)

        resp = api_client.post(
            _auth_url("/api/v1/auth/social/login", app_access_token),
            {"provider": "wechat_mp", "code": "mock_code"},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    @override_settings(MOCK_ENABLED=True)
    def test_wechat_login_rejected(self, api_client, tenant_default, app_access_token):
        _disable(tenant_default)

        resp = api_client.post(
            _auth_url("/api/v1/auth/wechat/login", app_access_token),
            {"code": "mock_code"},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_refresh_rejected(self, api_client, tenant_default, staff_user):
        login_resp = _admin_login(api_client)
        login_data = json.loads(login_resp.content)
        assert login_data["code"] == 0
        refresh_token = login_data["data"]["refresh_token"]

        _disable(tenant_default)

        resp = api_client.post(
            "/api/v1/auth/token/refresh",
            {"refresh_token": refresh_token},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED


class TestExistingTokensRejectedWhenTenantDisabled:
    """T4.2：租户停用后存量 Token 在管理 API、用户 API、开放 API 均被拒绝"""

    def test_auth_api_rejected(self, api_client, tenant_default, staff_user, app_access_token):
        login_resp = api_client.post(
            _auth_url("/api/v1/auth/login", app_access_token),
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        login_data = json.loads(login_resp.content)
        assert login_data["code"] == 0
        user_token = login_data["data"]["token"]

        me_url = _auth_url("/api/v1/auth/me", app_access_token)
        resp = api_client.get(me_url, **_bearer(user_token))
        assert resp.status_code == 200

        _disable(tenant_default)

        resp = api_client.get(me_url, **_bearer(user_token))
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_admin_api_rejected(self, api_client, tenant_default, staff_auth_headers):
        resp = api_client.get("/api/v1/admin/users", **staff_auth_headers)
        assert resp.status_code == 200

        _disable(tenant_default)

        resp = api_client.get("/api/v1/admin/users", **staff_auth_headers)
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_open_api_signature_rejected(
        self, api_client, tenant_default, app_with_all_perms, app_headers
    ):
        resp = api_client.get("/api/v1/open/users", **app_headers)
        assert resp.status_code == 200

        _disable(tenant_default)

        resp = api_client.get("/api/v1/open/users", **app_headers)
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_open_api_url_access_token_rejected(
        self, api_client, tenant_default, app_access_token
    ):
        _disable(tenant_default)

        resp = api_client.get(f"/api/v1/open/users?access_token={app_access_token}")
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_open_token_endpoint_rejected(self, api_client, tenant_default, app):
        _disable(tenant_default)

        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": app.app_key, "app_secret": app.app_secret},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_auth_entry_with_app_access_token_rejected(
        self, api_client, tenant_default, staff_user, app_access_token
    ):
        _disable(tenant_default)

        resp = api_client.post(
            _auth_url("/api/v1/auth/login", app_access_token),
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_token_verify_reports_invalid_for_disabled_tenant(
        self, api_client, tenant_default, staff_user, app_access_token,
        app_with_all_perms, app_headers,
    ):
        login_resp = api_client.post(
            _auth_url("/api/v1/auth/login", app_access_token),
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        user_token = json.loads(login_resp.content)["data"]["token"]

        _disable(tenant_default)

        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": user_token},
            content_type="application/json",
            **app_headers,
        )
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["valid"] is False

    def test_superadmin_api_not_affected(
        self, api_client, tenant_default, superadmin_headers
    ):
        _disable(tenant_default)

        resp = api_client.get("/api/v1/superadmin/tenants", **superadmin_headers)
        assert resp.status_code == 200
        assert json.loads(resp.content)["code"] == 0


class TestOAuth2RejectsDisabledTenant:
    """T4.2：租户停用后 OAuth2 授权与换取 Token 全部拒绝"""

    def _prepare_app(self, app):
        app.callback_urls = [OAUTH_CALLBACK]
        app.save(update_fields=["callback_urls"])
        return app

    def test_authorize_rejected(self, api_client, tenant_default, app):
        self._prepare_app(app)
        _disable(tenant_default)

        resp = api_client.get(
            f"/oauth/authorize?app_id={app.id}"
            f"&redirect_uri={OAUTH_CALLBACK}&response_type=code"
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_authorize_confirm_rejected(self, api_client, tenant_default, app, staff_user):
        self._prepare_app(app)
        api_client.force_login(staff_user)
        resp = api_client.get(
            f"/oauth/authorize?app_id={app.id}"
            f"&redirect_uri={OAUTH_CALLBACK}&response_type=code"
        )
        assert resp.status_code == 200

        _disable(tenant_default)

        resp = api_client.post("/oauth/authorize/confirm")
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_oauth_login_page_post_rejected(self, tenant_default, app, staff_user):
        client = Client()
        session = client.session
        session["oauth_app_id"] = app.id
        session.save()
        _disable(tenant_default)

        resp = client.post(
            "/oauth/login",
            {"username": "staff_user", "password": "test1234", "next": "/"},
        )
        assert resp.status_code == 403
        assert "租户已停用" in resp.content.decode("utf-8")

    def test_token_exchange_rejected(self, api_client, tenant_default, app, staff_user):
        self._prepare_app(app)
        auth_code = generate_auth_code(app, staff_user, OAUTH_CALLBACK, "state")

        _disable(tenant_default)

        resp = api_client.post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": auth_code.code,
                "app_id": app.id,
                "app_secret": app.app_secret,
                "redirect_uri": OAUTH_CALLBACK,
            },
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED
