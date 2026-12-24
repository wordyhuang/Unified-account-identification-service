"""用户密码修改页：应用配置、改密入口路由、一次性票据与安全约束测试。"""

from urllib.parse import parse_qs, urlparse

import pytest
from django.test import override_settings

from apps.accounts.models import User
from apps.applications.models import Application
from apps.audit.models import AuditLog
from apps.accounts.password_change import sign_password_change_jump
from common.utils import create_access_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def internal_app(app):
    app.default_access_user_types = ["internal"]
    app.save(update_fields=["default_access_user_types"])
    return app


@pytest.fixture
def custom_app(internal_app):
    internal_app.cors_origins = ["https://pages.example.com"]
    internal_app.password_change_mode = "custom"
    internal_app.password_change_page_url = "https://pages.example.com/password-change"
    internal_app.save(update_fields=["cors_origins", "password_change_mode", "password_change_page_url"])
    return internal_app


def _entry(api_client, app_token, user_headers):
    return api_client.post(
        "/api/v1/auth/me/password/entry?access_token=" + app_token,
        data={},
        content_type="application/json",
        **user_headers,
    )


class TestAdminPasswordChangeConfig:
    def test_create_default_mode_is_builtin(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/applications",
            {"name": "默认改密应用"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 201, resp.content
        data = resp.json()["data"]
        assert data["password_change_mode"] == "builtin"
        assert data["password_change_page_url"] == ""

    @override_settings(DEBUG=True)
    def test_create_custom_requires_url(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/applications",
            {
                "name": "自定义缺地址",
                "cors_origins": ["https://pages.example.com"],
                "password_change_mode": "custom",
            },
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400

    def test_create_custom_url_must_match_cors_origins(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/applications",
            {
                "name": "自定义跨源",
                "cors_origins": ["https://pages.example.com"],
                "password_change_mode": "custom",
                "password_change_page_url": "https://evil.example.com/password-change",
            },
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400

    @override_settings(DEBUG=True)
    def test_create_custom_valid(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/applications",
            {
                "name": "自定义合法",
                "cors_origins": ["https://pages.example.com"],
                "password_change_mode": "custom",
                "password_change_page_url": "https://pages.example.com/password-change",
            },
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 201, resp.content
        data = resp.json()["data"]
        assert data["password_change_mode"] == "custom"
        assert data["password_change_page_url"] == "https://pages.example.com/password-change"

    @override_settings(DEBUG=True)
    def test_update_switches_to_custom(self, api_client, staff_auth_headers, internal_app):
        internal_app.cors_origins = ["https://pages.example.com"]
        internal_app.save(update_fields=["cors_origins"])
        resp = api_client.put(
            f"/api/v1/admin/applications/{internal_app.id}",
            {
                "password_change_mode": "custom",
                "password_change_page_url": "https://pages.example.com/password-change",
            },
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200, resp.content
        internal_app.refresh_from_db()
        assert internal_app.password_change_mode == "custom"
        assert internal_app.password_change_page_url == "https://pages.example.com/password-change"

    def test_update_custom_without_url_rejected(self, api_client, staff_auth_headers, internal_app):
        resp = api_client.put(
            f"/api/v1/admin/applications/{internal_app.id}",
            {"password_change_mode": "custom"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400

    @override_settings(DEBUG=True)
    def test_dynamic_cors_includes_password_change_page_origin(self, custom_app):
        from middlewares.dynamic_cors import allowed_origins

        assert "https://pages.example.com" in allowed_origins()


class TestPasswordChangeEntry:
    def test_entry_builtin(self, api_client, internal_app, app_access_token, normal_app_headers):
        resp = _entry(api_client, app_access_token, normal_app_headers)
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["mode"] == "builtin"
        assert "/password-change" in data["url"]
        ticket = parse_qs(urlparse(data["url"]).query)["ticket"][0]
        assert ticket
        assert data["expires_in"] == 300
        assert resp["Cache-Control"] == "no-store"

    @override_settings(DEBUG=True)
    def test_entry_custom_signed(self, api_client, custom_app, app_access_token, normal_app_headers):
        resp = _entry(api_client, app_access_token, normal_app_headers)
        assert resp.status_code == 200, resp.content
        data = resp.json()["data"]
        assert data["mode"] == "custom"
        parsed = urlparse(data["url"])
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == custom_app.password_change_page_url
        query = parse_qs(parsed.query)
        ticket = query["ticket"][0]
        ts = query["ts"][0]
        assert query["sign"][0] == sign_password_change_jump(custom_app.app_secret, ticket, ts)

    @override_settings(DEBUG=True)
    def test_entry_custom_invalid_url_falls_back_to_builtin(
        self, api_client, custom_app, app_access_token, normal_app_headers
    ):
        custom_app.password_change_page_url = "https://evil.example.com/password-change"
        custom_app.save(update_fields=["password_change_page_url"])
        resp = _entry(api_client, app_access_token, normal_app_headers)
        assert resp.status_code == 200, resp.content
        assert resp.json()["data"]["mode"] == "builtin"

    def test_entry_requires_app_access_token(self, api_client, internal_app, normal_app_headers):
        resp = api_client.post(
            "/api/v1/auth/me/password/entry",
            data={},
            content_type="application/json",
            **normal_app_headers,
        )
        assert resp.status_code == 401

    def test_entry_tenant_mismatch_denied(self, api_client, internal_app, app_b_access_token_fixture, normal_app_headers):
        resp = _entry(api_client, app_b_access_token_fixture, normal_app_headers)
        assert resp.status_code == 403

    def test_entry_user_not_allowed_denied(self, api_client, app, app_access_token, normal_app_headers):
        app.default_access_user_types = ["external"]
        app.save(update_fields=["default_access_user_types"])
        resp = _entry(api_client, app_access_token, normal_app_headers)
        assert resp.status_code == 403

    def test_entry_token_bound_to_other_app_denied(self, api_client, internal_app, tenant_default, app_access_token):
        other_app = Application.objects.create(
            tenant=tenant_default,
            name="同租户另一应用",
            app_key="other_key_001",
            app_secret="other_secret",
            default_access_user_types=["internal"],
        )
        user = User.objects.create_user(
            tenant=tenant_default, username="bound_user", password="test1234", user_type="internal"
        )
        token = create_access_token({
            "user_id": user.id,
            "tenant_id": tenant_default.id,
            "user_type": "internal",
            "app_id": other_app.id,
        })
        resp = _entry(api_client, app_access_token, {"HTTP_AUTHORIZATION": f"Bearer {token}"})
        assert resp.status_code == 403

    def test_entry_allowed_when_must_change_password(self, api_client, internal_app, app_access_token, normal_app_headers, normal_user):
        normal_user.must_change_password = True
        normal_user.save(update_fields=["must_change_password"])
        resp = _entry(api_client, app_access_token, normal_app_headers)
        assert resp.status_code == 200, resp.content


class TestForcedPasswordChangeWithoutOldPassword:
    """must_change_password=true 时改密免原密码"""

    def _exchange_session(self, api_client, app_token, user_headers):
        resp = _entry(api_client, app_token, user_headers)
        assert resp.status_code == 200, resp.content
        ticket = parse_qs(urlparse(resp.json()["data"]["url"]).query)["ticket"][0]
        exchange = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        assert exchange.status_code == 200, exchange.content
        return exchange.json()["data"]

    def test_forced_user_submits_without_old_password(
        self, api_client, internal_app, app_access_token, normal_app_headers, normal_user
    ):
        normal_user.must_change_password = True
        normal_user.save(update_fields=["must_change_password"])
        data = self._exchange_session(api_client, app_access_token, normal_app_headers)
        assert data["must_change_password"] is True

        resp = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": data["session_token"], "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
        assert resp.json()["code"] == 0
        normal_user.refresh_from_db()
        assert normal_user.check_password("newpass8888")
        assert normal_user.must_change_password is False

    def test_normal_user_still_requires_old_password(
        self, api_client, internal_app, app_access_token, normal_app_headers, normal_user
    ):
        data = self._exchange_session(api_client, app_access_token, normal_app_headers)
        assert data["must_change_password"] is False
        resp = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": data["session_token"], "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert resp.json()["message"] == "原密码错误"

    def test_forced_user_wrong_old_password_rejected(
        self, api_client, internal_app, app_access_token, normal_app_headers, normal_user
    ):
        normal_user.must_change_password = True
        normal_user.save(update_fields=["must_change_password"])
        data = self._exchange_session(api_client, app_access_token, normal_app_headers)
        resp = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": data["session_token"], "old_password": "wrong", "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert resp.json()["message"] == "原密码错误"


@pytest.fixture
def app_b_access_token_fixture(app_b):
    return create_access_token({
        "app_id": app_b.id,
        "tenant_id": app_b.tenant_id,
        "token_type": "app",
    })


class TestPasswordChangePublicFlow:
    def _entry_ticket(self, api_client, app_token, user_headers):
        resp = _entry(api_client, app_token, user_headers)
        assert resp.status_code == 200, resp.content
        return parse_qs(urlparse(resp.json()["data"]["url"]).query)["ticket"][0]

    def test_exchange_one_time(self, api_client, internal_app, app_access_token, normal_app_headers, normal_user):
        ticket = self._entry_ticket(api_client, app_access_token, normal_app_headers)
        resp = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
        assert resp["Cache-Control"] == "no-store"
        data = resp.json()["data"]
        assert data["session_token"]
        assert data["username"] == normal_user.username
        assert data["app_name"] == internal_app.name
        assert data["expires_in"] == 300

        again = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        assert again.status_code == 400

    def test_exchange_invalid_ticket(self, api_client):
        resp = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": "not-exist"},
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_full_submit_flow_and_audit(self, api_client, internal_app, app_access_token, normal_app_headers, normal_user):
        ticket = self._entry_ticket(api_client, app_access_token, normal_app_headers)
        exchange = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        session_token = exchange.json()["data"]["session_token"]

        wrong = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "bad-password", "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert wrong.status_code == 400
        assert wrong.json()["message"] == "原密码错误"

        resp = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "test1234", "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
        assert resp.json()["code"] == 0
        assert resp["Cache-Control"] == "no-store"

        normal_user.refresh_from_db()
        assert normal_user.check_password("newpass8888")
        assert normal_user.must_change_password is False

        log = AuditLog.objects.filter(action="auth.password.change", actor_id=normal_user.id).first()
        assert log is not None
        assert log.detail["source"] == "password_change_page"
        assert log.detail["app_id"] == internal_app.id

        replay = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "newpass8888", "new_password": "anotherpass99"},
            content_type="application/json",
        )
        assert replay.status_code == 401
        assert replay.json()["code"] == -10706

    def test_old_password_attempt_limit(self, api_client, internal_app, app_access_token, normal_app_headers):
        ticket = self._entry_ticket(api_client, app_access_token, normal_app_headers)
        session_token = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        ).json()["data"]["session_token"]

        for i in range(4):
            resp = api_client.post(
                "/api/v1/public/password-change/submit",
                {"session_token": session_token, "old_password": "wrong-pass", "new_password": "newpass8888"},
                content_type="application/json",
            )
            assert resp.status_code == 400

        fifth = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "wrong-pass", "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert fifth.status_code == 429
        assert fifth.json()["code"] == -10401

        after = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "test1234", "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert after.status_code == 401

    def test_submit_invalid_session(self, api_client):
        resp = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": "bad-session", "old_password": "x", "new_password": "newpass8888"},
            content_type="application/json",
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == -10706

    def test_submit_short_password_rejected(self, api_client, internal_app, app_access_token, normal_app_headers):
        ticket = self._entry_ticket(api_client, app_access_token, normal_app_headers)
        session_token = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        ).json()["data"]["session_token"]
        resp = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "test1234", "new_password": "short"},
            content_type="application/json",
        )
        assert resp.status_code == 400


class TestAdminPasswordChangeEntry:
    def test_admin_entry_returns_builtin_page(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/me/password/entry",
            {},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200, resp.content
        data = resp.json()["data"]
        assert data["mode"] == "builtin"
        assert "/password-change" in data["url"]
        assert parse_qs(urlparse(data["url"]).query)["ticket"][0]
        assert resp["Cache-Control"] == "no-store"

    def test_admin_full_password_change_flow(self, api_client, staff_auth_headers, staff_user):
        entry = api_client.post(
            "/api/v1/admin/me/password/entry",
            {},
            content_type="application/json",
            **staff_auth_headers,
        )
        ticket = parse_qs(urlparse(entry.json()["data"]["url"]).query)["ticket"][0]
        exchange = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        assert exchange.status_code == 200, exchange.content
        assert exchange.json()["data"]["app_name"] == "管理后台"
        session_token = exchange.json()["data"]["session_token"]

        submit = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session_token, "old_password": "test1234", "new_password": "adminNew888"},
            content_type="application/json",
        )
        assert submit.status_code == 200, submit.content
        staff_user.refresh_from_db()
        assert staff_user.check_password("adminNew888")

        log = AuditLog.objects.filter(action="auth.password.change", actor_id=staff_user.id).first()
        assert log is not None
        assert log.detail["source"] == "admin_panel"
        assert log.detail["app_id"] is None

    def test_admin_entry_unauthenticated(self, api_client):
        resp = api_client.post("/api/v1/admin/me/password/entry", {}, content_type="application/json")
        assert resp.status_code == 401

    def test_superadmin_cannot_use_admin_entry(self, api_client, superadmin_headers):
        resp = api_client.post(
            "/api/v1/admin/me/password/entry",
            {},
            content_type="application/json",
            **superadmin_headers,
        )
        assert resp.status_code == 403


class TestAdminMustChangePassword:
    """管理员被重置密码后：管理端登录返回标志，改密前接口被拦截，改密后恢复"""

    def test_admin_login_flag_and_interception_until_changed(self, api_client, staff_user):
        staff_user.must_change_password = True
        staff_user.save(update_fields=["must_change_password"])

        login = api_client.post(
            "/api/v1/admin/login",
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        assert login.status_code == 200, login.content
        login_data = login.json()["data"]
        assert login_data["must_change_password"] is True
        headers = {"HTTP_AUTHORIZATION": f"Bearer {login_data['access_token']}"}

        # 强制改密状态下，白名单外的管理端接口返回 403 / -10104
        blocked = api_client.get("/api/v1/admin/stats", **headers)
        assert blocked.status_code == 403
        assert blocked.json()["code"] == -10104

        # 改密入口仍放行，且携带 return_url 返回原页面
        entry = api_client.post(
            "/api/v1/admin/me/password/entry",
            {"return_url": "/admin-panel/dashboard/"},
            content_type="application/json",
            **headers,
        )
        assert entry.status_code == 200, entry.content
        ticket = parse_qs(urlparse(entry.json()["data"]["url"]).query)["ticket"][0]

        exchange = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        assert exchange.status_code == 200, exchange.content
        session = exchange.json()["data"]
        assert session["must_change_password"] is True
        assert session["return_url"] == "/admin-panel/dashboard/"

        submit = api_client.post(
            "/api/v1/public/password-change/submit",
            {"session_token": session["session_token"], "new_password": "adminNew888"},
            content_type="application/json",
        )
        assert submit.status_code == 200, submit.content

        staff_user.refresh_from_db()
        assert staff_user.must_change_password is False
        assert staff_user.check_password("adminNew888")

        # 改密后原 Token 直接恢复访问
        allowed = api_client.get("/api/v1/admin/stats", **headers)
        assert allowed.status_code == 200
        assert allowed.json()["code"] == 0


class TestPasswordChangeReturnUrl:
    def _exchange_return_url(self, api_client, entry_resp):
        ticket = parse_qs(urlparse(entry_resp.json()["data"]["url"]).query)["ticket"][0]
        resp = api_client.post(
            "/api/v1/public/password-change/exchange",
            {"ticket": ticket},
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
        return resp.json()["data"]["return_url"]

    def test_admin_relative_return_url_kept(self, api_client, staff_auth_headers):
        entry = api_client.post(
            "/api/v1/admin/me/password/entry",
            {"return_url": "/admin-panel/users/?tab=1"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert entry.status_code == 200, entry.content
        assert self._exchange_return_url(api_client, entry) == "/admin-panel/users/?tab=1"

    def test_admin_external_return_url_dropped(self, api_client, staff_auth_headers):
        entry = api_client.post(
            "/api/v1/admin/me/password/entry",
            {"return_url": "https://evil.example.com/phish"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert entry.status_code == 200, entry.content
        assert self._exchange_return_url(api_client, entry) == ""

    def test_admin_protocol_relative_return_url_dropped(self, api_client, staff_auth_headers):
        entry = api_client.post(
            "/api/v1/admin/me/password/entry",
            {"return_url": "//evil.example.com/phish"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert entry.status_code == 200, entry.content
        assert self._exchange_return_url(api_client, entry) == ""

    @override_settings(DEBUG=True)
    def test_app_return_url_whitelist(self, api_client, custom_app, app_access_token, normal_app_headers):
        ok = _entry_with_body(
            api_client,
            app_access_token,
            normal_app_headers,
            {"return_url": "https://pages.example.com/app/home"},
        )
        assert ok.status_code == 200, ok.content
        assert self._exchange_return_url(api_client, ok) == "https://pages.example.com/app/home"

        bad = _entry_with_body(
            api_client,
            app_access_token,
            normal_app_headers,
            {"return_url": "https://evil.example.com/app/home"},
        )
        assert bad.status_code == 200, bad.content
        assert self._exchange_return_url(api_client, bad) == ""

    @override_settings(DEBUG=True)
    def test_app_relative_return_url_kept(self, api_client, custom_app, app_access_token, normal_app_headers):
        ok = _entry_with_body(
            api_client,
            app_access_token,
            normal_app_headers,
            {"return_url": "/settings/security"},
        )
        assert ok.status_code == 200, ok.content
        assert self._exchange_return_url(api_client, ok) == "/settings/security"


def _entry_with_body(api_client, app_token, user_headers, body):
    return api_client.post(
        "/api/v1/auth/me/password/entry?access_token=" + app_token,
        data=body,
        content_type="application/json",
        **user_headers,
    )


class TestPasswordChangePageView:
    def test_page_rendered_with_security_headers(self, api_client):
        resp = api_client.get("/password-change?ticket=abc")
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        html = resp.content.decode("utf-8")
        assert '<meta charset="UTF-8">' in html
        assert "修改密码" in html
        assert "no-referrer" in html

    def test_page_requires_no_login(self, api_client):
        resp = api_client.get("/password-change")
        assert resp.status_code == 200
