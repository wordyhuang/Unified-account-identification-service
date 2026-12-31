import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.test import Client, override_settings
from django.utils import timezone

from apps.accounts import wechat_work_utils as wtu
from apps.accounts.models import (
    SocialAccount, Tenant, User, WeChatWorkAuthState, WeChatWorkPendingBind,
)
from apps.accounts.wechat_work_service import PASS_WITHOUT_PERSIST_HINT
from apps.applications.models import Application
from apps.audit.models import AuditLog
from common.errors import ErrorCode
from common.utils import create_access_token, decode_access_token

CORPID = "ww1234567890"
AGENTID = "1000002"
WB_SECRET = "ww_secret_abc"
REDIRECT_URI = "https://app.example.com/wework/callback"
PUBLIC_LOGIN_PATH = "/api/v1/wework/public/login_sessions"
PUBLIC_BIND_PATH = "/api/v1/wework/public/bind_sessions"
CALLBACK_PATH = "/api/v1/wework/self_hosted/callback"
BIND_COOKIE_NAME = "uais_wework_bind_state"
PENDING_COOKIE_NAME = "uais_wecom_pending"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="公开流程企微应用",
        app_key="wwpublic001",
        app_secret="ww_public_secret",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WB_SECRET,
        unpersisted_user_policy="auto_create",
    )


class FakeWeChat:
    """最小化企业微信 API mock（与既有自托管测试一致，直接替换 requests）"""

    def __init__(self, token=None, userinfo=None, user_detail=None, getuserdetail=None):
        self.token = token if token is not None else {
            "errcode": 0, "access_token": "mock_access_token", "expires_in": 7200
        }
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
    def _next(seq):
        if isinstance(seq, list):
            return seq.pop(0) if len(seq) > 1 else seq[0]
        return seq

    @staticmethod
    def _resp(payload):
        class Resp:
            def json(self):
                return payload

        return Resp()

    def get(self, url, params=None, timeout=None):
        if url.endswith("/cgi-bin/gettoken"):
            return self._resp(self._next(self.token))
        if url.endswith("/cgi-bin/auth/getuserinfo"):
            return self._resp(self._next(self.userinfo))
        if url.endswith("/cgi-bin/user/get"):
            return self._resp(self._next(self.user_detail))
        if url.endswith("/cgi-bin/corp/get_corp_info"):
            return self._resp({"errcode": 0, "corp_name": "测试企业"})
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, params=None, json=None, timeout=None):
        if url.endswith("/cgi-bin/auth/getuserdetail"):
            return self._resp(self._next(self.getuserdetail))
        raise AssertionError(f"unexpected POST {url}")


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
        path, data=json.dumps(payload, ensure_ascii=False),
        content_type="application/json", **headers,
    )


def user_token(user, app=None, **extra):
    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }
    if app is not None:
        claims.update({"app_id": app.id, "app_key": app.app_key})
    claims.update(extra)
    return create_access_token(claims)


def parse_location(resp):
    parsed = urlparse(resp["Location"])
    params = parse_qs(parsed.query)
    if "exchange_code" in params and "access_token" not in params:
        from apps.accounts.wechat_work_service import consume_login_exchange_code
        result = consume_login_exchange_code(params["exchange_code"][0])
        if result:
            for key in ("access_token", "refresh_token"):
                if key in result:
                    params[key] = [str(result[key])]
            for key in ("persisted", "created_new_user", "must_change_password"):
                if key in result:
                    params[key] = ["true" if result[key] else "false"]
            if result.get("mismatched_fields"):
                params["mismatched_fields"] = list(result["mismatched_fields"])
    return parsed, params


def confirm_bind(client, resp, action="confirm"):
    parsed, params = parse_location(resp)
    assert parsed.path == "/wecom-bind/confirm"
    token = params["token"][0]
    confirm_resp = post_json(
        client, "/api/v1/public/wecom-bind/confirm",
        {"token": token, "action": action},
    )
    return confirm_resp, _json(confirm_resp)


def create_public_state(client, app, scene="qr", state=None, redirect_uri=REDIRECT_URI):
    payload = {
        "app_key": app.app_key,
        "redirect_uri": redirect_uri,
        "scene": scene,
    }
    if state is not None:
        payload["state"] = state
    resp = post_json(client, PUBLIC_LOGIN_PATH, payload)
    body = _json(resp)
    assert resp.status_code == 200 and body["code"] == 0, body
    return body["data"]["state"], body["data"]


def create_bind_state(client, app, user, scene="qr", state=None, redirect_uri=REDIRECT_URI):
    payload = {
        "app_key": app.app_key,
        "redirect_uri": redirect_uri,
        "scene": scene,
    }
    if state is not None:
        payload["state"] = state
    resp = post_json(client, PUBLIC_BIND_PATH, payload, token=user_token(user, app))
    body = _json(resp)
    assert resp.status_code == 200 and body["code"] == 0, body
    return body["data"]["state"], body["data"], resp


def callback(client, state, **params):
    query = {"state": state}
    query.update(params)
    return client.get(CALLBACK_PATH, query)


def post_callback(client, state, code=None, token=None, **extra):
    payload = {"state": state}
    if code is not None:
        payload["code"] = code
    payload.update(extra)
    return post_json(client, CALLBACK_PATH, payload, token=token)


# ==================== 公开登录物料接口 ====================


class TestPublicLoginSessions:
    def test_qr_scene_default_success_without_signature(self, api_client, ww_app):
        raw = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        assert raw["Cache-Control"] == "no-store"
        body = _json(raw)
        assert raw.status_code == 200 and body["code"] == 0, body
        data = body["data"]
        for field in (
            "state", "qr_login_url", "js_sdk_url", "appid", "agentid",
            "redirect_uri", "expires_in", "scene",
        ):
            assert field in data, field
        assert data["scene"] == "qr"
        assert data["appid"] == CORPID
        assert data["agentid"] == AGENTID
        assert data["redirect_uri"] == REDIRECT_URI
        assert data["expires_in"] == 600
        assert "login.work.weixin.qq.com" in data["qr_login_url"]
        assert data["state"] in data["qr_login_url"]
        record = WeChatWorkAuthState.objects.get(state=data["state"])
        assert record.mode == "self_hosted_qr"
        assert record.app_key == ww_app.app_key
        assert record.bind_user_id is None

    def test_oauth_scene_returns_authorize_url(self, api_client, ww_app):
        state, data = create_public_state(api_client, ww_app, scene="oauth")
        assert data["scene"] == "oauth"
        assert data["scope"] == "snsapi_base"
        assert data["authorize_url"].endswith(
            f"/api/v1/wework/public/login_sessions/{state}/authorize"
        )
        assert "open.weixin.qq.com" not in data["authorize_url"]
        assert state in data["authorize_url"]
        assert "qr_login_url" not in data
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.mode == "self_hosted_oauth"
        assert record.scope == "snsapi_base"

    def test_redirect_uri_not_in_whitelist(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": "https://evil.example.com/callback",
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID

    def test_unknown_app_key_rejected(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": "not_exist_key",
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 401
        assert body["code"] == ErrorCode.APP_KEY_INVALID

    def test_missing_app_key_rejected(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_MISSING

    def test_disabled_app_rejected(self, api_client, ww_app):
        ww_app.status = False
        ww_app.save(update_fields=["status"])
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 403
        assert body["code"] == ErrorCode.APP_DISABLED

    def test_login_disabled_app_rejected(self, api_client, ww_app):
        ww_app.wechat_work_login_enabled = False
        ww_app.save(update_fields=["wechat_work_login_enabled"])
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 403
        assert body["code"] == ErrorCode.WECHAT_WORK_LOGIN_DISABLED

    def test_disabled_tenant_rejected(self, api_client, ww_app, tenant_default):
        tenant_default.status = False
        tenant_default.save(update_fields=["status"])
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 403
        assert body["code"] == ErrorCode.TENANT_DISABLED

    def test_config_incomplete_rejected(self, api_client, ww_app):
        ww_app.wechat_work_agentid = None
        ww_app.save(update_fields=["wechat_work_agentid"])
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.WECHAT_NOT_CONFIGURED

    def test_policy_invalid_rejected(self, api_client, ww_app):
        ww_app.unpersisted_user_policy = "pass_without_persist"
        ww_app.default_access_user_types = ["internal"]
        ww_app.save(update_fields=[
            "unpersisted_user_policy", "default_access_user_types",
        ])
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == PASS_WITHOUT_PERSIST_HINT

    def test_secret_decryption_failure(self, api_client, ww_app):
        Application.objects.filter(pk=ww_app.pk).update(
            wechat_work_secret="enc:v1:not-valid-ciphertext"
        )
        resp = post_json(api_client, PUBLIC_LOGIN_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        body = _json(resp)
        assert resp.status_code == 500
        assert body["code"] == ErrorCode.INTERNAL_ERROR

    @override_settings(WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT=1)
    def test_rate_limit_exceeded(self, api_client, ww_app):
        payload = {"app_key": ww_app.app_key, "redirect_uri": REDIRECT_URI}
        first = post_json(api_client, PUBLIC_LOGIN_PATH, payload)
        assert first.status_code == 200
        second = post_json(api_client, PUBLIC_LOGIN_PATH, payload)
        body = _json(second)
        assert second.status_code == 429
        assert body["code"] == ErrorCode.RATE_LIMIT_EXCEEDED


# ==================== 统一回调：登录 ====================


class TestUnifiedCallbackLogin:
    def test_bound_user_callback_redirects_with_tokens(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, state="BIZ_STATE")
        resp = callback(api_client, state, code="CODE_1")
        assert resp.status_code == 302
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        parsed, params = parse_location(resp)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
        assert params["persisted"] == ["true"]
        assert params["created_new_user"] == ["false"]
        assert params["must_change_password"] == ["false"]
        assert params["state"] == ["BIZ_STATE"]
        assert params["access_token"][0]
        assert params["refresh_token"][0]
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == normal_user.id
        assert access["provider"] == "wechat_work"
        assert access["login_mode"] == "self_hosted_qr"
        assert access["app_id"] == ww_app.id
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.used_at is not None

    def test_oauth_login_callback_redirects_with_tokens(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, scene="oauth")
        resp = callback(api_client, state, code="CODE_2")
        assert resp.status_code == 302
        _parsed, params = parse_location(resp)
        access = decode_access_token(params["access_token"][0])
        assert access["login_mode"] == "self_hosted_oauth"

    def test_state_replay_returns_400(self, api_client, ww_app, normal_user, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app)
        first = callback(api_client, state, code="CODE_1")
        assert first.status_code == 302
        second = callback(api_client, state, code="CODE_1")
        body = _json(second)
        assert second.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"

    def test_invalid_state_returns_400_json(self, api_client):
        resp = callback(api_client, "not_exist_state", code="CODE")
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"
        assert resp["Cache-Control"] == "no-store"

    def test_expired_state_returns_400_json(self, api_client, ww_app):
        state, _data = create_public_state(api_client, ww_app)
        WeChatWorkAuthState.objects.filter(state=state).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        resp = callback(api_client, state, code="CODE")
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"

    def test_unbound_user_redirects_to_choice_with_pending_cookie(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        state, _data = create_public_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE_1")
        assert resp.status_code == 302
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        parsed, params = parse_location(resp)
        assert parsed.path == "/wecom-login/choice"
        assert params["token"][0]
        morsel = resp.cookies[PENDING_COOKIE_NAME]
        assert morsel.value
        assert morsel["httponly"]
        assert morsel["samesite"] == "Lax"
        assert morsel["path"] == "/"
        assert int(morsel["max-age"]) == 600
        assert not User.objects.filter(tenant_id=ww_app.tenant_id).exists()

    def test_post_callback_pending_inherits_browser_binding(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        state, _data = create_public_state(api_client, ww_app)
        resp = post_callback(api_client, state, code="CODE_1")
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0
        data = body["data"]
        assert data["status"] == "need_account_choice"
        pending_token = data["pending_token"]
        other_browser = Client()
        denied = other_browser.get(f"/api/v1/public/wecom-login/{pending_token}")
        assert denied.status_code == 403
        accepted = api_client.get(f"/api/v1/public/wecom-login/{pending_token}")
        assert accepted.status_code == 200

    def test_disabled_user_redirects_error_and_audits(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        disabled = User.objects.create_user(
            tenant=ww_app.tenant, username="disabled_ww",
            password="test1234", user_type="internal", status=0,
        )
        SocialAccount.objects.create(
            user=disabled, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, state="S")
        resp = callback(api_client, state, code="CODE_1")
        assert resp.status_code == 302
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        _parsed, params = parse_location(resp)
        assert params["error_code"] == [str(ErrorCode.USER_DISABLED)]
        assert params["error_message"] == ["账号已被禁用"]
        assert "access_token" not in params
        assert params["state"] == ["S"]
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "user_disabled"
        assert audit.detail["login_mode"] == "self_hosted_qr"

    def test_wechat_auth_expired_redirects_error(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 40029, "errmsg": "invalid code"})
        state, _data = create_public_state(api_client, ww_app)
        resp = callback(api_client, state, code="BAD")
        assert resp.status_code == 302
        _parsed, params = parse_location(resp)
        assert params["error_code"] == [str(ErrorCode.WECHAT_WORK_AUTH_EXPIRED)]
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "wechat_auth_expired"

    def test_user_denied_by_wechat_redirects_error(self, api_client, ww_app):
        state, _data = create_public_state(api_client, ww_app)
        resp = callback(
            api_client, state, error="access_denied",
            error_description="用户拒绝授权",
        )
        assert resp.status_code == 302
        _parsed, params = parse_location(resp)
        assert params["error_code"] == [str(ErrorCode.PARAM_INVALID)]
        assert params["error_message"] == ["用户拒绝授权"]

    def test_redirect_uri_removed_from_whitelist_returns_400(
        self, api_client, ww_app
    ):
        state, _data = create_public_state(api_client, ww_app)
        ww_app.callback_urls = []
        ww_app.save(update_fields=["callback_urls"])
        resp = callback(api_client, state, code="CODE_1")
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID

    def test_callback_requires_same_browser_as_login_session(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app)
        other_browser = Client()
        rejected = callback(other_browser, state, code="CODE_1")
        assert rejected.status_code == 403
        assert _json(rejected)["code"] == ErrorCode.PARAM_INVALID
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None
        accepted = callback(api_client, state, code="CODE_1")
        assert accepted.status_code == 302
        assert accepted["Location"].startswith(REDIRECT_URI)

    def test_login_callback_returns_exchange_code_not_tokens(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, state="BIZ_STATE")
        resp = callback(api_client, state, code="CODE_1")
        assert resp.status_code == 302
        parsed = urlparse(resp["Location"])
        raw_params = parse_qs(parsed.query)
        assert "access_token" not in raw_params
        assert "refresh_token" not in raw_params
        assert "code" not in raw_params
        assert raw_params["exchange_code"][0]
        assert raw_params["state"] == ["BIZ_STATE"]
        exchange = post_json(api_client, "/api/v1/wework/public/token_exchanges", {
            "app_key": ww_app.app_key,
            "code": raw_params["exchange_code"][0],
        })
        exchange_body = _json(exchange)
        assert exchange.status_code == 200 and exchange_body["code"] == 0
        data = exchange_body["data"]
        assert decode_access_token(data["access_token"])["user_id"] == normal_user.id
        replay = post_json(api_client, "/api/v1/wework/public/token_exchanges", {
            "app_key": ww_app.app_key,
            "code": raw_params["exchange_code"][0],
        })
        assert replay.status_code == 400
        assert _json(replay)["code"] == ErrorCode.PARAM_INVALID

    def test_post_callback_redirect_url_has_no_tokens(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, state="BIZ_STATE")
        resp = post_callback(api_client, state, code="CODE_1")
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0
        data = body["data"]
        assert data["access_token"]
        parsed = urlparse(data["redirect_url"])
        raw_params = parse_qs(parsed.query)
        assert "access_token" not in raw_params
        assert "refresh_token" not in raw_params
        assert "code" not in raw_params
        assert raw_params["exchange_code"][0]
        assert raw_params["state"] == ["BIZ_STATE"]
        exchange = post_json(api_client, "/api/v1/wework/public/token_exchanges", {
            "app_key": ww_app.app_key,
            "code": raw_params["exchange_code"][0],
        })
        assert _json(exchange)["data"]["access_token"] == data["access_token"]


# ==================== 公开绑定物料接口 ====================


class TestPublicBindSessions:
    def test_requires_bearer_token(self, api_client, ww_app):
        resp = post_json(api_client, PUBLIC_BIND_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "scene": "qr",
        })
        body = _json(resp)
        assert resp.status_code == 401
        assert body["code"] == ErrorCode.TOKEN_INVALID
        assert body["message"] == "缺少 Token"

    def test_transient_token_rejected(self, api_client, ww_app, normal_user):
        token = user_token(normal_user, ww_app, transient=True)
        resp = post_json(api_client, PUBLIC_BIND_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "scene": "qr",
        }, token=token)
        body = _json(resp)
        assert resp.status_code == 401
        assert body["code"] == ErrorCode.TOKEN_INVALID
        assert body["message"] == "临时身份不可绑定"

    def test_cross_tenant_token_rejected(self, api_client, ww_app, user_b):
        resp = post_json(api_client, PUBLIC_BIND_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "scene": "qr",
        }, token=user_token(user_b, ww_app))
        body = _json(resp)
        assert resp.status_code == 403
        assert body["code"] == ErrorCode.USER_ACCESS_DENIED

    def test_success_returns_bind_session_and_sets_cookie(
        self, api_client, ww_app, normal_user
    ):
        state, data, resp = create_bind_state(api_client, ww_app, normal_user)
        assert data["purpose"] == "bind"
        assert data["user_id"] == normal_user.id
        assert data["scene"] == "qr"
        assert resp["Cache-Control"] == "no-store"
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.mode == "self_hosted_bind_qr"
        assert record.bind_user_id == normal_user.id
        assert record.app_key == ww_app.app_key
        morsel = resp.cookies[BIND_COOKIE_NAME]
        assert morsel.value
        assert morsel.value != hashlib.sha256(state.encode("utf-8")).hexdigest()
        assert record.browser_token_hash == hashlib.sha256(
            morsel.value.encode("utf-8")
        ).hexdigest()
        assert morsel["httponly"]
        assert morsel["samesite"] == "Lax"
        assert morsel["path"] == "/"
        assert int(morsel["max-age"]) == 600
        assert "HttpOnly" in resp.cookies[BIND_COOKIE_NAME].OutputString()

    def test_oauth_bind_session_returns_authorize_url(
        self, api_client, ww_app, normal_user
    ):
        state, data, _resp = create_bind_state(
            api_client, ww_app, normal_user, scene="oauth"
        )
        assert data["purpose"] == "bind"
        assert data["authorize_url"].endswith(
            f"/api/v1/wework/public/bind_sessions/{state}/authorize"
        )
        assert "open.weixin.qq.com" not in data["authorize_url"]
        assert data["scope"] == "snsapi_base"
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.mode == "self_hosted_bind_oauth"
        assert record.bind_user_id == normal_user.id

    @override_settings(WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT=1)
    def test_rate_limit_exceeded(self, api_client, ww_app, normal_user):
        payload = {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "scene": "qr",
        }
        token = user_token(normal_user, ww_app)
        first = post_json(api_client, PUBLIC_BIND_PATH, payload, token=token)
        assert first.status_code == 200
        second = post_json(api_client, PUBLIC_BIND_PATH, payload, token=token)
        body = _json(second)
        assert second.status_code == 429
        assert body["code"] == ErrorCode.RATE_LIMIT_EXCEEDED


# ==================== 统一回调：绑定 ====================


class TestUnifiedCallbackBind:
    def test_bind_success_redirects_and_clears_cookie(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(
            api_client, ww_app, normal_user, state="BIZ"
        )
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 302
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        parsed, params = parse_location(resp)
        assert parsed.path == "/wecom-bind/confirm"
        assert params["token"][0]
        cleared = resp.cookies[BIND_COOKIE_NAME]
        assert cleared.value == ""
        assert int(cleared["max-age"]) == 0
        assert not SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).exists()
        confirm_resp, confirm_body = confirm_bind(api_client, resp)
        assert confirm_resp.status_code == 200
        assert confirm_body["code"] == 0
        confirm_data = confirm_body["data"]
        assert confirm_data["status"] == "bound"
        assert confirm_data["bound"] is True
        final_parsed, final_params = parse_location(
            {"Location": confirm_data["redirect_url"]}
        )
        assert f"{final_parsed.scheme}://{final_parsed.netloc}{final_parsed.path}" == REDIRECT_URI
        assert final_params["wework_bind"] == ["success"]
        assert final_params["already_bound"] == ["false"]
        assert final_params["state"] == ["BIZ"]
        social = SocialAccount.objects.get(
            tenant_id=normal_user.tenant_id,
            provider="wechat_work",
            open_id=f"{CORPID}:lisi",
        )
        assert social.user_id == normal_user.id
        assert social.identity_type == "internal"
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.used_at is not None
        audit = AuditLog.objects.filter(
            tenant_id=normal_user.tenant_id, action="wechat_work.bind"
        ).latest("id")
        assert audit.actor_id == normal_user.id
        assert audit.detail["already_bound"] is False
        assert audit.detail["login_mode"] == "self_hosted_bind_qr"

    def test_bind_cookie_missing_shows_error_page_without_consuming_state(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        other_browser = Client()
        resp = callback(other_browser, state, code="CODE_BIND")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "同一浏览器中完成绑定" in html
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None
        assert not SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).exists()
        # 原浏览器仍可使用该 state 完成绑定（需在确认页显式确认）
        ok = callback(api_client, state, code="CODE_BIND")
        assert ok.status_code == 302
        confirm_resp, confirm_body = confirm_bind(api_client, ok)
        assert confirm_resp.status_code == 200
        assert confirm_body["code"] == 0
        _parsed, params = parse_location(
            {"Location": confirm_body["data"]["redirect_url"]}
        )
        assert params["wework_bind"] == ["success"]
        assert SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work", open_id=f"{CORPID}:lisi"
        ).exists()

    def test_bind_cookie_mismatch_shows_error_page(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        forged = Client()
        forged.cookies[BIND_COOKIE_NAME] = "not-the-right-hash"
        resp = callback(forged, state, code="CODE_BIND")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "同一浏览器中完成绑定" in html
        assert resp.cookies[BIND_COOKIE_NAME].value == ""
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None
        assert not SocialAccount.objects.filter(
            tenant_id=normal_user.tenant_id, provider="wechat_work"
        ).exists()

    def test_bind_confirm_page_and_cancel_action(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        parsed, params = parse_location(resp)
        token = params["token"][0]
        page = api_client.get("/wecom-bind/confirm", {"token": token})
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "确认绑定企业微信" in html
        assert "确认绑定" in html
        assert "所属企业" in html
        assert "测试企业" in html
        cancel_resp, cancel_body = confirm_bind(api_client, resp, action="cancel")
        assert cancel_resp.status_code == 200
        assert cancel_body["code"] == 0
        assert cancel_body["data"]["status"] == "cancelled"
        assert cancel_body["data"]["message"] == "已取消绑定，请返回应用重新发起绑定"
        assert "redirect_url" not in cancel_body["data"]
        assert not SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).exists()
        replay = post_json(api_client, "/api/v1/public/wecom-bind/confirm", {
            "token": token, "action": "confirm",
        })
        assert replay.status_code == 400
        assert _json(replay)["code"] == ErrorCode.PARAM_INVALID

    def test_bind_identity_already_bound_shows_error_page(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        owner = User.objects.create_user(
            tenant=normal_user.tenant, username="owner", password="test1234"
        )
        existing = SocialAccount.objects.create(
            user=owner, provider="wechat_work",
            open_id=f"{CORPID}:lisi", identity_type="internal",
        )
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "该企业微信身份已绑定其他账号" in html
        assert resp.cookies[BIND_COOKIE_NAME].value == ""
        assert not WeChatWorkPendingBind.objects.exists()
        existing.refresh_from_db()
        assert existing.user_id == owner.id
        assert not SocialAccount.objects.filter(user=normal_user).exists()

    def test_bind_same_corp_other_identity_shows_error_page(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:other_identity", identity_type="internal",
        )
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "该账号在当前企业已绑定其他企业微信身份" in html
        assert "请联系管理员解绑" in html
        assert "CorpID" not in html
        assert resp.cookies[BIND_COOKIE_NAME].value == ""
        assert not WeChatWorkPendingBind.objects.exists()

    def test_bind_other_corp_allowed_and_keeps_existing_binding(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        existing = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id="ww_other_corp:lisi", identity_type="internal",
        )
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 302
        parsed_confirm = urlparse(resp["Location"])
        assert parsed_confirm.path == "/wecom-bind/confirm"
        assert parse_qs(parsed_confirm.query).get("token")
        confirm_resp, confirm_body = confirm_bind(api_client, resp)
        assert confirm_resp.status_code == 200, confirm_body
        assert confirm_body["data"]["redirect_url"]
        existing.refresh_from_db()
        assert existing.user_id == normal_user.id
        bindings = SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        )
        assert bindings.count() == 2
        assert set(bindings.values_list("open_id", flat=True)) == {
            "ww_other_corp:lisi", f"{CORPID}:lisi",
        }

    def test_bind_account_tenant_mismatch_shows_error_page(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        other_tenant = Tenant.objects.create(name="其他企业", slug="other_tenant")
        User.objects.filter(id=normal_user.id).update(tenant_id=other_tenant.id)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "不属于当前应用租户" in html
        assert not WeChatWorkPendingBind.objects.exists()

    def test_bind_conflict_after_confirm_shows_error_without_redirect(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 302
        assert resp.cookies[BIND_COOKIE_NAME].value == ""
        owner = User.objects.create_user(
            tenant=normal_user.tenant, username="owner", password="test1234"
        )
        existing = SocialAccount.objects.create(
            user=owner, provider="wechat_work",
            open_id=f"{CORPID}:lisi", identity_type="internal",
        )
        confirm_resp, confirm_body = confirm_bind(api_client, resp)
        assert confirm_resp.status_code == 409
        assert confirm_body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert "其他账号" in confirm_body["message"]
        assert not (confirm_body.get("data") or {}).get("redirect_url")
        existing.refresh_from_db()
        assert existing.user_id == owner.id
        assert not SocialAccount.objects.filter(user=normal_user).exists()

    def test_confirm_inactive_shows_specific_reason_without_redirect(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 302
        token = parse_qs(urlparse(resp["Location"]).query)["token"][0]
        normal_user.status = 0
        normal_user.save(update_fields=["status"])
        page = api_client.get("/wecom-bind/confirm", {"token": token})
        assert page.status_code == 403
        html = page.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "账号已被禁用，无法完成绑定" in html
        confirm_resp, confirm_body = confirm_bind(api_client, resp)
        assert confirm_resp.status_code == 403
        assert confirm_body["code"] == ErrorCode.USER_DISABLED
        assert confirm_body["message"] == "账号已被禁用，无法完成绑定"
        assert not (confirm_body.get("data") or {}).get("redirect_url")
        assert not SocialAccount.objects.filter(user=normal_user).exists()

    def test_confirm_tenant_mismatch_shows_specific_reason(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 302
        other_tenant = Tenant.objects.create(name="其他企业", slug="confirm_other_tenant")
        User.objects.filter(id=normal_user.id).update(tenant_id=other_tenant.id)
        confirm_resp, confirm_body = confirm_bind(api_client, resp)
        assert confirm_resp.status_code == 403
        assert confirm_body["code"] == ErrorCode.USER_ACCESS_DENIED
        assert "不属于当前应用租户" in confirm_body["message"]
        assert not (confirm_body.get("data") or {}).get("redirect_url")
        assert not SocialAccount.objects.filter(
            tenant_id=ww_app.tenant_id, provider="wechat_work"
        ).exists()

    def test_bind_disabled_user_shows_error_page(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        normal_user.status = 0
        normal_user.save(update_fields=["status"])
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "账号已被禁用" in html
        assert resp.cookies[BIND_COOKIE_NAME].value == ""
        assert not SocialAccount.objects.filter(
            tenant_id=normal_user.tenant_id, provider="wechat_work"
        ).exists()

    def test_bind_invalid_state_returns_400_json(self, api_client):
        resp = callback(api_client, "not_exist_state", code="CODE_BIND")
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"


# ==================== 统一回调 POST JSON 变体（服务端转发模式） ====================


class TestUnifiedCallbackPostLogin:
    def test_login_success_returns_tokens_and_redirect_url(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, state="BIZ_STATE")
        resp = post_callback(api_client, state, code="CODE_1")
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"
        body = _json(resp)
        assert body["code"] == 0
        data = body["data"]
        assert data["status"] == "success"
        assert data["persisted"] is True
        assert data["created_new_user"] is False
        assert data["must_change_password"] is False
        access = decode_access_token(data["access_token"])
        assert access["user_id"] == normal_user.id
        assert access["login_mode"] == "self_hosted_qr"
        assert data["refresh_token"]
        parsed, params = parse_location({"Location": data["redirect_url"]})
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
        assert params["access_token"][0] == data["access_token"]
        assert params["state"] == ["BIZ_STATE"]
        assert WeChatWorkAuthState.objects.get(state=state).used_at is not None

    def test_login_unbound_returns_need_account_choice(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        state, _data = create_public_state(api_client, ww_app)
        resp = post_callback(api_client, state, code="CODE_1")
        assert resp.status_code == 200
        body = _json(resp)
        assert body["code"] == 0
        data = body["data"]
        assert data["status"] == "need_account_choice"
        assert data["pending_token"]
        assert "/wecom-login/choice?token=" in data["choice_url"]
        assert data["redirect_url"] == data["choice_url"]
        assert data["expires_in"] == 600
        assert PENDING_COOKIE_NAME not in resp.cookies
        assert not User.objects.filter(tenant_id=ww_app.tenant_id).exists()

    def test_login_state_replay_returns_400(self, api_client, ww_app, normal_user, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app)
        first = post_callback(api_client, state, code="CODE_1")
        assert first.status_code == 200
        second = post_callback(api_client, state, code="CODE_1")
        body = _json(second)
        assert second.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"

    def test_login_disabled_user_returns_error_json_with_redirect_url(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        disabled = User.objects.create_user(
            tenant=ww_app.tenant, username="disabled_ww_json",
            password="test1234", user_type="internal", status=0,
        )
        SocialAccount.objects.create(
            user=disabled, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, state="S")
        resp = post_callback(api_client, state, code="CODE_1")
        body = _json(resp)
        assert resp.status_code == 403
        assert body["code"] == ErrorCode.USER_DISABLED
        assert body["message"] == "账号已被禁用"
        _parsed, params = parse_location({"Location": body["data"]["redirect_url"]})
        assert params["error_code"] == [str(ErrorCode.USER_DISABLED)]
        assert params["state"] == ["S"]
        assert "access_token" not in params
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "user_disabled"

    def test_login_user_denied_returns_400_without_code(
        self, api_client, ww_app
    ):
        state, _data = create_public_state(api_client, ww_app)
        resp = post_callback(
            api_client, state, error="access_denied", error_description="用户取消授权"
        )
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "用户取消授权"
        _parsed, params = parse_location({"Location": body["data"]["redirect_url"]})
        assert params["error_code"] == [str(ErrorCode.PARAM_INVALID)]
        assert WeChatWorkAuthState.objects.get(state=state).used_at is not None

    def test_login_missing_code_returns_400(self, api_client, ww_app):
        state, _data = create_public_state(api_client, ww_app)
        resp = post_callback(api_client, state)
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_MISSING
        assert body["message"] == "缺少必要参数: code"
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None


class TestUnifiedCallbackPostBind:
    def test_bind_success_returns_json_and_redirect_url(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(
            api_client, ww_app, normal_user, state="BIZ"
        )
        resp = post_callback(
            api_client, state, code="CODE_BIND", token=user_token(normal_user, ww_app)
        )
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"
        body = _json(resp)
        assert body["code"] == 0
        data = body["data"]
        assert data["status"] == "need_confirmation"
        assert data["confirm_token"]
        assert data["confirm_url"].endswith(f"/wecom-bind/confirm?token={data['confirm_token']}")
        assert not SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).exists()
        confirm_resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": data["confirm_token"], "action": "confirm"},
        )
        assert confirm_resp.status_code == 200
        confirm_body = _json(confirm_resp)
        assert confirm_body["code"] == 0
        confirm_data = confirm_body["data"]
        assert confirm_data["status"] == "bound"
        assert confirm_data["bound"] is True
        assert confirm_data["already_bound"] is False
        assert confirm_data["wework_bind"] == "success"
        parsed, params = parse_location({"Location": confirm_data["redirect_url"]})
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
        assert params["wework_bind"] == ["success"]
        assert params["already_bound"] == ["false"]
        assert params["state"] == ["BIZ"]
        social = SocialAccount.objects.get(
            tenant_id=normal_user.tenant_id,
            provider="wechat_work",
            open_id=f"{CORPID}:lisi",
        )
        assert social.user_id == normal_user.id
        assert WeChatWorkAuthState.objects.get(state=state).used_at is not None

    def test_bind_requires_bearer_without_consuming_state(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        missing = post_callback(api_client, state, code="CODE_BIND")
        body = _json(missing)
        assert missing.status_code == 401
        assert body["code"] == ErrorCode.TOKEN_INVALID
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None
        ok = post_callback(
            api_client, state, code="CODE_BIND", token=user_token(normal_user, ww_app)
        )
        assert ok.status_code == 200
        assert _json(ok)["data"]["status"] == "need_confirmation"

    def test_bind_wrong_user_bearer_returns_403_without_consuming_state(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        other = User.objects.create_user(
            tenant=ww_app.tenant, username="other_bind_user",
            password="test1234", user_type="internal",
        )
        state, _data, _resp = create_bind_state(api_client, ww_app, normal_user)
        resp = post_callback(
            api_client, state, code="CODE_BIND", token=user_token(other, ww_app)
        )
        body = _json(resp)
        assert resp.status_code == 403
        assert body["code"] == ErrorCode.USER_ACCESS_DENIED
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None
        assert not SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).exists()

    def test_bind_conflict_returns_409_with_redirect_url(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        owner = User.objects.create_user(
            tenant=ww_app.tenant, username="owner_bind_user",
            password="test1234", user_type="internal",
        )
        existing = SocialAccount.objects.create(
            user=owner, provider="wechat_work",
            open_id=f"{CORPID}:lisi", identity_type="internal",
        )
        state, _data, _resp = create_bind_state(
            api_client, ww_app, normal_user, state="BIZ"
        )
        resp = post_callback(
            api_client, state, code="CODE_BIND", token=user_token(normal_user, ww_app)
        )
        body = _json(resp)
        assert resp.status_code == 409
        assert body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert "已绑定其他账号" in body["message"]
        assert "请联系管理员解绑" in body["message"]
        redirect_url = body["data"]["redirect_url"]
        parsed, params = parse_location({"Location": redirect_url})
        assert parsed.path == "/wecom-bind/error"
        assert params["token"]
        assert "wework_bind" not in params
        error_page = api_client.get(f"{parsed.path}?{parsed.query}")
        assert error_page.status_code == 200
        error_html = error_page.content.decode("utf-8")
        assert "绑定未完成" in error_html
        assert "已绑定其他账号" in error_html
        assert "请联系管理员解绑" in error_html
        existing.refresh_from_db()
        assert existing.user_id == owner.id
        assert not SocialAccount.objects.filter(user=normal_user).exists()
        assert not WeChatWorkPendingBind.objects.exists()

    def test_bind_other_corp_allowed_returns_confirmation(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        existing = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id="ww_other_corp:lisi", identity_type="internal",
        )
        state, _data, _resp = create_bind_state(
            api_client, ww_app, normal_user, state="BIZ"
        )
        resp = post_callback(
            api_client, state, code="CODE_BIND", token=user_token(normal_user, ww_app)
        )
        body = _json(resp)
        assert resp.status_code == 200
        assert body["data"]["status"] == "need_confirmation"
        confirm_resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": body["data"]["confirm_token"], "action": "confirm"},
        )
        confirm_body = _json(confirm_resp)
        assert confirm_resp.status_code == 200, confirm_body
        assert confirm_body["data"]["redirect_url"]
        existing.refresh_from_db()
        assert existing.user_id == normal_user.id
        assert SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).count() == 2

    def test_bind_same_corp_conflict_returns_409_with_error_page_url(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:other_identity", identity_type="internal",
        )
        state, _data, _resp = create_bind_state(
            api_client, ww_app, normal_user, state="BIZ"
        )
        resp = post_callback(
            api_client, state, code="CODE_BIND", token=user_token(normal_user, ww_app)
        )
        body = _json(resp)
        assert resp.status_code == 409
        assert body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert "该账号在当前企业已绑定其他企业微信身份" in body["message"]
        assert "请联系管理员解绑" in body["message"]
        assert "CorpID" not in body["message"]
        redirect_url = body["data"]["redirect_url"]
        parsed, params = parse_location({"Location": redirect_url})
        assert parsed.path == "/wecom-bind/error"
        assert params["token"]
        error_page = api_client.get(f"{parsed.path}?{parsed.query}")
        assert error_page.status_code == 200
        error_html = error_page.content.decode("utf-8")
        assert "该账号在当前企业已绑定其他企业微信身份" in error_html
        assert "请联系管理员解绑" in error_html
        assert not WeChatWorkPendingBind.objects.exists()

    def test_bind_invalid_state_returns_400_json(self, api_client, normal_user, ww_app):
        resp = post_callback(
            api_client, "not_exist_state", code="CODE_BIND",
            token=user_token(normal_user, ww_app),
        )
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"


# ==================== 一键登录浏览器绑定入口 ====================

LOGIN_COOKIE_BASE = "uais_wework_login_state"


def _login_cookie_name(state):
    return f"{LOGIN_COOKIE_BASE}_{state[-12:]}"


def login_authorize_entry(client, state):
    return client.get(f"/api/v1/wework/public/login_sessions/{state}/authorize")


def bind_authorize_entry(client, state):
    return client.get(f"/api/v1/wework/public/bind_sessions/{state}/authorize")


class TestBrowserBindingEntry:
    def test_login_authorize_entry_binds_first_party_cookie_and_redirects_to_wechat(
        self, api_client, ww_app
    ):
        state, _data = create_public_state(api_client, ww_app, scene="oauth")
        # 模拟跨站 XHR（login_sessions）下发的 Cookie 被浏览器拦截
        api_client.cookies.clear()

        resp = login_authorize_entry(api_client, state)
        assert resp.status_code == 302
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        parsed = urlparse(resp["Location"])
        assert parsed.scheme == "https"
        assert parsed.netloc == "open.weixin.qq.com"
        assert parsed.path == "/connect/oauth2/authorize"
        params = parse_qs(parsed.query)
        assert params["appid"] == [CORPID]
        assert params["agentid"] == [AGENTID]
        assert params["redirect_uri"] == [REDIRECT_URI]
        assert params["scope"] == ["snsapi_base"]
        assert params["state"] == [state]

        cookie_name = _login_cookie_name(state)
        morsel = resp.cookies[cookie_name]
        assert morsel.value
        assert morsel["httponly"]
        assert morsel["samesite"] == "Lax"
        assert morsel["path"] == "/"
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.browser_token_hash == hashlib.sha256(
            morsel.value.encode("utf-8")
        ).hexdigest()

    def test_login_authorize_entry_invalid_state_returns_400(self, api_client):
        resp = login_authorize_entry(api_client, "ww_state_not_exist")
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert body["message"] == "state 无效或已过期"

    def test_get_callback_succeeds_after_cross_site_login_cookie_cleared(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state, _data = create_public_state(api_client, ww_app, scene="oauth")
        api_client.cookies.clear()

        entry = login_authorize_entry(api_client, state)
        assert entry.status_code == 302
        resp = callback(api_client, state, code="CODE_1")
        assert resp.status_code == 302
        assert resp["Location"].startswith(REDIRECT_URI)

    def test_post_callback_choice_succeeds_after_cross_site_login_cookie_cleared(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        state, _data = create_public_state(api_client, ww_app, scene="oauth")
        api_client.cookies.clear()
        assert login_authorize_entry(api_client, state).status_code == 302

        resp = post_callback(api_client, state, code="CODE_1")
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        pending_token = body["data"]["pending_token"]

        accepted = api_client.get(f"/api/v1/public/wecom-login/{pending_token}")
        assert accepted.status_code == 200
        other_browser = Client()
        denied = other_browser.get(f"/api/v1/public/wecom-login/{pending_token}")
        assert denied.status_code == 403

    def test_choice_accepts_login_cookie_even_with_stale_pending_cookie(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        state, _data = create_public_state(api_client, ww_app, scene="oauth")
        api_client.cookies.clear()
        assert login_authorize_entry(api_client, state).status_code == 302
        resp = post_callback(api_client, state, code="CODE_1")
        pending_token = _json(resp)["data"]["pending_token"]

        # 历史遗留的 pending Cookie 不应遮蔽仍然有效的登录态 Cookie
        api_client.cookies["uais_wecom_pending"] = "stale-browser-token"
        info = api_client.get(f"/api/v1/public/wecom-login/{pending_token}")
        assert info.status_code == 200

    def test_multiple_oauth_sessions_keep_independent_browser_cookies(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state_one, _data = create_public_state(api_client, ww_app, scene="oauth")
        assert login_authorize_entry(api_client, state_one).status_code == 302

        # 页面重新初始化再次发起登录，新会话只写自己的 Cookie 名
        state_two, _data = create_public_state(
            api_client, ww_app, scene="oauth", state="SECOND"
        )
        assert state_two != state_one
        assert api_client.cookies[_login_cookie_name(state_one)].value

        resp = callback(api_client, state_one, code="CODE_1")
        assert resp.status_code == 302
        assert resp["Location"].startswith(REDIRECT_URI)

    def test_bind_authorize_entry_binds_browser_cookie_and_redirects(
        self, api_client, ww_app, normal_user
    ):
        state, _data, _resp = create_bind_state(
            api_client, ww_app, normal_user, scene="oauth"
        )
        api_client.cookies.clear()

        resp = bind_authorize_entry(api_client, state)
        assert resp.status_code == 302
        parsed = urlparse(resp["Location"])
        assert parsed.netloc == "open.weixin.qq.com"
        params = parse_qs(parsed.query)
        assert params["state"] == [state]
        morsel = resp.cookies[BIND_COOKIE_NAME]
        assert morsel.value
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.browser_token_hash == hashlib.sha256(
            morsel.value.encode("utf-8")
        ).hexdigest()


# ==================== 绑定导入企微手机号 ====================


class TestBindPhoneImport:
    def _create_pending_bind(
        self, api_client, ww_app, user, monkeypatch, mobile="13800138000"
    ):
        patch_wechat(
            monkeypatch,
            user_detail={
                "errcode": 0, "name": "张三", "mobile": mobile, "department": [1],
            },
            getuserdetail={
                "errcode": 0, "name": "张三", "mobile": mobile,
                "department_name": "研发部",
            },
        )
        state, _data, _resp = create_bind_state(api_client, ww_app, user)
        resp = callback(api_client, state, code="CODE_BIND")
        assert resp.status_code == 302
        return parse_location(resp)

    def test_bind_confirm_page_shows_import_phone_checked_by_default(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _parsed, params = self._create_pending_bind(
            api_client, ww_app, normal_user, monkeypatch
        )
        token = params["token"][0]
        page = api_client.get(f"/wecom-bind/confirm?token={token}")
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "导入企业微信手机号" in html
        assert 'id="import-phone"' in html
        assert "138****8000" in html
        assert 'id="import-phone" checked' in html
        assert 'id="success-view"' in html
        assert "绑定成功" in html
        assert "即将跳转回应用" in html
        assert "setTimeout" in html

    def test_bind_confirm_imports_wecom_phone_by_default(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _parsed, params = self._create_pending_bind(
            api_client, ww_app, normal_user, monkeypatch
        )
        token = params["token"][0]
        resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": token, "action": "confirm"},
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        assert body["data"]["phone_imported"] is True
        normal_user.refresh_from_db()
        assert normal_user.phone == "13800138000"

    def test_bind_confirm_skips_import_when_unchecked(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _parsed, params = self._create_pending_bind(
            api_client, ww_app, normal_user, monkeypatch
        )
        token = params["token"][0]
        resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": token, "action": "confirm", "import_phone": False},
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        assert body["data"]["phone_imported"] is False
        normal_user.refresh_from_db()
        assert not (normal_user.phone or "").strip()
        assert SocialAccount.objects.filter(
            tenant_id=normal_user.tenant_id, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        ).exists()

    def test_bind_confirm_hides_option_and_keeps_existing_phone(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        normal_user.phone = "13900001111"
        normal_user.save(update_fields=["phone"])
        _parsed, params = self._create_pending_bind(
            api_client, ww_app, normal_user, monkeypatch
        )
        token = params["token"][0]
        page = api_client.get(f"/wecom-bind/confirm?token={token}")
        assert "导入企业微信手机号" not in page.content.decode("utf-8")
        resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": token, "action": "confirm"},
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        assert body["data"]["phone_imported"] is False
        normal_user.refresh_from_db()
        assert normal_user.phone == "13900001111"

    def test_bind_confirm_skips_import_when_phone_conflicts(
        self, api_client, ww_app, normal_user, tenant_default, monkeypatch
    ):
        User.objects.create_user(
            tenant=tenant_default, username="phone_owner", password="test1234",
            phone="13800138000",
        )
        _parsed, params = self._create_pending_bind(
            api_client, ww_app, normal_user, monkeypatch
        )
        token = params["token"][0]
        resp = post_json(
            api_client, "/api/v1/public/wecom-bind/confirm",
            {"token": token, "action": "confirm"},
        )
        body = _json(resp)
        assert resp.status_code == 200 and body["code"] == 0, body
        assert body["data"]["phone_imported"] is False
        normal_user.refresh_from_db()
        assert not (normal_user.phone or "").strip()
        assert SocialAccount.objects.filter(
            tenant_id=tenant_default.id, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        ).exists()
