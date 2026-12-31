import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.core.cache import cache
from django.utils import timezone

from apps.accounts import wechat_work_utils as wtu
from apps.accounts.models import SocialAccount, User, WeChatWorkAuthState, WeChatWorkBindTicket
from apps.applications.models import Application
from apps.audit.models import AuditLog
from apps.invites.models import WeChatWorkBindCode
from common.errors import ErrorCode

CORPID = "ww1234567890"
AGENTID = "1000002"
WW_SECRET = "ww_secret_abc"
ADMIN_API = "/api/v1/admin/wechat-work-bind-codes"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="企微应用",
        app_key="wecomkey001",
        app_secret="wecom_app_secret",
        callback_urls=["https://app.example.com/wework/callback"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WW_SECRET,
        wechat_work_login_enabled=True,
    )


@pytest.fixture
def ww_app_b(tenant_b):
    return Application.objects.create(
        tenant=tenant_b,
        name="B企业企微应用",
        app_key="wecomkey002",
        app_secret="wecom_app_secret_b",
        wechat_work_corpid="ww_b_corpid",
        wechat_work_agentid="2000002",
        wechat_work_secret="ww_secret_b",
        wechat_work_login_enabled=True,
    )


def _make_code(tenant, app, user=None, mode="single", **overrides):
    data = {
        "tenant": tenant,
        "app": app,
        "user": user,
        "code": "w" * 32,
        "short_code": "wcom1234",
        "mode": mode,
        "max_uses": 1 if mode == "single" else None,
        "expires_at": (
            timezone.now() + timedelta(hours=24) if mode == "single" else None
        ),
        "status": 1,
        "remark": "测试绑定码",
    }
    data.update(overrides)
    return WeChatWorkBindCode.objects.create(**data)


@pytest.fixture
def single_code(tenant_default, ww_app, normal_user):
    return _make_code(tenant_default, ww_app, user=normal_user, mode="single")


@pytest.fixture
def shared_code(tenant_default, ww_app):
    return _make_code(
        tenant_default, ww_app, mode="shared", code="s" * 32, short_code="wcoms001",
        max_uses=10,
    )


class FakeWeChat:
    def __init__(self, userinfo=None):
        self.userinfo = userinfo or {"errcode": 0, "userid": "zhangsan"}

    @staticmethod
    def _resp(payload):
        class Resp:
            def json(self):
                return payload

        return Resp()

    def get(self, url, params=None, timeout=None):
        if url.endswith("/cgi-bin/gettoken"):
            return self._resp({"errcode": 0, "access_token": "mock_token", "expires_in": 7200})
        if url.endswith("/cgi-bin/auth/getuserinfo"):
            return self._resp(self.userinfo)
        if url.endswith("/cgi-bin/user/get"):
            return self._resp({"errcode": 0})
        if url.endswith("/cgi-bin/corp/get_corp_info"):
            return self._resp({"errcode": 0, "corp_name": "测试企业"})
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, params=None, json=None, timeout=None):
        return self._resp({"errcode": 0})


def _patch_wechat(monkeypatch, userinfo=None):
    fake = FakeWeChat(userinfo=userinfo)
    monkeypatch.setattr(wtu.requests, "get", fake.get)
    monkeypatch.setattr(wtu.requests, "post", fake.post)
    return fake


class TestCodeCenterPage:
    def test_code_center_page_renders_wecom_module(self, api_client):
        resp = api_client.get("/admin-panel/code-center/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "企业微信绑定码" in html
        assert "/api/v1/admin/wechat-work-bind-codes" in html
        assert "wecomAppOptions" in html


# ==================== 管理端 CRUD ====================


class TestWechatWorkBindCodeAdmin:
    def test_create_single_code(self, api_client, staff_auth_headers, tenant_default, ww_app, normal_user):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "single", "user_id": normal_user.id, "app_id": ww_app.id, "remark": "客服企微绑定"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["mode"] == "single"
        assert data["user_id"] == normal_user.id
        assert data["username"] == normal_user.username
        assert data["app_id"] == ww_app.id
        assert data["app_corpid"] == CORPID
        assert data["status"] == 1
        assert data["used_count"] == 0
        assert data["max_uses"] == 1
        assert data["expires_at"] is not None
        assert data["username_masked"] and "*" in data["username_masked"]
        assert data["username_masked"] != normal_user.username
        assert "/s/" in data["short_url"]
        assert len(data["code"]) == 32
        assert AuditLog.objects.filter(
            tenant=tenant_default,
            action="admin.wechat_work_bind_code.create",
            resource_type="wechat_work_bind_code",
        ).exists()

    def test_create_single_requires_user(self, api_client, staff_auth_headers, ww_app):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "single", "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10601

    def test_create_single_rejects_disabled_user(
        self, api_client, staff_auth_headers, ww_app, disabled_user
    ):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "single", "user_id": disabled_user.id, "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10102

    def test_create_single_rejects_cross_tenant_user(
        self, api_client, staff_auth_headers, ww_app, user_b
    ):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "single", "user_id": user_b.id, "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 404
        assert _json(resp)["code"] == -10101

    def test_create_single_rejects_user_already_bound(
        self, api_client, staff_auth_headers, tenant_default, ww_app, normal_user
    ):
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=normal_user,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        resp = api_client.post(
            ADMIN_API,
            {"mode": "single", "user_id": normal_user.id, "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        body = _json(resp)
        assert body["code"] == -10602
        assert normal_user.username in body["message"]
        assert "已绑定" in body["message"]
        assert not WeChatWorkBindCode.objects.filter(
            tenant=tenant_default, user=normal_user
        ).exists()

    def test_create_single_allows_user_bound_other_corp(
        self, api_client, staff_auth_headers, tenant_default, ww_app, normal_user
    ):
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=normal_user,
            provider="wechat_work",
            open_id="ww_other_corp:zhangsan",
            identity_type="internal",
        )
        resp = api_client.post(
            ADMIN_API,
            {"mode": "single", "user_id": normal_user.id, "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["user_id"] == normal_user.id

    def test_create_shared_skips_bound_check(
        self, api_client, staff_auth_headers, tenant_default, ww_app, normal_user
    ):
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=normal_user,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200

    def test_create_shared_rejects_user_id(self, api_client, staff_auth_headers, ww_app, normal_user):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "user_id": normal_user.id, "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_create_rejects_unconfigured_app(self, api_client, staff_auth_headers, ww_app):
        ww_app.wechat_work_secret = ""
        ww_app.save(update_fields=["wechat_work_secret"])
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert "未配置企业微信" in _json(resp)["message"]

    def test_create_rejects_disabled_or_login_disabled_app(
        self, api_client, staff_auth_headers, ww_app
    ):
        ww_app.wechat_work_login_enabled = False
        ww_app.save(update_fields=["wechat_work_login_enabled"])
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["message"] == "该应用未开启企业微信登录"

        ww_app.wechat_work_login_enabled = True
        ww_app.status = False
        ww_app.save(update_fields=["wechat_work_login_enabled", "status"])
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "app_id": ww_app.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["message"] == "应用已停用"

    def test_create_requires_app_id_when_multiple_apps(
        self, api_client, staff_auth_headers, tenant_default, ww_app
    ):
        Application.objects.create(
            tenant=tenant_default,
            name="第二个企微应用",
            app_key="wecomkey003",
            app_secret="secret3",
            wechat_work_corpid="ww_other",
            wechat_work_agentid="3000003",
            wechat_work_secret="other_secret",
        )
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert "app_id" in _json(resp)["message"]

    def test_create_auto_selects_single_configured_app(
        self, api_client, staff_auth_headers, ww_app
    ):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["app_id"] == ww_app.id
        assert data["user_id"] is None

    def test_create_rejects_without_configured_app(self, api_client, staff_auth_headers):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_create_invalid_max_uses_and_expires(self, api_client, staff_auth_headers, ww_app):
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "app_id": ww_app.id, "max_uses": 0},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        resp = api_client.post(
            ADMIN_API,
            {"mode": "shared", "app_id": ww_app.id, "expires_at": "not-a-date"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_list_search_filter_and_tenant_isolation(
        self, api_client, staff_auth_headers, tenant_default, tenant_b, ww_app, ww_app_b,
        normal_user, single_code, shared_code
    ):
        _make_code(
            tenant_b, ww_app_b, code="b" * 32, short_code="wcomb001",
            remark="他租户绑定码",
        )
        resp = api_client.get(ADMIN_API, **staff_auth_headers)
        data = _json(resp)["data"]
        assert data["total"] == 2

        resp = api_client.get(f"{ADMIN_API}?search=测试绑定码", **staff_auth_headers)
        assert _json(resp)["data"]["total"] == 2
        assert all(
            "他租户" not in (item.get("remark") or "")
            for item in _json(resp)["data"]["items"]
        )

        resp = api_client.get(f"{ADMIN_API}?status=0", **staff_auth_headers)
        assert _json(resp)["data"]["total"] == 0

        resp = api_client.get(
            f"{ADMIN_API}?search={normal_user.username}", **staff_auth_headers
        )
        items = _json(resp)["data"]["items"]
        assert len(items) == 1
        assert items[0]["id"] == single_code.id

    def test_detail_get_and_404(self, api_client, staff_auth_headers, single_code, tenant_b, ww_app_b):
        resp = api_client.get(f"{ADMIN_API}/{single_code.id}", **staff_auth_headers)
        assert resp.status_code == 200
        assert _json(resp)["data"]["id"] == single_code.id

        other = _make_code(tenant_b, ww_app_b, code="x" * 32, short_code="wcomx001")
        resp = api_client.get(f"{ADMIN_API}/{other.id}", **staff_auth_headers)
        assert resp.status_code == 404
        assert _json(resp)["message"] == "绑定码不存在"

    def test_patch_status_mode_immutable_and_max_uses(
        self, api_client, staff_auth_headers, tenant_default, single_code
    ):
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"status": 0},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["status"] == 0
        single_code.refresh_from_db()
        assert single_code.status == 0

        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"mode": "shared"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

        single_code.used_count = 2
        single_code.save(update_fields=["used_count"])
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"max_uses": 5},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"max_uses": None},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["max_uses"] == 1
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"expires_at": None},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert AuditLog.objects.filter(
            tenant=tenant_default,
            action="admin.wechat_work_bind_code.update",
            resource_id=single_code.id,
        ).exists()

    def test_patch_validations_and_no_change(
        self, api_client, staff_auth_headers, single_code, shared_code
    ):
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}", {}, content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10601

        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}", {"app_id": None},
            content_type="application/json", **staff_auth_headers,
        )
        assert resp.status_code == 400

        resp = api_client.patch(
            f"{ADMIN_API}/{shared_code.id}", {"user_id": 1},
            content_type="application/json", **staff_auth_headers,
        )
        assert resp.status_code == 400

    def test_patch_rebind_user_and_app(
        self, api_client, staff_auth_headers, single_code, normal_user, external_user, ww_app_b
    ):
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"user_id": external_user.id, "app_id": ww_app_b.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        # ww_app_b 属于其他租户，app 校验应失败
        assert resp.status_code == 400

        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"user_id": external_user.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["user_id"] == external_user.id

    def test_patch_rejects_rebind_to_bound_user(
        self, api_client, staff_auth_headers, tenant_default, single_code, external_user
    ):
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=external_user,
            provider="wechat_work",
            open_id=f"{CORPID}:lisi",
            identity_type="internal",
        )
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {"user_id": external_user.id},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        body = _json(resp)
        assert body["code"] == -10602
        assert "已绑定" in body["message"]
        single_code.refresh_from_db()
        assert single_code.user_id != external_user.id

    def test_patch_other_fields_allowed_when_user_bound_after_create(
        self, api_client, staff_auth_headers, tenant_default, single_code, normal_user
    ):
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=normal_user,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        # 仅修改备注（前端会原样回传未变更的 user_id/app_id）不应被校验拦截
        resp = api_client.patch(
            f"{ADMIN_API}/{single_code.id}",
            {
                "user_id": normal_user.id,
                "app_id": single_code.app_id,
                "remark": "更新备注",
            },
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["remark"] == "更新备注"

    def test_delete_code(self, api_client, staff_auth_headers, tenant_default, single_code):
        resp = api_client.delete(f"{ADMIN_API}/{single_code.id}", **staff_auth_headers)
        assert resp.status_code == 200
        assert not WeChatWorkBindCode.objects.filter(id=single_code.id).exists()
        assert AuditLog.objects.filter(
            tenant=tenant_default,
            action="admin.wechat_work_bind_code.delete",
            resource_id=single_code.id,
        ).exists()


# ==================== 公开入口与流程 ====================


class TestWechatWorkBindPublic:
    def test_short_link_redirects_to_bind_entry(self, api_client, single_code):
        resp = api_client.get(f"/s/{single_code.short_code}")
        assert resp.status_code == 302
        assert resp["Location"] == f"/wecom-bind/{single_code.code}"

    def test_single_code_page_redirects_to_hosted_bind_page(self, api_client, single_code, normal_user):
        resp = api_client.get(f"/wecom-bind/{single_code.code}")
        assert resp.status_code == 302
        parsed = urlparse(resp["Location"])
        assert parsed.path == "/wework/bind"
        assert parse_qs(parsed.query)["ticket"][0].startswith("ww_bind_")
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"

        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.user_id == normal_user.id
        assert ticket.bind_code_id == single_code.id
        assert ticket.scene == "qr"
        assert ticket.scope == ""
        assert ticket.redirect_uri == "http://testserver/wecom-bind/result"

    def test_single_code_page_rejects_account_already_bound(
        self, api_client, single_code, normal_user
    ):
        SocialAccount.objects.create(
            tenant=normal_user.tenant, user=normal_user,
            provider="wechat_work", open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        resp = api_client.get(f"/wecom-bind/{single_code.code}")
        assert resp.status_code == 400
        html = resp.content.decode("utf-8")
        assert "该账号已绑定该应用的企业微信" in html
        assert "无需重复绑定" in html
        assert WeChatWorkBindTicket.objects.count() == 0

    def test_single_code_page_allows_account_bound_other_corp(
        self, api_client, single_code, normal_user
    ):
        SocialAccount.objects.create(
            tenant=normal_user.tenant, user=normal_user,
            provider="wechat_work", open_id="ww_other_corp:zhangsan",
            identity_type="internal",
        )
        resp = api_client.get(f"/wecom-bind/{single_code.code}")
        assert resp.status_code == 302
        parsed = urlparse(resp["Location"])
        assert parsed.path == "/wework/bind"

    def test_shared_start_rejects_account_already_bound(
        self, api_client, shared_code, normal_user
    ):
        SocialAccount.objects.create(
            tenant=normal_user.tenant, user=normal_user,
            provider="wechat_work", open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        login = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/login",
            {"account": normal_user.username, "password": "test1234"},
            content_type="application/json",
        )
        assert login.status_code == 200
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/start",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 409
        body = _json(resp)
        assert body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert "该账号已绑定该应用的企业微信" in body["message"]
        assert WeChatWorkBindTicket.objects.count() == 0

    def test_single_code_page_uses_oauth_inside_wxwork(
        self, api_client, single_code, normal_user
    ):
        resp = api_client.get(
            f"/wecom-bind/{single_code.code}",
            HTTP_USER_AGENT="Mozilla/5.0 wxwork/4.1.0",
        )
        assert resp.status_code == 302
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.scene == "oauth"
        assert ticket.scope == "snsapi_base"

    def test_single_code_invalid_cases_render_result_page(
        self, api_client, tenant_default, ww_app, normal_user
    ):
        expired = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="e" * 32, short_code="wcome001",
            expires_at=timezone.now() - timedelta(hours=1),
        )
        resp = api_client.get(f"/wecom-bind/{expired.code}")
        assert resp.status_code == 400
        assert "绑定码已过期" in resp.content.decode("utf-8")

        disabled = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="f" * 32, short_code="wcomf001", status=0,
        )
        resp = api_client.get(f"/wecom-bind/{disabled.code}")
        assert resp.status_code == 400
        assert "绑定码无效或已停用" in resp.content.decode("utf-8")

        exhausted = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="g" * 32, short_code="wcomg001", max_uses=1, used_count=1,
        )
        resp = api_client.get(f"/wecom-bind/{exhausted.code}")
        assert resp.status_code == 400
        assert "使用次数已达上限" in resp.content.decode("utf-8")

        resp = api_client.get("/wecom-bind/not-exists")
        assert resp.status_code == 400
        assert "绑定码无效或已停用" in resp.content.decode("utf-8")

    def test_legacy_single_code_without_expiry_or_limit_rejected(
        self, api_client, tenant_default, ww_app, normal_user
    ):
        legacy = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="j" * 32, short_code="wcomj001",
            max_uses=None, expires_at=None,
        )
        resp = api_client.get(f"/wecom-bind/{legacy.code}")
        assert resp.status_code == 400
        assert "单人绑定码已失效" in resp.content.decode("utf-8")

        unlimited = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="l" * 32, short_code="wcoml001",
            max_uses=5, expires_at=timezone.now() + timedelta(hours=1),
        )
        resp = api_client.get(f"/wecom-bind/{unlimited.code}")
        assert resp.status_code == 400
        assert "单人绑定码已失效" in resp.content.decode("utf-8")

    def test_single_code_disabled_user_rejected(
        self, api_client, tenant_default, ww_app, disabled_user
    ):
        code = _make_code(
            tenant_default, ww_app, user=disabled_user, mode="single",
            code="h" * 32, short_code="wcomh001",
        )
        resp = api_client.get(f"/wecom-bind/{code.code}")
        assert resp.status_code == 400
        assert "绑定用户已被禁用" in resp.content.decode("utf-8")

    def test_single_code_user_tenant_mismatch_rejected(
        self, api_client, tenant_default, ww_app, normal_user
    ):
        from apps.accounts.models import Tenant

        code = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="m" * 32, short_code="wcomm001",
        )
        other_tenant = Tenant.objects.create(name="其他企业", slug="bind_code_other_tenant")
        User.objects.filter(id=normal_user.id).update(tenant_id=other_tenant.id)
        resp = api_client.get(f"/wecom-bind/{code.code}")
        assert resp.status_code == 400
        assert "不属于绑定码所属租户" in resp.content.decode("utf-8")

    def test_code_app_tenant_mismatch_rejected(
        self, api_client, tenant_default, ww_app, normal_user
    ):
        from apps.accounts.models import Tenant

        code = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="n" * 32, short_code="wcomn001",
        )
        other_tenant = Tenant.objects.create(name="其他企业", slug="bind_app_other_tenant")
        Application.objects.filter(id=ww_app.id).update(tenant_id=other_tenant.id)
        resp = api_client.get(f"/wecom-bind/{code.code}")
        assert resp.status_code == 400
        assert "企业微信应用与绑定码所属租户不匹配" in resp.content.decode("utf-8")

    def test_shared_code_page_renders_login_page(self, api_client, shared_code):
        resp = api_client.get(f"/wecom-bind/{shared_code.code}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "企业微信绑定" in html
        assert "账号密码登录" in html
        assert "短信验证码登录" in html
        assert shared_code.code in html
        assert resp["Cache-Control"] == "no-store"
        assert WeChatWorkBindTicket.objects.count() == 0

    def test_single_code_ticket_preverified_and_masked_account(
        self, api_client, single_code, normal_user
    ):
        resp = api_client.get(f"/wecom-bind/{single_code.code}")
        assert resp.status_code == 302
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.verified_at is not None
        assert ticket.verification_method == "single_code"
        parsed = urlparse(resp["Location"])
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        page = api_client.get("/wework/bind")
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "前往企业微信授权绑定" in html
        assert "密码验证" not in html
        assert "绑定账号" in html
        assert normal_user.username not in html
        assert "*" in html


class TestWechatWorkBindSharedSms:
    @pytest.fixture
    def sms_ready(self, tenant_default, normal_user, monkeypatch):
        tenant_default.sms_provider = "aliyun"
        tenant_default.sms_access_key_id = "ak"
        tenant_default.sms_access_key_secret = "sk"
        tenant_default.sms_sign_name = "UAIS"
        tenant_default.sms_template_code = "SMS_001"
        tenant_default.save()
        normal_user.phone = "13800138000"
        normal_user.save(update_fields=["phone"])
        sent = {}

        def fake_send_sms(phone, code, tenant=None):
            sent["phone"] = phone
            sent["code"] = code
            return True, "ok"

        monkeypatch.setattr("apps.accounts.views.send_sms", fake_send_sms)
        return sent

    def test_sms_send_rejects_single_code(self, api_client, single_code):
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{single_code.code}/sms/send",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert "单人绑定码无需登录" in _json(resp)["message"]

    def test_sms_send_hides_unknown_phone_and_validates_format(
        self, api_client, shared_code
    ):
        # 未注册手机号不发送短信，但返回成功避免枚举
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/send",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert _json(resp)["code"] == 0
        unknown_cache_key = f"sms:wbl:{shared_code.code}:13800138000"
        unknown_code = cache.get(unknown_cache_key)
        assert unknown_code
        wrong_unknown = "000000" if unknown_code != "000000" else "111111"
        bad_unknown = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/login",
            {"phone": "13800138000", "code": wrong_unknown},
            content_type="application/json",
        )
        assert bad_unknown.status_code == 400
        assert _json(bad_unknown)["code"] == ErrorCode.SMS_CODE_INVALID

        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/send",
            {"phone": "abc"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_sms_login_and_start_preverified_ticket(
        self, api_client, shared_code, normal_user, sms_ready
    ):
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/send",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert _json(resp)["code"] == 0
        sms_code = sms_ready["code"]
        cache_key = f"sms:wbl:{shared_code.code}:13800138000"
        assert cache.get(cache_key) == sms_code

        wrong = "000000" if sms_code != "000000" else "111111"
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/login",
            {"phone": "13800138000", "code": wrong},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10301

        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/login",
            {"phone": "13800138000", "code": sms_code},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["user_id"] == normal_user.id
        # 验证码一次性消费
        assert cache.get(cache_key) is None
        assert api_client.cookies.get("uais_wecom_bind_login")

        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/start",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["scene"] == "qr"
        assert data["expires_in"] == 900
        assert "/wework/bind?ticket=ww_bind_" in data["bind_url"]

        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.user_id == normal_user.id
        assert ticket.bind_code_id == shared_code.id
        assert ticket.verified_at is not None
        assert ticket.verification_method == "login"

        # 预验证票据打开托管绑定页应直接进入确认态，无需再次密码验证
        parsed = urlparse(data["bind_url"])
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        page = api_client.get("/wework/bind")
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "前往企业微信授权绑定" in html
        assert "密码验证" not in html

    def test_sms_login_without_code_cached(self, api_client, shared_code, sms_ready):
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/login",
            {"phone": "13800138000", "code": "123456"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10302

    def test_password_login_and_start(self, api_client, shared_code, normal_user):
        # 未登录不能直接 start
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/start",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10002

        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/login",
            {"account": normal_user.username, "password": "wrong-password"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/login",
            {"account": normal_user.username, "password": "test1234"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["user_id"] == normal_user.id
        assert api_client.cookies.get("uais_wecom_bind_login")

        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/start",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert "/wework/bind?ticket=ww_bind_" in _json(resp)["data"]["bind_url"]
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.user_id == normal_user.id
        assert ticket.verification_method == "login"
        assert ticket.verified_at is not None

    def test_single_code_password_login_rejected(self, api_client, single_code, normal_user):
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{single_code.code}/login",
            {"account": normal_user.username, "password": "test1234"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert "单人绑定码无需登录" in _json(resp)["message"]

    def test_start_oauth_scene_in_wxwork(self, api_client, shared_code, sms_ready):
        api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/send",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/sms/login",
            {"phone": "13800138000", "code": sms_ready["code"]},
            content_type="application/json",
        )
        assert resp.status_code == 200
        resp = api_client.post(
            f"/api/v1/public/wecom-bind/{shared_code.code}/start",
            {},
            content_type="application/json",
            HTTP_USER_AGENT="Mozilla/5.0 wxwork/4.1.0",
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["scene"] == "oauth"
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.scene == "oauth"
        assert ticket.scope == "snsapi_base"


class TestWechatWorkBindResultPage:
    def test_result_success(self, api_client):
        resp = api_client.get("/wecom-bind/result?wework_bind=success&already_bound=false")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定成功" in html
        assert "已成功绑定到您的账号" in html
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"

    def test_result_already_bound(self, api_client):
        resp = api_client.get("/wecom-bind/result?wework_bind=success&already_bound=true")
        assert resp.status_code == 200
        assert "无需重复绑定" in resp.content.decode("utf-8")

    def test_result_error(self, api_client):
        resp = api_client.get(
            "/wecom-bind/result?wework_bind=error&wework_bind_message=用户取消授权或授权失败"
        )
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定失败" in html
        assert "用户取消授权或授权失败" in html

    def test_result_default_error_message(self, api_client):
        resp = api_client.get("/wecom-bind/result")
        assert resp.status_code == 200
        assert "绑定失败，请重新扫码或联系管理员" in resp.content.decode("utf-8")


class TestWechatWorkBindCallbackCounting:
    def _complete_bind(self, api_client, code_obj):
        resp = api_client.get(f"/wecom-bind/{code_obj.code}")
        assert resp.status_code == 302
        parsed = urlparse(resp["Location"])
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        page = api_client.get("/wework/bind")
        assert page.status_code == 200
        assert "前往企业微信授权绑定" in page.content.decode("utf-8")
        start = api_client.post("/wework/bind/start")
        assert start.status_code == 302
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        return api_client.get(f"/wework/bind/callback?code=auth-code&state={state}")

    def test_callback_success_increments_used_count_and_deactivates(
        self, api_client, tenant_default, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(monkeypatch)
        code_obj = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="k" * 32, short_code="wcomk001", max_uses=1,
        )
        resp = self._complete_bind(api_client, code_obj)
        assert resp.status_code == 302
        location = resp["Location"]
        assert location.startswith("http://testserver/wecom-bind/result?")
        query = parse_qs(urlparse(location).query)
        assert query["wework_bind"] == ["success"]
        assert query["already_bound"] == ["false"]

        code_obj.refresh_from_db()
        assert code_obj.used_count == 1
        assert code_obj.status == 0

        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.bind_code_id == code_obj.id
        assert ticket.result_status == "success"
        assert AuditLog.objects.filter(
            tenant=tenant_default,
            actor_id=normal_user.id,
            action="wecom_bind_code.bind",
            resource_type="wechat_work_bind_code",
            resource_id=code_obj.id,
        ).exists()

        # 用尽后自动停用，再次访问入口页被拒
        resp = api_client.get(f"/wecom-bind/{code_obj.code}")
        assert resp.status_code == 400
        assert "绑定码无效或已停用" in resp.content.decode("utf-8")

    def test_callback_already_bound_does_not_increment(
        self, api_client, tenant_default, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(monkeypatch)
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=normal_user,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        code_obj = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="m" * 32, short_code="wcomm001", max_uses=1,
        )
        resp = api_client.get(f"/wecom-bind/{code_obj.code}")
        assert resp.status_code == 400
        html = resp.content.decode("utf-8")
        assert "该账号已绑定该应用的企业微信" in html
        assert "无需重复绑定" in html
        assert WeChatWorkBindTicket.objects.count() == 0

        code_obj.refresh_from_db()
        assert code_obj.used_count == 0
        assert code_obj.status == 1
        assert not AuditLog.objects.filter(action="wecom_bind_code.bind").exists()

    def test_single_code_preverified_confirm_then_start_redirects_to_wecom(
        self, api_client, tenant_default, ww_app
    ):
        user = User.objects.create(
            tenant=tenant_default,
            username="no_pwd_user",
            phone="",
            password="!",
            status=1,
        )
        code_obj = _make_code(
            tenant_default, ww_app, user=user, mode="single",
            code="p" * 32, short_code="wcomp001",
        )
        resp = api_client.get(f"/wecom-bind/{code_obj.code}")
        assert resp.status_code == 302
        parsed = urlparse(resp["Location"])
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        page = api_client.get("/wework/bind")
        html = page.content.decode("utf-8")
        assert page.status_code == 200
        assert "前往企业微信授权绑定" in html
        assert "密码验证" not in html
        start = api_client.post("/wework/bind/start")
        assert start.status_code == 302
        assert start["Location"].startswith("https://login.work.weixin.qq.com/wwlogin/sso/login?")
        assert "redirect_uri=http%3A%2F%2Ftestserver%2Fwework%2Fbind%2Fcallback" in start["Location"]

    def test_callback_error_does_not_increment(
        self, api_client, tenant_default, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        # 先把该 open_id 绑定到其他用户，触发「已绑定其他账号」
        other = User.objects.create_user(
            tenant=tenant_default, username="other_user", password="test1234"
        )
        SocialAccount.objects.create(
            tenant=tenant_default,
            user=other,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        code_obj = _make_code(
            tenant_default, ww_app, user=normal_user, mode="single",
            code="n" * 32, short_code="wcomn001", max_uses=1,
        )
        resp = self._complete_bind(api_client, code_obj)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "已绑定其他账号" in html
        code_obj.refresh_from_db()
        assert code_obj.used_count == 0
        assert code_obj.status == 1
        assert not AuditLog.objects.filter(action="wecom_bind_code.bind").exists()
        assert WeChatWorkAuthState.objects.count() == 1
