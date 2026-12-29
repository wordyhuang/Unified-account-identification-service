import hashlib
import hmac
import importlib
import json
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.apps import apps as django_apps
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.accounts import wechat_work_utils as wtu
from apps.accounts.models import SocialAccount, Tenant, User, WeChatWorkAuthState
from apps.applications.models import Application
from apps.audit.models import AuditLog
from common.errors import ErrorCode
from common.token_security import CacheUnavailableError
from common.utils import create_access_token, decode_access_token

CORPID = "ww1234567890"
AGENTID = "1000002"
WB_SECRET = "ww_secret_abc"
REDIRECT_URI = "https://app.example.com/wework/callback"
REDIRECT_URI_2 = "https://app.example.com/wework/callback2"
LOGIN_PATH = "/api/v1/wework/self_hosted_qr/login_sessions"
EXCHANGE_PATH = "/api/v1/wework/self_hosted_qr/token_exchanges"
SELF_HOSTED_LOGIN_PATH = "/api/v1/wework/self_hosted/login_sessions"
SELF_HOSTED_EXCHANGE_PATH = "/api/v1/wework/self_hosted/token_exchanges"
HOSTED_CALLBACK_PATH = "/api/v1/auth/wechat_work/callback"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="自托管企微应用",
        app_key="wwkey001",
        app_secret="ww_app_secret",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WB_SECRET,
        unpersisted_user_policy="auto_create",
    )


@pytest.fixture
def pass_app(ww_app):
    ww_app.unpersisted_user_policy = "pass_without_persist"
    ww_app.default_access_user_types = ["internal", "external"]
    ww_app.save()
    return ww_app


class FakeWeChat:
    def __init__(self, token=None, userinfo=None, user_detail=None,
                 getuserdetail=None):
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
        self.calls = []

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
        self.calls.append(("GET", url, params))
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
        self.calls.append(("POST", url, {"params": params, "body": json}))
        if url.endswith("/cgi-bin/auth/getuserdetail"):
            return self._resp(self._next(self.getuserdetail))
        raise AssertionError(f"unexpected POST {url}")


def patch_wechat(monkeypatch, **kwargs):
    fake = FakeWeChat(**kwargs)
    monkeypatch.setattr(wtu.requests, "get", fake.get)
    monkeypatch.setattr(wtu.requests, "post", fake.post)
    return fake


def make_headers(app, path, raw_body, ts=None, nonce=None, secret=None,
                 app_key=None, content_type="application/json"):
    timestamp = ts if ts is not None else str(int(time.time()))
    nonce_value = nonce if nonce is not None else secrets.token_hex(8)
    key = app_key if app_key is not None else app.app_key
    body_hash = hashlib.sha256(raw_body).hexdigest()
    source = "\n".join(["POST", path, key, timestamp, nonce_value, body_hash])
    signing_secret = secret if secret is not None else app.app_secret
    signature = hmac.new(
        signing_secret.encode("utf-8"), source.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "content_type": content_type,
        "HTTP_X_APP_KEY": key,
        "HTTP_X_TIMESTAMP": timestamp,
        "HTTP_X_NONCE": nonce_value,
        "HTTP_X_SIGNATURE": signature,
    }


def post_signed(client, app, path, payload=None, raw_body=None, **overrides):
    if raw_body is None:
        raw_body = json.dumps(
            payload if payload is not None else {}, ensure_ascii=False
        ).encode("utf-8")
    headers = make_headers(app, path, raw_body, **overrides)
    content_type = headers.pop("content_type")
    return client.post(path, data=raw_body, content_type=content_type, **headers)


def create_login_session(client, app, redirect_uri=REDIRECT_URI, **overrides):
    resp = post_signed(
        client, app, LOGIN_PATH, {"redirect_uri": redirect_uri}, **overrides
    )
    return resp, _json(resp)


def create_self_hosted_state(client, app, redirect_uri=REDIRECT_URI):
    resp, body = create_login_session(client, app, redirect_uri=redirect_uri)
    assert resp.status_code == 200, body
    return body["data"]["state"]


def create_scene_session(client, app, payload, path=SELF_HOSTED_LOGIN_PATH, **overrides):
    resp = post_signed(client, app, path, payload, **overrides)
    return resp, _json(resp)


def create_oauth_state(client, app, scope="snsapi_base", redirect_uri=REDIRECT_URI):
    resp, body = create_scene_session(client, app, {
        "redirect_uri": redirect_uri,
        "scene": "oauth",
        "scope": scope,
    })
    assert resp.status_code == 200, body
    return body["data"]["state"]


def pending_new_account(client, token, password="NewPass1234"):
    """企微登录未绑定：选择没有账号，设密后新建并绑定"""
    resp = client.post(
        f"/api/v1/public/wecom-login/{token}/new-account",
        {"password": password, "confirm_password": password, "confirm_bind": True},
        content_type="application/json",
    )
    body = _json(resp)
    assert resp.status_code == 200 and body["code"] == 0, body
    return body["data"]


def pending_login_existing(client, token, account, password="test1234"):
    """企微登录未绑定：选择我有账号，登录已有账号后绑定"""
    resp = client.post(
        f"/api/v1/public/wecom-login/{token}/login",
        {"account": account, "password": password, "confirm_bind": True},
        content_type="application/json",
    )
    body = _json(resp)
    assert resp.status_code == 200 and body["code"] == 0, body
    return body["data"]


def redirect_params(data):
    """解析账号选择完成后回跳应用地址中的一次性交换码并换取登录结果"""
    parsed = urlparse(data["redirect_url"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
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
    return params


# ==================== 签名与请求头鉴权 ====================


class TestSignedRequestAuth:
    def test_missing_headers_rejected(self, api_client, ww_app):
        resp = api_client.post(
            LOGIN_PATH,
            data=json.dumps({"redirect_uri": REDIRECT_URI}),
            content_type="application/json",
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10003

    @pytest.mark.parametrize("override", [
        {"app_key": "bad key!"},
        {"ts": "123456789"},
        {"nonce": "short"},
        {"nonce": "a" * 65},
        {"secret": "wrong_secret"},
    ])
    def test_malformed_or_bad_signature_rejected(self, api_client, ww_app, override):
        resp = post_signed(
            api_client, ww_app, LOGIN_PATH, {"redirect_uri": REDIRECT_URI},
            **override,
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10003

    def test_uppercase_signature_rejected(self, api_client, ww_app):
        raw = json.dumps({"redirect_uri": REDIRECT_URI}).encode("utf-8")
        headers = make_headers(ww_app, LOGIN_PATH, raw)
        headers["HTTP_X_SIGNATURE"] = headers["HTTP_X_SIGNATURE"].upper()
        content_type = headers.pop("content_type")
        resp = api_client.post(
            LOGIN_PATH, data=raw, content_type=content_type, **headers
        )
        assert resp.status_code == 401

    def test_expired_timestamp_rejected(self, api_client, ww_app):
        ts = str(int(time.time()) - 301)
        resp = post_signed(
            api_client, ww_app, LOGIN_PATH, {"redirect_uri": REDIRECT_URI}, ts=ts
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10003

    def test_unknown_app_key_rejected(self, api_client, ww_app):
        resp = post_signed(
            api_client, ww_app, LOGIN_PATH, {"redirect_uri": REDIRECT_URI},
            app_key="notexistkey",
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10003

    def test_disabled_app_forbidden(self, api_client, ww_app):
        ww_app.status = False
        ww_app.save(update_fields=["status"])
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 403
        assert body["code"] == -10502

    def test_disabled_tenant_forbidden(self, api_client, ww_app, tenant_default):
        tenant_default.status = False
        tenant_default.save(update_fields=["status"])
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 403
        assert body["code"] == -10205

    def test_nonce_replay_rejected(self, api_client, ww_app):
        nonce = secrets.token_hex(8)
        raw = json.dumps({"redirect_uri": REDIRECT_URI}).encode("utf-8")
        headers = make_headers(ww_app, LOGIN_PATH, raw, nonce=nonce)
        content_type = headers.pop("content_type")
        first = api_client.post(
            LOGIN_PATH, data=raw, content_type=content_type, **headers
        )
        assert first.status_code == 200
        headers = make_headers(ww_app, LOGIN_PATH, raw, nonce=nonce)
        content_type = headers.pop("content_type")
        second = api_client.post(
            LOGIN_PATH, data=raw, content_type=content_type, **headers
        )
        assert second.status_code == 401
        assert _json(second)["code"] == -10003

    def test_query_string_rejected(self, api_client, ww_app):
        raw = json.dumps({"redirect_uri": REDIRECT_URI}).encode("utf-8")
        headers = make_headers(ww_app, LOGIN_PATH, raw)
        content_type = headers.pop("content_type")
        resp = api_client.post(
            LOGIN_PATH + "?foo=1", data=raw, content_type=content_type, **headers
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_body_too_large_rejected(self, api_client, ww_app):
        raw = b'{"redirect_uri":"' + b"a" * 16384 + b'"}'
        resp = post_signed(api_client, ww_app, LOGIN_PATH, raw_body=raw)
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_bad_content_type_rejected(self, api_client, ww_app):
        resp = post_signed(
            api_client, ww_app, LOGIN_PATH, {"redirect_uri": REDIRECT_URI},
            content_type="text/plain",
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10003

    def test_content_type_with_charset_accepted(self, api_client, ww_app):
        resp = post_signed(
            api_client, ww_app, LOGIN_PATH, {"redirect_uri": REDIRECT_URI},
            content_type="application/json; charset=utf-8",
        )
        assert resp.status_code == 200

    def test_trailing_slash_not_matched(self, api_client, ww_app):
        raw = json.dumps({"redirect_uri": REDIRECT_URI}).encode("utf-8")
        headers = make_headers(ww_app, LOGIN_PATH + "/", raw)
        content_type = headers.pop("content_type")
        resp = api_client.post(
            LOGIN_PATH + "/", data=raw, content_type=content_type, **headers
        )
        assert resp.status_code == 404

    def test_non_post_method_rejected(self, api_client, ww_app):
        resp = api_client.get(LOGIN_PATH)
        assert resp.status_code == 405

    def test_invalid_json_rejected(self, api_client, ww_app):
        resp = post_signed(api_client, ww_app, LOGIN_PATH, raw_body=b"not-json")
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_cache_unavailable_fail_closed(self, api_client, ww_app, monkeypatch):
        from apps.wework import auth as wework_auth

        def _boom(*args, **kwargs):
            raise CacheUnavailableError("cache down")

        monkeypatch.setattr(wework_auth, "consume_request_nonce", _boom)
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 503
        assert body["code"] == -10901


# ==================== 创建登录会话 ====================


class TestLoginSessions:
    def test_success(self, api_client, ww_app):
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 200
        assert body["code"] == 0
        data = body["data"]
        assert data["appid"] == CORPID
        assert data["agentid"] == AGENTID
        assert data["redirect_uri"] == REDIRECT_URI
        assert data["expires_in"] == 600
        assert data["js_sdk_url"].startswith("https://wwcdn.weixin.qq.com/")
        assert data["state"].startswith("ww_state_")
        parsed = urlparse(data["qr_login_url"])
        assert parsed.netloc == "login.work.weixin.qq.com"
        query = parse_qs(parsed.query)
        assert query["login_type"] == ["CorpApp"]
        assert query["appid"] == [CORPID]
        assert query["agentid"] == [AGENTID]
        assert query["redirect_uri"] == [REDIRECT_URI]
        assert query["state"] == [data["state"]]
        assert resp["Cache-Control"] == "no-store"
        state_record = WeChatWorkAuthState.objects.get(state=data["state"])
        assert state_record.mode == "self_hosted_qr"
        assert state_record.app_key == ww_app.app_key
        assert state_record.redirect_uri == REDIRECT_URI
        assert state_record.used_at is None

    def test_missing_redirect_uri(self, api_client, ww_app):
        resp = post_signed(api_client, ww_app, LOGIN_PATH, {})
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10601

    @pytest.mark.parametrize("redirect_uri", [
        "http://app.example.com/callback",
        "https://app.example.com/callback#frag",
        "not-a-url",
        "https://app.example.com/" + "a" * 520,
    ])
    def test_invalid_redirect_uri_format(self, api_client, ww_app, redirect_uri):
        resp, body = create_login_session(api_client, ww_app, redirect_uri=redirect_uri)
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_redirect_uri_not_in_whitelist(self, api_client, ww_app):
        resp, body = create_login_session(
            api_client, ww_app, redirect_uri="https://evil.example.com/callback"
        )
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_config_incomplete(self, api_client, ww_app):
        ww_app.wechat_work_agentid = ""
        ww_app.save(update_fields=["wechat_work_agentid"])
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 400
        assert body["code"] == -10801

    def test_secret_decryption_failure(self, api_client, ww_app):
        Application.objects.filter(pk=ww_app.pk).update(
            wechat_work_secret="enc:v1:not-valid-ciphertext"
        )
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 500
        assert body["code"] == -10901

    def test_policy_invalid(self, api_client, ww_app):
        ww_app.unpersisted_user_policy = "pass_without_persist"
        ww_app.default_access_user_types = ["internal"]
        ww_app.save()
        resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_js_sdk_url_invalid(self, api_client, ww_app):
        with override_settings(WECHAT_WORK_JS_SDK_URL="https://evil.example.com/wwLogin.js"):
            resp, body = create_login_session(api_client, ww_app)
        assert resp.status_code == 500
        assert body["code"] == -10901

    @override_settings(WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT=1)
    def test_rate_limit_exceeded(self, api_client, ww_app):
        first, _ = create_login_session(api_client, ww_app)
        assert first.status_code == 200
        second, body = create_login_session(api_client, ww_app)
        assert second.status_code == 429
        assert body["code"] == -10401


# ==================== 换取 Token ====================


class TestTokenExchanges:
    def test_success_auto_create_user(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1",
            "state": state,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        body = _json(resp)
        assert body["code"] == 0
        data = body["data"]
        assert resp["Cache-Control"] == "no-store"
        # 未绑定企业微信身份不再自动建号，返回账号选择凭证
        assert data["status"] == "need_account_choice"
        assert data["expires_in"] == 600
        assert data["choice_url"].endswith(
            f"/wecom-login/choice?token={data['pending_token']}"
        )
        assert User.objects.filter(tenant_id=ww_app.tenant_id).count() == 0

        completed = pending_new_account(api_client, data["pending_token"])
        params = redirect_params(completed)
        assert params["persisted"] == ["true"]
        assert params["created_new_user"] == ["true"]
        assert params["must_change_password"] == ["false"]
        assert completed["user"]["tenant_id"] == ww_app.tenant_id
        assert completed["user"]["username"] == "zhangsan"

        access = decode_access_token(params["access_token"][0])
        refresh = decode_access_token(params["refresh_token"][0])
        assert access["user_id"] == completed["user"]["id"]
        assert access["app_id"] == ww_app.id
        assert access["app_key"] == ww_app.app_key
        assert access["tenant_id"] == ww_app.tenant_id
        assert access["provider"] == "wechat_work"
        assert access["login_mode"] == "self_hosted_qr"
        assert access["token_type"] == "access"
        assert access["jti"]
        assert refresh["token_type"] == "refresh"
        assert refresh["sid"] == access["sid"]

        user = User.objects.get(id=completed["user"]["id"])
        assert user.phone == "13800138000"
        assert user.user_type == "internal"
        assert user.check_password("NewPass1234")
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.user_id == user.id
        assert social.identity_type == "internal"
        state_record = WeChatWorkAuthState.objects.get(state=state)
        assert state_record.used_at is not None

        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.actor_id == user.id
        assert audit.detail["result"] == "success"
        assert audit.detail["reason"] == ""
        assert audit.detail["login_mode"] == "self_hosted_qr"
        assert audit.detail["app_key"] == ww_app.app_key
        assert audit.detail["app_id"] == ww_app.id

        app_token = create_access_token({
            "app_id": ww_app.id,
            "app_key": ww_app.app_key,
            "tenant_id": ww_app.tenant_id,
            "token_type": "app",
        })
        me = api_client.get(
            f"/api/v1/auth/me?access_token={app_token}",
            HTTP_AUTHORIZATION=f"Bearer {params['access_token'][0]}",
        )
        assert me.status_code == 200, me.content
        assert _json(me)["code"] == 0

    def test_missing_fields(self, api_client, ww_app):
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": "x",
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10601

    def test_empty_field_invalid(self, api_client, ww_app):
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "", "state": "x", "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_state_bound_to_app_key(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        other_app = Application.objects.create(
            tenant=Tenant.objects.create(name="其他企业", slug="other"),
            name="其他应用",
            app_key="otherkey001",
            app_secret="other_secret",
            callback_urls=[REDIRECT_URI],
            default_access_user_types=["internal", "external"],
            wechat_work_corpid="ww_other",
            wechat_work_agentid="2000003",
            wechat_work_secret="other_ww_secret",
        )
        resp = post_signed(api_client, other_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert "state" in _json(resp)["message"]

    def test_state_bound_to_redirect_uri(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        ww_app.callback_urls = [REDIRECT_URI, REDIRECT_URI_2]
        ww_app.save(update_fields=["callback_urls"])
        state = create_self_hosted_state(api_client, ww_app, REDIRECT_URI)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI_2,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_state_single_use(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        payload = {"code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI}
        first = post_signed(api_client, ww_app, EXCHANGE_PATH, payload)
        assert first.status_code == 200
        second = post_signed(api_client, ww_app, EXCHANGE_PATH, payload)
        assert second.status_code == 400
        assert _json(second)["code"] == -10602

    def test_state_expired(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        WeChatWorkAuthState.objects.filter(state=state).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_hosted_state_rejected_by_self_hosted(self, api_client, ww_app):
        hosted_state = wtu.issue_state(
            app_key=ww_app.app_key, redirect_uri=REDIRECT_URI,
            scope="snsapi_base", mode="qr",
        )
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": hosted_state.state,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_self_hosted_state_rejected_by_hosted_callback(self, api_client, ww_app):
        state = create_self_hosted_state(api_client, ww_app)
        resp = api_client.get(HOSTED_CALLBACK_PATH, {"state": state, "code": "CODE_1"})
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None

    def test_state_invalid_writes_failure_audit(self, api_client, ww_app):
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": "ww_state_not_exist",
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 400
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "state_invalid"
        assert audit.detail["app_key"] == ww_app.app_key

    def test_phone_match_existing_account_requires_choice_login(
        self, api_client, ww_app, tenant_default, monkeypatch
    ):
        patch_wechat(monkeypatch)
        existing = User.objects.create_user(
            tenant=tenant_default, username="existing_phone",
            password="test1234", phone="13800138000", user_type="internal",
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        body = _json(resp)
        assert body["code"] == 0
        # 未绑定时不自动按手机号匹配，需用户选择「我有账号」登录
        data = body["data"]
        assert data["status"] == "need_account_choice"
        completed = pending_login_existing(
            api_client, data["pending_token"], existing.username
        )
        params = redirect_params(completed)
        assert completed["user"]["id"] == existing.id
        assert params["persisted"] == ["true"]
        assert params["created_new_user"] == ["false"]
        assert params["mismatched_fields"] == [
            "username", "nickname", "avatar", "department", "email",
        ]
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.user_id == existing.id
        existing.refresh_from_db()
        assert existing.last_login_at is not None
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.actor_id == existing.id
        assert audit.detail["result"] == "success"

    def test_social_bound_login_returns_mismatched_fields(self, api_client, ww_app,
                                                         tenant_default, monkeypatch):
        patch_wechat(monkeypatch)
        user = User.objects.create_user(
            tenant=tenant_default, username="zhangsan",
            password="test1234", nickname="旧昵称", avatar="",
            department="", email=None, phone="13800138000",
            user_type="internal",
        )
        SocialAccount.objects.create(
            user=user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["persisted"] is True
        assert data["created_new_user"] is False
        assert data["mismatched_fields"] == [
            "nickname", "avatar", "department", "email",
        ]

    def test_social_bound_disabled_user_rejected(self, api_client, ww_app,
                                                 tenant_default, monkeypatch):
        patch_wechat(monkeypatch)
        user = User.objects.create_user(
            tenant=tenant_default, username="zhangsan",
            password="test1234", user_type="internal", status=0,
        )
        SocialAccount.objects.create(
            user=user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="internal",
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 403
        body = _json(resp)
        assert body["code"] == ErrorCode.USER_DISABLED
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "user_disabled"

    def test_pass_without_persist_returns_transient(self, api_client, pass_app,
                                                    monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, pass_app)
        resp = post_signed(api_client, pass_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["persisted"] is False
        assert data["created_new_user"] is False
        assert data["mismatched_fields"] == []
        assert data["user"] is None
        access = decode_access_token(data["access_token"])
        refresh = decode_access_token(data["refresh_token"])
        assert access["transient"] is True
        assert access["user_id"] is None
        assert access["login_mode"] == "self_hosted_qr"
        assert access["provider"] == "wechat_work"
        assert access["open_id"] == "zhangsan"
        assert 7000 <= refresh["exp"] - refresh["iat"] <= 7200
        assert not User.objects.filter(tenant_id=pass_app.tenant_id).exists()
        assert not SocialAccount.objects.filter(provider="wechat_work").exists()

    def test_external_contact_login(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "openid": "OPENID_X"},
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["status"] == "need_account_choice"
        completed = pending_new_account(api_client, data["pending_token"])
        params = redirect_params(completed)
        assert params["persisted"] == ["true"]
        assert params["created_new_user"] == ["true"]
        assert "mismatched_fields" not in params
        assert completed["user"]["user_type"] == "external"
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:OPENID_X"
        )
        assert social.identity_type == "external"
        assert social.user_id == completed["user"]["id"]

    def test_identity_missing_maps_to_api_error(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 0})
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 502
        assert _json(resp)["code"] == -10802
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["reason"] == "wechat_api_error"

    def test_auth_expired_maps_to_error(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 40029})
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10803
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["reason"] == "wechat_auth_expired"

    def test_access_token_retry_once(self, api_client, ww_app, monkeypatch):
        fake = patch_wechat(
            monkeypatch,
            userinfo=[
                {"errcode": 40001},
                {"errcode": 0, "userid": "zhangsan", "user_ticket": "TICKET"},
            ],
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        gettoken_calls = [c for c in fake.calls if c[1].endswith("/cgi-bin/gettoken")]
        assert len(gettoken_calls) == 2

    def test_api_error_maps_to_502(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 50001})
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 502
        assert _json(resp)["code"] == -10802

    def test_api_error_returns_wechat_errcode_detail(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 60020, "errmsg": "not allow to access from your ip"},
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 502
        body = _json(resp)
        assert body["code"] == -10802
        assert body["data"]["wechat_errcode"] == 60020
        assert body["data"]["wechat_errmsg"] == "not allow to access from your ip"

    def test_gettoken_error_returns_wechat_errcode_detail(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            token={"errcode": 40013, "errmsg": "invalid corpid"},
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 502
        body = _json(resp)
        assert body["code"] == -10802
        assert body["data"]["wechat_errcode"] == 40013
        assert body["data"]["wechat_errmsg"] == "invalid corpid"

    def test_identity_type_conflict(self, api_client, ww_app, tenant_default,
                                     monkeypatch):
        patch_wechat(monkeypatch)
        user = User.objects.create_user(
            tenant=tenant_default, username="bound_user",
            password="test1234", user_type="external",
        )
        SocialAccount.objects.create(
            user=user, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", identity_type="external",
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 409
        assert _json(resp)["code"] == -10804

    def test_secret_decryption_failure(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        Application.objects.filter(pk=ww_app.pk).update(
            wechat_work_secret="enc:v1:not-valid-ciphertext"
        )
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 500
        assert _json(resp)["code"] == -10901

    @override_settings(WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT=1)
    def test_rate_limit_exceeded(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        payload = {"code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI}
        first = post_signed(api_client, ww_app, EXCHANGE_PATH, payload)
        assert first.status_code == 200
        second = post_signed(api_client, ww_app, EXCHANGE_PATH, payload)
        assert second.status_code == 429
        assert _json(second)["code"] == -10401


# ==================== 自托管场景物料 ====================


class TestSelfHostedLoginSessionScenes:
    def test_qr_scene_returns_targeted_materials(self, api_client, ww_app):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "qr",
        })
        assert resp.status_code == 200
        data = body["data"]
        assert data["scene"] == "qr"
        assert data["appid"] == CORPID
        assert data["agentid"] == AGENTID
        assert data["redirect_uri"] == REDIRECT_URI
        assert data["expires_in"] == 600
        assert data["qr_login_url"].startswith("https://login.work.weixin.qq.com/")
        assert data["js_sdk_url"].startswith("https://wwcdn.weixin.qq.com/")
        assert "authorize_url" not in data
        assert "scope" not in data
        state_record = WeChatWorkAuthState.objects.get(state=data["state"])
        assert state_record.mode == "self_hosted_qr"
        assert state_record.scope == ""
        assert resp["Cache-Control"] == "no-store"

    def test_qr_scene_is_default_when_scene_omitted(self, api_client, ww_app):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = body["data"]
        assert data["scene"] == "qr"
        assert "qr_login_url" in data
        assert "authorize_url" not in data
        assert WeChatWorkAuthState.objects.get(state=data["state"]).mode == "self_hosted_qr"

    def test_oauth_scene_returns_targeted_materials(self, api_client, ww_app):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "oauth",
        })
        assert resp.status_code == 200
        data = body["data"]
        assert data["scene"] == "oauth"
        assert data["scope"] == "snsapi_base"
        assert data["appid"] == CORPID
        assert data["agentid"] == AGENTID
        assert data["redirect_uri"] == REDIRECT_URI
        assert data["expires_in"] == 600
        assert "qr_login_url" not in data
        assert "js_sdk_url" not in data
        parsed = urlparse(data["authorize_url"])
        assert parsed.netloc == "open.weixin.qq.com"
        assert parsed.path == "/connect/oauth2/authorize"
        assert parsed.fragment == "wechat_redirect"
        query = parse_qs(parsed.query)
        assert query["appid"] == [CORPID]
        assert query["agentid"] == [AGENTID]
        assert query["redirect_uri"] == [REDIRECT_URI]
        assert query["response_type"] == ["code"]
        assert query["scope"] == ["snsapi_base"]
        assert query["state"] == [data["state"]]
        state_record = WeChatWorkAuthState.objects.get(state=data["state"])
        assert state_record.mode == "self_hosted_oauth"
        assert state_record.scope == "snsapi_base"
        assert state_record.used_at is None
        assert resp["Cache-Control"] == "no-store"

    def test_oauth_scene_privateinfo_scope(self, api_client, ww_app):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "oauth",
            "scope": "snsapi_privateinfo",
        })
        assert resp.status_code == 200
        data = body["data"]
        assert data["scope"] == "snsapi_privateinfo"
        parsed = urlparse(data["authorize_url"])
        assert parse_qs(parsed.query)["scope"] == ["snsapi_privateinfo"]
        assert WeChatWorkAuthState.objects.get(state=data["state"]).scope == "snsapi_privateinfo"

    @pytest.mark.parametrize("scene", ["web", "QR", 123, ["qr"]])
    def test_invalid_scene_rejected(self, api_client, ww_app, scene):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": scene,
        })
        assert resp.status_code == 400
        assert body["code"] == -10602

    @pytest.mark.parametrize("scope", ["snsapi_userinfo", 123, ["snsapi_base"]])
    def test_invalid_scope_rejected(self, api_client, ww_app, scope):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "oauth",
            "scope": scope,
        })
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_oauth_scene_skips_js_sdk_material_and_config(self, api_client, ww_app):
        with override_settings(WECHAT_WORK_JS_SDK_URL="https://evil.example.com/wwLogin.js"):
            resp, body = create_scene_session(api_client, ww_app, {
                "redirect_uri": REDIRECT_URI,
                "scene": "oauth",
            })
            assert resp.status_code == 200, body
            assert "js_sdk_url" not in body["data"]
            qr_resp, qr_body = create_scene_session(api_client, ww_app, {
                "redirect_uri": REDIRECT_URI,
                "scene": "qr",
            })
        assert qr_resp.status_code == 500
        assert qr_body["code"] == -10901

    def test_oauth_scene_still_checks_config_whitelist_and_policy(self, api_client, ww_app):
        ww_app.wechat_work_agentid = ""
        ww_app.save(update_fields=["wechat_work_agentid"])
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "oauth",
        })
        assert resp.status_code == 400
        assert body["code"] == -10801

        ww_app.wechat_work_agentid = AGENTID
        ww_app.unpersisted_user_policy = "pass_without_persist"
        ww_app.default_access_user_types = ["internal"]
        ww_app.save()
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "oauth",
        })
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_legacy_qr_path_only_accepts_qr_scene(self, api_client, ww_app):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": REDIRECT_URI,
            "scene": "oauth",
        }, path=LOGIN_PATH)
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_oauth_scene_redirect_uri_not_in_whitelist(self, api_client, ww_app):
        resp, body = create_scene_session(api_client, ww_app, {
            "redirect_uri": "https://evil.example.com/callback",
            "scene": "oauth",
        })
        assert resp.status_code == 400
        assert body["code"] == -10602


# ==================== 自托管网页授权换取 Token ====================


class TestSelfHostedOAuthTokenExchanges:
    def test_oauth_exchange_success_with_privateinfo_scope(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch)
        state = create_oauth_state(api_client, ww_app, scope="snsapi_privateinfo")
        resp = post_signed(api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH, {
            "code": "CODE_OAUTH",
            "state": state,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        body = _json(resp)
        assert body["code"] == 0
        data = body["data"]
        assert resp["Cache-Control"] == "no-store"
        assert data["status"] == "need_account_choice"
        completed = pending_new_account(api_client, data["pending_token"])
        params = redirect_params(completed)
        assert params["persisted"] == ["true"]
        access = decode_access_token(params["access_token"][0])
        assert access["login_mode"] == "self_hosted_oauth"
        assert access["provider"] == "wechat_work"
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.extra_data["scope"] == "snsapi_privateinfo"
        state_record = WeChatWorkAuthState.objects.get(state=state)
        assert state_record.used_at is not None
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "success"
        assert audit.detail["login_mode"] == "self_hosted_oauth"

        fake = patch_wechat(monkeypatch)
        state2 = create_oauth_state(api_client, ww_app, scope="snsapi_privateinfo")
        resp2 = post_signed(api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH, {
            "code": "CODE_OAUTH_2",
            "state": state2,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp2.status_code == 200
        data2 = _json(resp2)["data"]
        assert data2["persisted"] is True
        assert any(
            call[0] == "POST" and call[1].endswith("/cgi-bin/auth/getuserdetail")
            for call in fake.calls
        )

    def test_oauth_state_single_use(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_oauth_state(api_client, ww_app)
        payload = {"code": "CODE_OAUTH", "state": state, "redirect_uri": REDIRECT_URI}
        first = post_signed(api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH, payload)
        assert first.status_code == 200
        second = post_signed(api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH, payload)
        assert second.status_code == 400
        assert _json(second)["code"] == -10602
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["reason"] == "state_invalid"
        assert audit.detail["login_mode"] == "self_hosted"

    def test_oauth_state_rejected_by_hosted_callback(self, api_client, ww_app):
        state = create_oauth_state(api_client, ww_app)
        resp = api_client.get(HOSTED_CALLBACK_PATH, {"state": state, "code": "CODE_1"})
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert WeChatWorkAuthState.objects.get(state=state).used_at is None

    def test_qr_state_exchanged_via_unified_endpoint(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH, {
            "code": "CODE_QR",
            "state": state,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = _json(resp)["data"]
        completed = pending_new_account(api_client, data["pending_token"])
        params = redirect_params(completed)
        assert decode_access_token(params["access_token"][0])["login_mode"] == "self_hosted_qr"

    def test_oauth_state_exchanged_via_legacy_endpoint(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch)
        state = create_oauth_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_OAUTH",
            "state": state,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = _json(resp)["data"]
        completed = pending_new_account(api_client, data["pending_token"])
        params = redirect_params(completed)
        assert decode_access_token(params["access_token"][0])["login_mode"] == "self_hosted_oauth"


# ==================== 状态清理命令 ====================


class TestPurgeStatesCommand:
    def test_purge_expired_and_used_states(self, ww_app):
        now = timezone.now()
        expired = WeChatWorkAuthState.objects.create(
            state="ww_state_expired", app_key=ww_app.app_key,
            redirect_uri=REDIRECT_URI, scope="", mode="qr",
            expires_at=now - timedelta(seconds=10),
        )
        used = WeChatWorkAuthState.objects.create(
            state="ww_state_used", app_key=ww_app.app_key,
            redirect_uri=REDIRECT_URI, scope="", mode="qr",
            expires_at=now + timedelta(seconds=600), used_at=now,
        )
        active = WeChatWorkAuthState.objects.create(
            state="ww_state_active", app_key=ww_app.app_key,
            redirect_uri=REDIRECT_URI, scope="", mode="qr",
            expires_at=now + timedelta(seconds=600),
        )
        call_command("purge_expired_wechat_work_states", "--dry-run")
        assert WeChatWorkAuthState.objects.filter(pk__in=[expired.pk, used.pk, active.pk]).count() == 3

        call_command("purge_expired_wechat_work_states", "--batch-size", "1")
        assert not WeChatWorkAuthState.objects.filter(pk__in=[expired.pk, used.pk]).exists()
        assert WeChatWorkAuthState.objects.filter(pk=active.pk).exists()


# ==================== 迁移回填 ====================


class TestIdentityTypeMigrationBackfill:
    def test_backfill_from_extra_data(self, ww_app, tenant_default):
        migration = importlib.import_module(
            "apps.accounts.migrations.0019_socialaccount_identity_type"
        )
        user = User.objects.create_user(
            tenant=tenant_default, username="legacy_user", password="test1234"
        )
        social = SocialAccount.objects.create(
            user=user, provider="wechat_work", open_id="ww_legacy:zhangsan",
            extra_data={"identity_type": "external"},
        )
        assert social.identity_type is None
        migration.backfill_identity_type(django_apps, None)
        social.refresh_from_db()
        assert social.identity_type == "external"


# ==================== 管理端 CorpID 唯一约束 ====================


class TestAdminCorpIdUnique:
    def test_duplicate_corpid_and_agentid_rejected(
        self, api_client, staff_auth_headers, ww_app
    ):
        other = Application.objects.create(
            tenant=ww_app.tenant, name="另一个应用",
            app_key="anotherkey001", app_secret="another_secret",
        )
        resp = api_client.put(
            f"/api/v1/admin/applications/{other.id}",
            json.dumps({
                "name": other.name,
                "wechat_work_corpid": CORPID,
                "wechat_work_agentid": AGENTID,
            }),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        body = _json(resp)
        assert body["code"] == -10602
        assert "CorpID" in body["message"]
        assert "AgentId" in body["message"]
        other.refresh_from_db()
        assert other.wechat_work_corpid is None
        assert other.wechat_work_agentid is None

    def test_same_corpid_different_agentid_allowed(
        self, api_client, staff_auth_headers, ww_app
    ):
        other = Application.objects.create(
            tenant=ww_app.tenant, name="另一个应用",
            app_key="anotherkey001", app_secret="another_secret",
        )
        resp = api_client.put(
            f"/api/v1/admin/applications/{other.id}",
            json.dumps({
                "name": other.name,
                "wechat_work_corpid": CORPID,
                "wechat_work_agentid": "2000003",
            }),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        other.refresh_from_db()
        assert other.wechat_work_corpid == CORPID
        assert other.wechat_work_agentid == "2000003"

    def test_partial_update_keeps_merged_agentid_unique(
        self, api_client, staff_auth_headers, ww_app
    ):
        other = Application.objects.create(
            tenant=ww_app.tenant, name="另一个应用",
            app_key="anotherkey001", app_secret="another_secret",
            wechat_work_corpid=CORPID, wechat_work_agentid="2000003",
        )
        # 仅修改名称：合并后 (CORPID, 2000003) 仍不与 ww_app 冲突
        resp = api_client.put(
            f"/api/v1/admin/applications/{other.id}",
            json.dumps({"name": "改名应用"}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200

    def test_same_corpid_agentid_in_other_tenant_allowed(
        self, api_client, staff_auth_headers, ww_app
    ):
        other_tenant = Tenant.objects.create(name="其他企业", slug="corpid_other")
        Application.objects.create(
            tenant=other_tenant, name="跨租户应用",
            app_key="otherkey002", app_secret="other_secret",
            wechat_work_corpid=CORPID, wechat_work_agentid="2000009",
        )
        other = Application.objects.create(
            tenant=ww_app.tenant, name="另一个应用",
            app_key="anotherkey001", app_secret="another_secret",
        )
        # 不同租户可复用同一 (CorpID, AgentId)，约束按租户隔离
        resp = api_client.put(
            f"/api/v1/admin/applications/{other.id}",
            json.dumps({
                "name": other.name,
                "wechat_work_corpid": CORPID,
                "wechat_work_agentid": "2000009",
            }),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        other.refresh_from_db()
        assert other.wechat_work_agentid == "2000009"

    def test_clear_corpid_normalized_to_null(self, api_client, staff_auth_headers,
                                              ww_app):
        resp = api_client.put(
            f"/api/v1/admin/applications/{ww_app.id}",
            json.dumps({"name": ww_app.name, "wechat_work_corpid": ""}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_corpid is None


# ======================== 多应用 / 多企微号绑定相关测试 ========================

BIND_SESSIONS_PATH = "/api/v1/wework/self_hosted/bind_sessions"
SELF_HOSTED_BINDINGS_PATH = "/api/v1/wework/self_hosted/bindings"


def _post_signed_auth(client, app, path, payload, token):
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = make_headers(app, path, raw_body)
    content_type = headers.pop("content_type")
    if token is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return client.post(path, data=raw_body, content_type=content_type, **headers)


def _user_access_token(user, app=None, **extra):
    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }
    if app is not None:
        claims.update({"app_id": app.id, "app_key": app.app_key})
    claims.update(extra)
    return create_access_token(claims)


def _create_bind_state(client, app, token, scene="qr",
                       redirect_uri=REDIRECT_URI, scope=None):
    payload = {"redirect_uri": redirect_uri, "scene": scene}
    if scope is not None:
        payload["scope"] = scope
    resp = _post_signed_auth(client, app, BIND_SESSIONS_PATH, payload, token)
    body = _json(resp)
    assert resp.status_code == 200, body
    return body["data"]["state"], body["data"]


def _create_extra_app(tenant, app_key, corpid, agentid, secret, name="扩展应用"):
    return Application.objects.create(
        tenant=tenant,
        name=name,
        app_key=app_key,
        app_secret=f"{app_key}_secret",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        unpersisted_user_policy="auto_create",
        wechat_work_corpid=corpid,
        wechat_work_agentid=agentid,
        wechat_work_secret=secret,
    )


class TestSocialAccountTenantIsolation:
    def test_save_fills_tenant_from_user(self, normal_user, tenant_b):
        social = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:fill", identity_type="internal",
        )
        assert social.tenant_id == normal_user.tenant_id

    def test_same_open_id_allowed_across_tenants(self, normal_user, user_b):
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:same", identity_type="internal",
        )
        social_b = SocialAccount.objects.create(
            user=user_b, provider="wechat_work",
            open_id=f"{CORPID}:same", identity_type="internal",
        )
        assert social_b.tenant_id == user_b.tenant_id

    def test_same_open_id_rejected_in_same_tenant(self, normal_user):
        from django.db import IntegrityError as DjangoIntegrityError

        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:dup", identity_type="internal",
        )
        other = User.objects.create_user(
            tenant=normal_user.tenant, username="dupuse", password="test1234"
        )
        with pytest.raises(DjangoIntegrityError):
            SocialAccount.objects.create(
                user=other, provider="wechat_work",
                open_id=f"{CORPID}:dup", identity_type="internal",
            )

    def test_same_user_can_hold_multiple_open_ids(self, normal_user):
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:multi1", identity_type="internal",
        )
        SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id="ww_other_corp:multi2", identity_type="internal",
        )
        assert SocialAccount.objects.filter(user=normal_user).count() == 2


class TestSelfHostedBind:
    def test_bind_sessions_requires_bearer(
        self, api_client, ww_app
    ):
        resp = _post_signed_auth(
            api_client, ww_app, BIND_SESSIONS_PATH,
            {"redirect_uri": REDIRECT_URI, "scene": "qr"}, None,
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] != 0

    def test_bind_sessions_rejects_invalid_token(
        self, api_client, ww_app
    ):
        resp = _post_signed_auth(
            api_client, ww_app, BIND_SESSIONS_PATH,
            {"redirect_uri": REDIRECT_URI, "scene": "qr"}, "invalid-token",
        )
        assert resp.status_code == 401

    def test_bind_sessions_rejects_cross_tenant_token(
        self, api_client, ww_app, user_b
    ):
        token = _user_access_token(user_b, ww_app)
        resp = _post_signed_auth(
            api_client, ww_app, BIND_SESSIONS_PATH,
            {"redirect_uri": REDIRECT_URI, "scene": "qr"}, token,
        )
        assert resp.status_code == 403

    def test_bind_sessions_rejects_transient_token(
        self, api_client, ww_app, normal_user
    ):
        token = _user_access_token(normal_user, ww_app, transient=True)
        resp = _post_signed_auth(
            api_client, ww_app, BIND_SESSIONS_PATH,
            {"redirect_uri": REDIRECT_URI, "scene": "qr"}, token,
        )
        assert resp.status_code == 401

    def test_bind_session_qr_creates_bind_state(
        self, api_client, ww_app, normal_user
    ):
        token = _user_access_token(normal_user, ww_app)
        state, data = _create_bind_state(api_client, ww_app, token)
        assert data["purpose"] == "bind"
        assert data["user_id"] == normal_user.id
        assert state in data["qr_login_url"]
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.mode == "self_hosted_bind_qr"
        assert record.bind_user_id == normal_user.id
        assert record.app_key == ww_app.app_key

    def test_bind_session_oauth_returns_authorize_url(
        self, api_client, ww_app, normal_user
    ):
        token = _user_access_token(normal_user, ww_app)
        state, data = _create_bind_state(api_client, ww_app, token, scene="oauth")
        assert data["purpose"] == "bind"
        assert "open.weixin.qq.com" in data["authorize_url"]
        assert state in data["authorize_url"]
        record = WeChatWorkAuthState.objects.get(state=state)
        assert record.mode == "self_hosted_bind_oauth"
        assert record.scope == "snsapi_base"
        assert record.bind_user_id == normal_user.id

    def test_bind_session_skips_login_policy(
        self, api_client, ww_app, normal_user
    ):
        ww_app.unpersisted_user_policy = "pass_without_persist"
        ww_app.default_access_user_types = ["internal"]
        ww_app.save(update_fields=[
            "unpersisted_user_policy", "default_access_user_types",
        ])
        token = _user_access_token(normal_user, ww_app)
        state, data = _create_bind_state(api_client, ww_app, token)
        assert data["purpose"] == "bind"

    def test_bind_session_rejects_unconfigured_app(
        self, api_client, ww_app, normal_user
    ):
        ww_app.wechat_work_agentid = None
        ww_app.save(update_fields=["wechat_work_agentid"])
        token = _user_access_token(normal_user, ww_app)
        resp = _post_signed_auth(
            api_client, ww_app, BIND_SESSIONS_PATH,
            {"redirect_uri": REDIRECT_URI, "scene": "qr"}, token,
        )
        assert resp.status_code == 400

    def test_bind_success_attaches_identity_without_new_user_or_token(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        token = _user_access_token(normal_user, ww_app)
        state, _ = _create_bind_state(api_client, ww_app, token)
        user_count = User.objects.count()
        resp = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": state, "redirect_uri": REDIRECT_URI},
            token,
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert resp["Cache-Control"] == "no-store"
        data = body["data"]
        assert data["bound"] is True
        assert data["already_bound"] is False
        assert "access_token" not in data and "refresh_token" not in data
        social = data["social_account"]
        assert social["open_id"] == f"{CORPID}:lisi"
        assert social["identity_type"] == "internal"
        assert social["userid"] == "lisi"
        assert social["corpid"] == CORPID
        assert data["user"]["id"] == normal_user.id
        assert User.objects.count() == user_count
        assert data["phone_imported"] is True
        normal_user.refresh_from_db()
        assert normal_user.phone == "13800138000"
        record = SocialAccount.objects.get(id=social["id"])
        assert record.user_id == normal_user.id
        assert record.tenant_id == normal_user.tenant_id
        audit = AuditLog.objects.filter(
            tenant_id=normal_user.tenant_id, action="wechat_work.bind"
        ).latest("id")
        assert audit.actor_id == normal_user.id
        assert audit.detail["already_bound"] is False
        assert audit.detail["login_mode"] == "self_hosted_bind_qr"
        assert audit.detail["app_id"] == ww_app.id
        assert audit.detail["phone_imported"] is True
        state_record = WeChatWorkAuthState.objects.get(state=state)
        assert state_record.used_at is not None

    def test_bind_can_skip_importing_wecom_phone(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        token = _user_access_token(normal_user, ww_app)
        state, _ = _create_bind_state(api_client, ww_app, token)
        resp = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": state, "redirect_uri": REDIRECT_URI,
             "import_phone": False},
            token,
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert body["data"]["bound"] is True
        assert body["data"]["phone_imported"] is False
        normal_user.refresh_from_db()
        assert not (normal_user.phone or "").strip()

    def test_bind_same_identity_again_returns_already_bound(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        token = _user_access_token(normal_user, ww_app)
        state1, _ = _create_bind_state(api_client, ww_app, token)
        resp1 = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": state1, "redirect_uri": REDIRECT_URI},
            token,
        )
        assert resp1.status_code == 200
        social_id = _json(resp1)["data"]["social_account"]["id"]
        state2, _ = _create_bind_state(api_client, ww_app, token)
        resp2 = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": state2, "redirect_uri": REDIRECT_URI},
            token,
        )
        body = _json(resp2)
        assert resp2.status_code == 200
        assert body["data"]["already_bound"] is True
        assert body["data"]["social_account"]["id"] == social_id
        assert SocialAccount.objects.filter(user=normal_user).count() == 1

    def test_bind_identity_owned_by_other_user_conflict(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        other = User.objects.create_user(
            tenant=normal_user.tenant, username="owner", password="test1234"
        )
        existing = SocialAccount.objects.create(
            user=other, provider="wechat_work",
            open_id=f"{CORPID}:lisi", identity_type="internal",
        )
        token = _user_access_token(normal_user, ww_app)
        state, _ = _create_bind_state(api_client, ww_app, token)
        resp = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": state, "redirect_uri": REDIRECT_URI},
            token,
        )
        body = _json(resp)
        assert resp.status_code == 409
        assert body["code"] == -10804
        assert "其他账号" in body["message"]
        existing.refresh_from_db()
        assert existing.user_id == other.id
        assert SocialAccount.objects.filter(user=normal_user).count() == 0

    def test_bindings_rejects_login_state_and_login_still_usable(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        login_state = create_self_hosted_state(api_client, ww_app)
        token = _user_access_token(normal_user, ww_app)
        resp = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": login_state,
             "redirect_uri": REDIRECT_URI},
            token,
        )
        body = _json(resp)
        assert resp.status_code == 400
        assert body["code"] != 0
        assert WeChatWorkAuthState.objects.get(state=login_state).used_at is None
        # 登录 state 未被绑定接口消费，仍可用于登录
        exchange = post_signed(
            api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": login_state, "redirect_uri": REDIRECT_URI},
        )
        assert exchange.status_code == 200
        assert _json(exchange)["data"]["status"] == "need_account_choice"

    def test_token_exchange_rejects_bind_state_and_bind_keeps_working(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        token = _user_access_token(normal_user, ww_app)
        bind_state, _ = _create_bind_state(api_client, ww_app, token)
        exchange = post_signed(
            api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": bind_state, "redirect_uri": REDIRECT_URI},
        )
        assert exchange.status_code == 400
        assert WeChatWorkAuthState.objects.get(state=bind_state).used_at is None
        bind = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": bind_state, "redirect_uri": REDIRECT_URI},
            token,
        )
        assert bind.status_code == 200
        assert _json(bind)["data"]["bound"] is True

    def test_bind_state_cannot_be_consumed_by_other_user(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        token = _user_access_token(normal_user, ww_app)
        bind_state, _ = _create_bind_state(api_client, ww_app, token)
        other = User.objects.create_user(
            tenant=normal_user.tenant, username="sibling", password="test1234"
        )
        other_token = _user_access_token(other, ww_app)
        resp = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": bind_state,
             "redirect_uri": REDIRECT_URI},
            other_token,
        )
        assert resp.status_code == 400
        assert WeChatWorkAuthState.objects.get(state=bind_state).used_at is None
        ok = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE", "state": bind_state,
             "redirect_uri": REDIRECT_URI},
            token,
        )
        assert ok.status_code == 200
        assert SocialAccount.objects.filter(user=normal_user).count() == 1

    def test_bind_missing_params_rejected(
        self, api_client, ww_app, normal_user
    ):
        token = _user_access_token(normal_user, ww_app)
        resp = _post_signed_auth(
            api_client, ww_app, SELF_HOSTED_BINDINGS_PATH,
            {"code": "CODE"}, token,
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10601

    def test_multi_wework_app_binding_flow(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        normal_user.phone = "13800138000"
        normal_user.save(update_fields=["phone"])
        same_corp_app = _create_extra_app(
            ww_app.tenant, "wwkeysamecorp", CORPID, "1000003", WB_SECRET,
            name="同企业另一应用",
        )
        other_corp_app = _create_extra_app(
            ww_app.tenant, "wwkeyothercorp", "ww_other_corp", "2000001",
            "other_corp_secret", name="另一企业应用",
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})

        # 1) 未绑定时进入账号选择，选择已有账号登录后建立社交绑定
        state1 = create_self_hosted_state(api_client, ww_app)
        login1 = post_signed(
            api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": state1, "redirect_uri": REDIRECT_URI},
        )
        body1 = _json(login1)
        assert login1.status_code == 200, body1
        assert body1["data"]["status"] == "need_account_choice"
        completed1 = pending_login_existing(
            api_client, body1["data"]["pending_token"], normal_user.username
        )
        params1 = redirect_params(completed1)
        assert completed1["user"]["id"] == normal_user.id
        assert params1["persisted"] == ["true"]
        first_social = SocialAccount.objects.get(user=normal_user)
        assert first_social.open_id == f"{CORPID}:zhangsan"

        # 2) 同租户同 CorpID 另一 AgentId 应用直接登录到已绑定用户
        state2 = create_self_hosted_state(api_client, same_corp_app)
        login_same_corp = post_signed(
            api_client, same_corp_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": state2, "redirect_uri": REDIRECT_URI},
        )
        body2 = _json(login_same_corp)
        assert login_same_corp.status_code == 200, body2
        assert body2["data"]["user"]["id"] == normal_user.id
        assert body2["data"]["persisted"] is True
        assert decode_access_token(
            body2["data"]["access_token"]
        )["user_id"] == normal_user.id

        # 3) 不同 CorpID 应用登录，选择已有账号可新增绑定（按 CorpID 区分多企业绑定）
        state3 = create_self_hosted_state(api_client, other_corp_app)
        login2 = post_signed(
            api_client, other_corp_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": state3, "redirect_uri": REDIRECT_URI},
        )
        body3 = _json(login2)
        assert login2.status_code == 200, body3
        pending_token3 = body3["data"]["pending_token"]
        bound_other = api_client.post(
            f"/api/v1/public/wecom-login/{pending_token3}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert bound_other.status_code == 200, _json(bound_other)
        assert _json(bound_other)["data"]["user"]["id"] == normal_user.id
        assert set(SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).values_list("open_id", flat=True)) == {
            f"{CORPID}:zhangsan", "ww_other_corp:zhangsan",
        }

        state_other = create_self_hosted_state(api_client, other_corp_app)
        login_other = post_signed(
            api_client, other_corp_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": state_other, "redirect_uri": REDIRECT_URI},
        )
        body_other = _json(login_other)
        assert login_other.status_code == 200, body_other
        assert body_other["data"]["user"]["id"] == normal_user.id
        assert body_other["data"]["persisted"] is True

        # 4) 同一 CorpID 下不同企微身份仍视为冲突，需先解绑当前企业绑定再换绑
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "lisi"})
        state4 = create_self_hosted_state(api_client, ww_app)
        login_lisi = post_signed(
            api_client, ww_app, SELF_HOSTED_EXCHANGE_PATH,
            {"code": "CODE", "state": state4, "redirect_uri": REDIRECT_URI},
        )
        body_lisi = _json(login_lisi)
        assert login_lisi.status_code == 200, body_lisi
        pending_token4 = body_lisi["data"]["pending_token"]
        conflict = api_client.post(
            f"/api/v1/public/wecom-login/{pending_token4}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert conflict.status_code == 409
        conflict_body = _json(conflict)
        assert conflict_body["code"] == -10804
        assert "该账号在当前企业已绑定其他企业微信身份" in conflict_body["message"]
        assert "请联系管理员解绑" in conflict_body["message"]
        assert "CorpID" not in conflict_body["message"]
        assert SocialAccount.objects.filter(user=normal_user).count() == 2

        # 5) 解绑当前企业原身份后重试，可换绑为同一企业新身份，其他企业绑定不受影响
        first_social.delete()
        retry = api_client.post(
            f"/api/v1/public/wecom-login/{pending_token4}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert retry.status_code == 200, _json(retry)
        assert _json(retry)["data"]["user"]["id"] == normal_user.id
        assert set(SocialAccount.objects.filter(
            user=normal_user, provider="wechat_work"
        ).values_list("open_id", flat=True)) == {
            "ww_other_corp:zhangsan", f"{CORPID}:lisi",
        }
        assert User.objects.filter(
            tenant=ww_app.tenant, phone="13800138000"
        ).count() == 1


class TestSelfServiceSocialAccounts:
    def _url(self, app_token, path="/api/v1/auth/me/social-accounts"):
        return f"{path}?access_token={app_token}"

    def test_list_only_own_accounts(
        self, api_client, app, app_access_token, normal_user, user_b
    ):
        mine = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:mine", identity_type="internal",
        )
        other = User.objects.create_user(
            tenant=normal_user.tenant, username="peer", password="test1234"
        )
        SocialAccount.objects.create(
            user=other, provider="wechat_work",
            open_id=f"{CORPID}:peer", identity_type="internal",
        )
        SocialAccount.objects.create(
            user=user_b, provider="wechat_work",
            open_id=f"{CORPID}:tenantb", identity_type="internal",
        )
        resp = api_client.get(
            self._url(app_access_token),
            HTTP_AUTHORIZATION=f"Bearer {_user_access_token(normal_user, app)}",
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert resp["Cache-Control"] == "no-store"
        assert body["data"]["count"] == 1
        items = body["data"]["social_accounts"]
        assert [item["id"] for item in items] == [mine.id]
        assert items[0]["open_id"] == f"{CORPID}:mine"
        assert items[0]["provider"] == "wechat_work"
        assert items[0]["corpid"] == CORPID

    def test_list_distinguishes_multiple_wecom_bindings_by_corpid(
        self, api_client, app, app_access_token, normal_user
    ):
        first = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:multi", identity_type="internal",
        )
        second = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id="ww_other_corp:multi", identity_type="internal",
        )
        resp = api_client.get(
            self._url(app_access_token),
            HTTP_AUTHORIZATION=f"Bearer {_user_access_token(normal_user, app)}",
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert body["data"]["count"] == 2
        by_id = {item["id"]: item for item in body["data"]["social_accounts"]}
        assert by_id[first.id]["corpid"] == CORPID
        assert by_id[second.id]["corpid"] == "ww_other_corp"

    def test_unbind_own_binding_writes_audit(
        self, api_client, app, app_access_token, normal_user
    ):
        social = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:unbind", identity_type="internal",
        )
        resp = api_client.delete(
            self._url(
                app_access_token,
                f"/api/v1/auth/me/social-accounts/{social.id}",
            ),
            HTTP_AUTHORIZATION=f"Bearer {_user_access_token(normal_user, app)}",
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert body["data"]["unbound"] is True
        assert body["data"]["social_account_id"] == social.id
        assert not SocialAccount.objects.filter(id=social.id).exists()
        audit = AuditLog.objects.filter(
            tenant_id=normal_user.tenant_id, action="wechat_work.unbind"
        ).latest("id")
        assert audit.actor_id == normal_user.id
        assert audit.detail["social_account_id"] == social.id
        assert audit.detail["open_id"] == f"{CORPID}:unbind"
        assert audit.detail["corpid"] == CORPID

    def test_unbind_missing_or_foreign_binding_returns_404(
        self, api_client, app, app_access_token, normal_user, user_b
    ):
        peer = User.objects.create_user(
            tenant=normal_user.tenant, username="peer2", password="test1234"
        )
        peer_social = SocialAccount.objects.create(
            user=peer, provider="wechat_work",
            open_id=f"{CORPID}:peer2", identity_type="internal",
        )
        tenant_b_social = SocialAccount.objects.create(
            user=user_b, provider="wechat_work",
            open_id=f"{CORPID}:tenantb2", identity_type="internal",
        )
        headers = {
            "HTTP_AUTHORIZATION": f"Bearer {_user_access_token(normal_user, app)}"
        }
        for sid in (peer_social.id, tenant_b_social.id, 999999):
            resp = api_client.delete(
                self._url(
                    app_access_token, f"/api/v1/auth/me/social-accounts/{sid}"
                ),
                **headers,
            )
            assert resp.status_code == 404
            assert "绑定关系不存在" in _json(resp)["message"]
        assert SocialAccount.objects.filter(id=peer_social.id).exists()
        assert SocialAccount.objects.filter(id=tenant_b_social.id).exists()

    def test_unbind_last_login_method_rejected(
        self, api_client, app, app_access_token, tenant_default
    ):
        locked = User.objects.create_user(
            tenant=tenant_default, username="lockeduser", password=None
        )
        locked.set_unusable_password()
        locked.save(update_fields=["password"])
        first = SocialAccount.objects.create(
            user=locked, provider="wechat_work",
            open_id=f"{CORPID}:locked1", identity_type="internal",
        )
        second = SocialAccount.objects.create(
            user=locked, provider="wechat_work",
            open_id="ww_other_corp:locked2", identity_type="internal",
        )
        headers = {
            "HTTP_AUTHORIZATION": f"Bearer {_user_access_token(locked, app)}"
        }
        resp = api_client.delete(
            self._url(
                app_access_token,
                f"/api/v1/auth/me/social-accounts/{first.id}",
            ),
            **headers,
        )
        assert resp.status_code == 200
        resp2 = api_client.delete(
            self._url(
                app_access_token,
                f"/api/v1/auth/me/social-accounts/{second.id}",
            ),
            **headers,
        )
        body2 = _json(resp2)
        assert resp2.status_code == 400
        assert "至少保留一种登录方式" in body2["message"]
        assert SocialAccount.objects.filter(id=second.id).exists()

    def test_list_requires_user_token(
        self, api_client, app_access_token
    ):
        resp = api_client.get(self._url(app_access_token))
        assert resp.status_code == 401


class TestAdminSocialAccountManagement:
    def test_admin_list_user_social_accounts(
        self, api_client, staff_auth_headers, tenant_default, normal_user,
        user_b, tenant_b,
    ):
        mine = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:admin1", identity_type="internal",
        )
        SocialAccount.objects.create(
            user=user_b, provider="wechat_work",
            open_id=f"{CORPID}:admin2", identity_type="internal",
        )
        resp = api_client.get(
            f"/api/v1/admin/users/{normal_user.id}/social-accounts",
            **staff_auth_headers,
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert resp["Cache-Control"] == "no-store"
        assert body["data"]["user_id"] == normal_user.id
        assert body["data"]["count"] == 1
        assert body["data"]["social_accounts"][0]["id"] == mine.id
        # 跨租户用户不可见
        resp2 = api_client.get(
            f"/api/v1/admin/users/{user_b.id}/social-accounts",
            **staff_auth_headers,
        )
        assert resp2.status_code == 404
        resp3 = api_client.get(
            "/api/v1/admin/users/999999/social-accounts",
            **staff_auth_headers,
        )
        assert resp3.status_code == 404

    def test_admin_unbind_writes_audit_and_blocks_cross_tenant(
        self, api_client, staff_auth_headers, normal_user, user_b, staff_user
    ):
        social = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:admin_unbind", identity_type="internal",
        )
        social_b = SocialAccount.objects.create(
            user=user_b, provider="wechat_work",
            open_id=f"{CORPID}:admin_unbind_b", identity_type="internal",
        )
        blocked = api_client.delete(
            f"/api/v1/admin/users/{user_b.id}/social-accounts/{social_b.id}",
            **staff_auth_headers,
        )
        assert blocked.status_code == 404
        assert SocialAccount.objects.filter(id=social_b.id).exists()
        resp = api_client.delete(
            f"/api/v1/admin/users/{normal_user.id}/social-accounts/{social.id}",
            **staff_auth_headers,
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        assert body["data"]["unbound"] is True
        assert not SocialAccount.objects.filter(id=social.id).exists()
        audit = AuditLog.objects.filter(
            tenant_id=normal_user.tenant_id,
            action="admin.wechat_work.unbind",
        ).latest("id")
        assert audit.actor_id == staff_user.id
        assert audit.resource_id == social.id
        assert audit.detail["target_user_id"] == normal_user.id
        assert audit.detail["social_account_id"] == social.id
        assert audit.detail["corpid"] == CORPID

    def test_admin_merge_moves_social_accounts_and_disables_source(
        self, api_client, staff_auth_headers, normal_user, staff_user
    ):
        source = User.objects.create_user(
            tenant=normal_user.tenant, username="merge_source",
            password="test1234",
        )
        source_socials = [
            SocialAccount.objects.create(
                user=source, provider="wechat_work",
                open_id=f"{CORPID}:src1", identity_type="internal",
            ),
            SocialAccount.objects.create(
                user=source, provider="wechat_work",
                open_id="ww_other_corp:src2", identity_type="internal",
            ),
        ]
        moved_ids = [s.id for s in source_socials]
        resp = api_client.post(
            f"/api/v1/admin/users/{normal_user.id}/merge",
            json.dumps({"source_user_id": source.id}),
            content_type="application/json",
            **staff_auth_headers,
        )
        body = _json(resp)
        assert resp.status_code == 200, body
        data = body["data"]
        assert data["merged"] is True
        assert data["target_user_id"] == normal_user.id
        assert data["source_user_id"] == source.id
        assert data["moved_count"] == 2
        assert data["moved_social_account_ids"] == moved_ids
        assert data["source_disabled"] is True
        result_ids = {item["id"] for item in data["social_accounts"]}
        assert result_ids == set(moved_ids)
        assert {item["corpid"] for item in data["social_accounts"]} == {
            CORPID, "ww_other_corp",
        }
        source.refresh_from_db()
        assert source.status == 0
        for sid in moved_ids:
            row = SocialAccount.objects.get(id=sid)
            assert row.user_id == normal_user.id
            assert row.tenant_id == normal_user.tenant_id
        audit = AuditLog.objects.filter(
            tenant_id=normal_user.tenant_id, action="admin.user.merge"
        ).latest("id")
        assert audit.actor_id == staff_user.id
        assert audit.resource_type == "user"
        assert audit.resource_id == normal_user.id
        assert audit.detail["target_user_id"] == normal_user.id
        assert audit.detail["source_user_id"] == source.id

    def test_admin_merge_rejects_same_corpid_binding_conflict(
        self, api_client, staff_auth_headers, normal_user
    ):
        target_social = SocialAccount.objects.create(
            user=normal_user, provider="wechat_work",
            open_id=f"{CORPID}:target", identity_type="internal",
        )
        source = User.objects.create_user(
            tenant=normal_user.tenant, username="merge_conflict_source",
            password="test1234",
        )
        source_social = SocialAccount.objects.create(
            user=source, provider="wechat_work",
            open_id=f"{CORPID}:src_conflict", identity_type="internal",
        )
        resp = api_client.post(
            f"/api/v1/admin/users/{normal_user.id}/merge",
            json.dumps({"source_user_id": source.id}),
            content_type="application/json",
            **staff_auth_headers,
        )
        body = _json(resp)
        assert resp.status_code == 409, body
        assert body["code"] == -10804
        assert "同一个企业下将存在多个企业微信绑定" in body["message"]
        assert "请先解绑后再合并" in body["message"]
        assert "CorpID" not in body["message"]
        source.refresh_from_db()
        assert source.status == 1
        target_social.refresh_from_db()
        assert target_social.user_id == normal_user.id
        source_social.refresh_from_db()
        assert source_social.user_id == source.id

    def test_admin_merge_validation(
        self, api_client, staff_auth_headers, normal_user, user_b
    ):
        self_resp = api_client.post(
            f"/api/v1/admin/users/{normal_user.id}/merge",
            json.dumps({"source_user_id": normal_user.id}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert self_resp.status_code == 400
        assert "自身" in _json(self_resp)["message"]
        missing = api_client.post(
            f"/api/v1/admin/users/{normal_user.id}/merge",
            json.dumps({"source_user_id": 999999}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert missing.status_code == 404
        cross = api_client.post(
            f"/api/v1/admin/users/{normal_user.id}/merge",
            json.dumps({"source_user_id": user_b.id}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert cross.status_code == 404
        invalid = api_client.post(
            f"/api/v1/admin/users/{normal_user.id}/merge",
            json.dumps({}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert invalid.status_code == 400
        assert _json(invalid)["code"] == -10602


# ==================== must_change_password ====================


class TestSelfHostedMustChangePassword:
    def test_token_exchanges_returns_flag(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch)
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1",
            "state": state,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["status"] == "need_account_choice"
        completed = pending_new_account(api_client, data["pending_token"])
        params = redirect_params(completed)
        # 用户自设密码新建账号，不再标记必须改密
        assert params["must_change_password"] == ["false"]

        user = User.objects.get(id=completed["user"]["id"])
        user.must_change_password = False
        user.save(update_fields=["must_change_password"])

        state2 = create_self_hosted_state(api_client, ww_app)
        resp2 = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_2",
            "state": state2,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp2.status_code == 200
        assert _json(resp2)["data"]["must_change_password"] is False

        user.must_change_password = True
        user.save(update_fields=["must_change_password"])

        state3 = create_self_hosted_state(api_client, ww_app)
        resp3 = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_3",
            "state": state3,
            "redirect_uri": REDIRECT_URI,
        })
        assert resp3.status_code == 200
        assert _json(resp3)["data"]["must_change_password"] is True
