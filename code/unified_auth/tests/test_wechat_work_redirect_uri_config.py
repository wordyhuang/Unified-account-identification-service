"""企业微信设置中的扫码登录/绑定 redirect_uri：管理后台、公开流程、会话接口与托管绑定。"""
import hashlib
import hmac
import json
import logging
import secrets
import time
from urllib.parse import parse_qs, urlparse

import pytest
from django.test import Client, override_settings

from apps.accounts import wechat_work_utils as wtu
from apps.accounts.models import SocialAccount, WeChatWorkAuthState, WeChatWorkBindTicket
from apps.applications.models import Application
from common.errors import ErrorCode
from common.utils import create_access_token, decode_access_token

CORPID = "ww1234567890"
AGENTID = "1000002"
WB_SECRET = "ww_secret_abc"
LOGIN_REDIRECT_URI = "https://app.example.com/wework/login/callback"
BIND_REDIRECT_URI = "http://app.example.com/wework/bind/callback"
OTHER_REDIRECT_URI = "https://app.example.com/wework/other/callback"

PUBLIC_LOGIN_PATH = "/api/v1/wework/public/login_sessions"
PUBLIC_BIND_PATH = "/api/v1/wework/public/bind_sessions"
PUBLIC_CALLBACK_PATH = "/api/v1/wework/self_hosted/callback"
SIGNED_LOGIN_PATH = "/api/v1/wework/self_hosted/login_sessions"
SIGNED_EXCHANGE_PATH = "/api/v1/wework/self_hosted/token_exchanges"
TICKETS_PATH = "/api/v1/wework/self_hosted/bind_tickets"
HOSTED_AUTHORIZE_PATH = "/api/v1/auth/wechat_work/authorize"
BIND_PAGE_PATH = "/wework/bind"
BIND_START_PATH = "/wework/bind/start"
BIND_CALLBACK_PATH = "/wework/bind/callback"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="redirect_uri 配置应用",
        app_key="wwredir001",
        app_secret="ww_redir_secret",
        callback_urls=[],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WB_SECRET,
        wechat_work_login_redirect_uri=LOGIN_REDIRECT_URI,
        wechat_work_bind_redirect_uri=BIND_REDIRECT_URI,
        unpersisted_user_policy="auto_create",
    )


class FakeWeChat:
    def __init__(self, userinfo=None, user_detail=None, getuserdetail=None):
        self.userinfo = userinfo if userinfo is not None else {
            "errcode": 0, "userid": "zhangsan", "user_ticket": "TICKET"
        }
        self.user_detail = user_detail if user_detail is not None else {
            "errcode": 0, "name": "张三", "mobile": "13800138000",
            "email": "zhangsan@example.com", "avatar": "https://wx.example.com/a.png",
            "department": [1],
        }
        self.getuserdetail = getuserdetail if getuserdetail is not None else {
            "errcode": 0, "name": "张三", "mobile": "13800138000",
            "email": "zhangsan@example.com", "avatar": "https://wx.example.com/a.png",
            "department_name": "研发部",
        }

    @staticmethod
    def _resp(payload):
        class Resp:
            def json(self):
                return payload

        return Resp()

    def get(self, url, params=None, timeout=None):
        if url.endswith("/cgi-bin/gettoken"):
            return self._resp(
                {"errcode": 0, "access_token": "mock_access_token", "expires_in": 7200}
            )
        if url.endswith("/cgi-bin/auth/getuserinfo"):
            return self._resp(self.userinfo)
        if url.endswith("/cgi-bin/user/get"):
            return self._resp(self.user_detail)
        if url.endswith("/cgi-bin/corp/get_corp_info"):
            return self._resp({"errcode": 0, "corp_name": "测试企业"})
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, params=None, json=None, timeout=None):
        if url.endswith("/cgi-bin/auth/getuserdetail"):
            return self._resp(self.getuserdetail)
        return self._resp({"errcode": 0})


def patch_wechat(monkeypatch, **kwargs):
    fake = FakeWeChat(**kwargs)
    monkeypatch.setattr(wtu.requests, "get", fake.get)
    monkeypatch.setattr(wtu.requests, "post", fake.post)
    return fake


def post_json(client, path, payload, token=None):
    headers = {}
    if token is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return client.post(
        path,
        data=json.dumps(payload, ensure_ascii=False),
        content_type="application/json",
        **headers,
    )


def user_token(user, app):
    return create_access_token({
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
        "app_id": app.id,
        "app_key": app.app_key,
    })


def post_signed(client, app, path, payload, token=None):
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(8)
    body_hash = hashlib.sha256(raw_body).hexdigest()
    source = "\n".join(["POST", path, app.app_key, timestamp, nonce, body_hash])
    signature = hmac.new(
        app.app_secret.encode("utf-8"), source.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    headers = {
        "HTTP_X_APP_KEY": app.app_key,
        "HTTP_X_TIMESTAMP": timestamp,
        "HTTP_X_NONCE": nonce,
        "HTTP_X_SIGNATURE": signature,
    }
    if token:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return client.post(
        path, data=raw_body, content_type="application/json", **headers
    )


# ==================== 管理后台配置 ====================


class TestAdminRedirectUriSettings:
    def test_update_and_clear_redirect_uris(self, staff_auth_headers, ww_app):
        client = Client()
        detail_path = f"/api/v1/admin/applications/{ww_app.id}"

        resp = client.get(detail_path, **staff_auth_headers)
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_login_redirect_uri"] == LOGIN_REDIRECT_URI
        assert data["wechat_work_bind_redirect_uri"] == BIND_REDIRECT_URI

        new_login = "https://app.example.com/new/login/callback"
        new_bind = "https://app.example.com/new/bind/callback"
        resp = client.put(
            detail_path,
            data=json.dumps({
                "wechat_work_login_redirect_uri": new_login,
                "wechat_work_bind_redirect_uri": new_bind,
            }),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_login_redirect_uri"] == new_login
        assert data["wechat_work_bind_redirect_uri"] == new_bind
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_login_redirect_uri == new_login
        assert ww_app.wechat_work_bind_redirect_uri == new_bind
        # 修改 redirect_uri 不影响企业微信基础配置
        assert ww_app.wechat_work_secret == WB_SECRET
        assert ww_app.callback_urls == []

        resp = client.put(
            detail_path,
            data=json.dumps({
                "wechat_work_login_redirect_uri": "",
                "wechat_work_bind_redirect_uri": "",
            }),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_login_redirect_uri"] == ""
        assert data["wechat_work_bind_redirect_uri"] == ""
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_login_redirect_uri == ""
        assert ww_app.wechat_work_bind_redirect_uri == ""

    def test_invalid_redirect_uri_rejected(self, staff_auth_headers, ww_app):
        client = Client()
        resp = client.put(
            f"/api/v1/admin/applications/{ww_app.id}",
            data=json.dumps({"wechat_work_login_redirect_uri": "not-a-url"}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == ErrorCode.PARAM_INVALID
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_login_redirect_uri == LOGIN_REDIRECT_URI


# ==================== 公开扫码登录 ====================


class TestPublicLoginConfiguredRedirect:
    def test_omit_redirect_uri_uses_configured_login_uri(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {"app_key": ww_app.app_key})
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        data = body["data"]
        assert data["redirect_uri"] == LOGIN_REDIRECT_URI
        assert data["scene"] == "qr"
        qr_query = parse_qs(urlparse(data["qr_login_url"]).query)
        assert qr_query["redirect_uri"] == [LOGIN_REDIRECT_URI]
        record = WeChatWorkAuthState.objects.get(state=data["state"])
        assert record.redirect_uri == LOGIN_REDIRECT_URI
        assert record.mode == "self_hosted_qr"

    def test_oauth_scene_uses_configured_login_uri(self, api_client, ww_app):
        resp = post_json(
            api_client, PUBLIC_LOGIN_PATH,
            {"app_key": ww_app.app_key, "scene": "oauth"},
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        data = body["data"]
        assert data["redirect_uri"] == LOGIN_REDIRECT_URI
        authorize_url = data["authorize_url"]
        assert authorize_url.endswith(
            f"/api/v1/wework/public/login_sessions/{data['state']}/authorize"
        )
        entry = api_client.get(authorize_url)
        assert entry.status_code == 302
        authorize_query = parse_qs(urlparse(entry["Location"]).query)
        assert authorize_query["redirect_uri"] == [LOGIN_REDIRECT_URI]

    def test_matching_redirect_uri_accepted(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": LOGIN_REDIRECT_URI,
        })
        assert resp.status_code == 200
        assert _json(resp)["data"]["redirect_uri"] == LOGIN_REDIRECT_URI

    def test_mismatched_redirect_uri_rejected(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": OTHER_REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "扫码登录 redirect_uri" in body["message"]
        assert not WeChatWorkAuthState.objects.exists()

    def test_callback_succeeds_without_callback_urls(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        session_resp = post_json(
            api_client, PUBLIC_LOGIN_PATH, {"app_key": ww_app.app_key}
        )
        state = _json(session_resp)["data"]["state"]
        resp = api_client.get(PUBLIC_CALLBACK_PATH, {"state": state, "code": "CODE_1"})
        assert resp.status_code == 302, resp.content
        parsed = urlparse(resp["Location"])
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == LOGIN_REDIRECT_URI
        params = parse_qs(parsed.query)
        assert "exchange_code" in params
        from apps.accounts.wechat_work_service import consume_login_exchange_code
        result = consume_login_exchange_code(params["exchange_code"][0])
        assert result is not None
        access = decode_access_token(result["access_token"])
        assert access["user_id"] == normal_user.id
        assert access["app_id"] == ww_app.id

    def test_callback_rejects_state_uri_after_config_changed(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        session_resp = post_json(
            api_client, PUBLIC_LOGIN_PATH, {"app_key": ww_app.app_key}
        )
        state = _json(session_resp)["data"]["state"]
        ww_app.wechat_work_login_redirect_uri = OTHER_REDIRECT_URI
        ww_app.save(update_fields=["wechat_work_login_redirect_uri"])
        resp = api_client.get(PUBLIC_CALLBACK_PATH, {"state": state, "code": "CODE_1"})
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "扫码登录 redirect_uri" in body["message"]


# ==================== 公开扫码绑定 ====================


class TestPublicBindConfiguredRedirect:
    def test_omit_redirect_uri_uses_configured_bind_uri(
        self, api_client, ww_app, normal_user
    ):
        token = user_token(normal_user, ww_app)
        resp = post_json(
            api_client, PUBLIC_BIND_PATH,
            {"app_key": ww_app.app_key, "scene": "qr"}, token=token,
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        data = body["data"]
        assert data["purpose"] == "bind"
        assert data["redirect_uri"] == BIND_REDIRECT_URI
        qr_query = parse_qs(urlparse(data["qr_login_url"]).query)
        assert qr_query["redirect_uri"] == [BIND_REDIRECT_URI]
        record = WeChatWorkAuthState.objects.get(state=data["state"])
        assert record.redirect_uri == BIND_REDIRECT_URI
        assert record.bind_user_id == normal_user.id
        assert record.mode == "self_hosted_bind_qr"

    def test_mismatched_redirect_uri_rejected(self, api_client, ww_app, normal_user):
        token = user_token(normal_user, ww_app)
        resp = post_json(api_client, PUBLIC_BIND_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": OTHER_REDIRECT_URI,
            "scene": "qr",
        }, token=token)
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "扫码绑定 redirect_uri" in body["message"]
        assert not WeChatWorkAuthState.objects.exists()

    def test_bind_callback_flow_uses_configured_uri(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        token = user_token(normal_user, ww_app)
        session_resp = post_json(
            api_client, PUBLIC_BIND_PATH,
            {"app_key": ww_app.app_key, "scene": "qr"}, token=token,
        )
        body = _json(session_resp)
        assert session_resp.status_code == 200 and body["code"] == 0, body
        state = body["data"]["state"]

        resp = api_client.get(
            PUBLIC_CALLBACK_PATH, {"state": state, "code": "CODE_BIND"}
        )
        assert resp.status_code == 302, resp.content
        confirm_parsed = urlparse(resp["Location"])
        assert confirm_parsed.path == "/wecom-bind/confirm"
        pending_token = parse_qs(confirm_parsed.query)["token"][0]

        confirm_resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": pending_token, "action": "confirm"},
        )
        confirm_body = _json(confirm_resp)
        assert confirm_resp.status_code == 200 and confirm_body["code"] == 0, confirm_body
        redirect_url = confirm_body["data"]["redirect_url"]
        parsed = urlparse(redirect_url)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == BIND_REDIRECT_URI
        params = parse_qs(parsed.query)
        assert params["wework_bind"] == ["success"]


# ==================== 签名自托管会话接口 ====================


class TestSignedFlowsConfiguredRedirect:
    def test_signed_login_and_exchange_without_redirect_uri(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        resp = post_signed(api_client, ww_app, SIGNED_LOGIN_PATH, {"scene": "qr"})
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        data = body["data"]
        assert data["redirect_uri"] == LOGIN_REDIRECT_URI
        state = data["state"]

        exchange_resp = post_signed(
            api_client, ww_app, SIGNED_EXCHANGE_PATH,
            {"code": "CODE_1", "state": state},
        )
        exchange_body = _json(exchange_resp)
        assert exchange_resp.status_code == 200 and exchange_body["code"] == 0, exchange_body
        exchange_data = exchange_body["data"]
        access = decode_access_token(exchange_data["access_token"])
        assert access["user_id"] == normal_user.id
        assert access["app_id"] == ww_app.id

    def test_signed_login_rejects_mismatched_redirect_uri(self, api_client, ww_app):
        resp = post_signed(api_client, ww_app, SIGNED_LOGIN_PATH, {
            "redirect_uri": OTHER_REDIRECT_URI,
            "scene": "qr",
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "扫码登录 redirect_uri" in body["message"]


# ==================== 托管绑定通道 ====================


class TestHostedBindConfiguredRedirect:
    def _issue_and_start(self, client, app, user, monkeypatch=None):
        resp = post_signed(
            client, app, TICKETS_PATH, {}, token=user_token(user, app)
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        parsed = urlparse(body["data"]["bind_url"])
        open_resp = client.get(f"{parsed.path}?{parsed.query}")
        assert open_resp.status_code == 302, open_resp.content
        assert open_resp["Location"] == BIND_PAGE_PATH
        page = client.get(BIND_PAGE_PATH)
        assert page.status_code == 200
        verify_resp = client.post("/wework/bind/verify/password", {"password": "test1234"})
        assert verify_resp.status_code == 302
        assert verify_resp["Location"] == BIND_PAGE_PATH
        start_resp = client.post(BIND_START_PATH)
        assert start_resp.status_code == 302
        start_query = parse_qs(urlparse(start_resp["Location"]).query)
        return body, start_resp, start_query

    def test_ticket_without_redirect_uri_and_start_uses_configured_bind_uri(
        self, api_client, ww_app, normal_user
    ):
        body, start_resp, start_query = self._issue_and_start(
            api_client, ww_app, normal_user
        )
        assert "/wework/bind?ticket=ww_bind_" in body["data"]["bind_url"]
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.redirect_uri == BIND_REDIRECT_URI
        state = start_query["state"][0]
        assert start_query["redirect_uri"] == [BIND_REDIRECT_URI]
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.redirect_uri == BIND_REDIRECT_URI
        assert record.mode == "self_hosted_bind_qr"
        assert record.bind_user_id == normal_user.id

    def test_ticket_mismatched_redirect_uri_rejected(
        self, api_client, ww_app, normal_user
    ):
        resp = post_signed(
            api_client, ww_app, TICKETS_PATH,
            {"redirect_uri": OTHER_REDIRECT_URI},
            token=user_token(normal_user, ww_app),
        )
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "扫码绑定 redirect_uri" in body["message"]
        assert not WeChatWorkBindTicket.objects.exists()

    def _issue_custom_result_ticket_and_start(self, client, app, user):
        from apps.wework.bind_channel import issue_bind_ticket

        result_url = "https://app.example.com/wework/result"
        ticket, raw_ticket = issue_bind_ticket(
            app, app.tenant, user, result_url, scene="qr", scope=""
        )
        open_resp = client.get(f"/wework/bind?ticket={raw_ticket}")
        assert open_resp.status_code == 302, open_resp.content
        assert open_resp["Location"] == BIND_PAGE_PATH
        page = client.get(BIND_PAGE_PATH)
        assert page.status_code == 200
        verify_resp = client.post(
            "/wework/bind/verify/password", {"password": "test1234"}
        )
        assert verify_resp.status_code == 302
        start_resp = client.post(BIND_START_PATH)
        assert start_resp.status_code == 302
        start_query = parse_qs(urlparse(start_resp["Location"]).query)
        return ticket, result_url, start_query

    def test_guide_ticket_uses_configured_uri_for_state_and_keeps_result_redirect(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch)
        ticket, result_url, start_query = self._issue_custom_result_ticket_and_start(
            api_client, ww_app, normal_user
        )
        assert start_query["redirect_uri"] == [BIND_REDIRECT_URI]
        state = start_query["state"][0]
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.redirect_uri == BIND_REDIRECT_URI
        # 旧托管回调消费 state 时使用配置值校验，最终结果仍回跳票据约定的结果页
        resp = api_client.get(
            BIND_CALLBACK_PATH, {"code": "auth-code-1", "state": state}
        )
        assert resp.status_code == 302, resp.content
        parsed = urlparse(resp["Location"])
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == result_url
        assert parse_qs(parsed.query)["wework_bind"] == ["success"]
        ticket.refresh_from_db()
        assert ticket.completed_at is not None

    def test_guide_ticket_state_passes_unified_callback_validation(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        _ticket, _result_url, start_query = self._issue_custom_result_ticket_and_start(
            api_client, ww_app, normal_user
        )
        state = start_query["state"][0]
        resp = api_client.get(
            PUBLIC_CALLBACK_PATH, {"state": state, "code": "CODE_GUIDE"}
        )
        assert resp.status_code == 302, resp.content
        assert urlparse(resp["Location"]).path == "/wecom-bind/confirm"

    def test_hosted_bind_callback_redirects_result_to_configured_uri(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch)
        _body, _start_resp, start_query = self._issue_and_start(
            api_client, ww_app, normal_user
        )
        state = start_query["state"][0]
        resp = api_client.get(
            BIND_CALLBACK_PATH, {"code": "auth-code-1", "state": state}
        )
        assert resp.status_code == 302, resp.content
        parsed = urlparse(resp["Location"])
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == BIND_REDIRECT_URI
        params = parse_qs(parsed.query)
        assert params["wework_bind"] == ["success"]
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.user_id == normal_user.id


# ==================== 托管登录授权入口 ====================


class TestHostedAuthorizeConfiguredRedirect:
    def test_omit_business_redirect_uri_uses_configured_login_uri(
        self, api_client, ww_app
    ):
        resp = api_client.get(
            HOSTED_AUTHORIZE_PATH, {"app_key": ww_app.app_key}
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        authorize_url = body["data"]["authorize_url"]
        query = parse_qs(urlparse(authorize_url.split("#", 1)[0]).query)
        assert query["redirect_uri"] == [LOGIN_REDIRECT_URI]
        record = WeChatWorkAuthState.objects.get(state=query["state"][0])
        assert record.redirect_uri == LOGIN_REDIRECT_URI
        assert record.mode == "oauth"

    def test_mismatched_business_redirect_uri_rejected(self, api_client, ww_app):
        resp = api_client.get(HOSTED_AUTHORIZE_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": OTHER_REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "扫码登录 redirect_uri" in body["message"]


# ==================== 调试日志开关 ====================


class TestWeChatWorkDebugLogging:
    @override_settings(DEBUG=True)
    def test_debug_logs_recorded_for_login_and_bind_when_debug_enabled(
        self, api_client, ww_app, normal_user, external_user, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG, logger="apps")
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        session_resp = post_json(
            api_client, PUBLIC_LOGIN_PATH, {"app_key": ww_app.app_key}
        )
        state = _json(session_resp)["data"]["state"]
        callback_resp = api_client.get(
            PUBLIC_CALLBACK_PATH, {
                "state": state,
                "code": "CODE_DEBUG_LOGIN",
                "extra_debug": "login-extra",
            }
        )
        assert callback_resp.status_code == 302, callback_resp.content
        login_messages = [r.getMessage() for r in caplog.records]
        assert any(
            "[企微调试]" in m and "创建登录会话" in m and ww_app.app_key in m
            for m in login_messages
        )
        callback_params_log = next(
            m for m in login_messages
            if "[企微调试]" in m and "GET 统一回调收到参数" in m
        )
        assert "CODE_DEBUG_LOGIN" in callback_params_log
        assert state in callback_params_log
        assert "login-extra" in callback_params_log
        assert any("[企微调试]" in m and "登录身份核验完成" in m for m in login_messages)
        assert any("[企微调试]" in m and "登录回调重定向成功" in m for m in login_messages)

        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        bind_token = user_token(external_user, ww_app)
        bind_session_resp = post_json(
            api_client, PUBLIC_BIND_PATH,
            {"app_key": ww_app.app_key, "scene": "qr"},
            token=bind_token,
        )
        bind_state = _json(bind_session_resp)["data"]["state"]
        bind_cb = api_client.get(
            PUBLIC_CALLBACK_PATH, {
                "state": bind_state,
                "code": "CODE_DEBUG_BIND",
                "extra_debug": "bind-extra",
            }
        )
        assert bind_cb.status_code == 302, bind_cb.content
        pending_token = parse_qs(urlparse(bind_cb["Location"]).query)["token"][0]
        confirm_resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": pending_token, "action": "confirm"},
        )
        assert confirm_resp.status_code == 200, confirm_resp.content
        bind_messages = [r.getMessage() for r in caplog.records]
        assert any(
            "[企微调试]" in m and "创建绑定会话" in m and ww_app.app_key in m
            for m in bind_messages
        )
        bind_params_log = next(
            m for m in bind_messages
            if "[企微调试]" in m and "GET 统一回调收到参数" in m
            and "bind-extra" in m
        )
        assert "CODE_DEBUG_BIND" in bind_params_log
        assert bind_state in bind_params_log
        assert any("[企微调试]" in m and "已创建待确认绑定" in m for m in bind_messages)
        assert any("[企微调试]" in m and "绑定确认成功" in m for m in bind_messages)
        assert any("[企微调试]" in m and "绑定完成" in m for m in bind_messages)

    @override_settings(DEBUG=False)
    def test_debug_logs_not_recorded_when_debug_disabled(
        self, api_client, ww_app, normal_user, monkeypatch, caplog
    ):
        caplog.set_level(logging.DEBUG, logger="apps")
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        session_resp = post_json(
            api_client, PUBLIC_LOGIN_PATH, {"app_key": ww_app.app_key}
        )
        state = _json(session_resp)["data"]["state"]
        callback_resp = api_client.get(
            PUBLIC_CALLBACK_PATH, {"state": state, "code": "CODE_NON_DEBUG"}
        )
        assert callback_resp.status_code == 302, callback_resp.content
        assert not [
            r for r in caplog.records if "[企微调试]" in r.getMessage()
        ], caplog.text
