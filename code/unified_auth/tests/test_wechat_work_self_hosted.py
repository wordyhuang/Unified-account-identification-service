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
        assert data["persisted"] is True
        assert data["token_type"] == "Bearer"
        assert resp["Cache-Control"] == "no-store"
        assert data["user"]["tenant_id"] == ww_app.tenant_id
        assert data["user"]["username"].startswith(f"wechat_work_{CORPID}_zhangsan")

        access = decode_access_token(data["access_token"])
        refresh = decode_access_token(data["refresh_token"])
        assert access["user_id"] == data["user"]["id"]
        assert access["app_id"] == ww_app.id
        assert access["app_key"] == ww_app.app_key
        assert access["tenant_id"] == ww_app.tenant_id
        assert access["provider"] == "wechat_work"
        assert access["login_mode"] == "self_hosted_qr"
        assert access["token_type"] == "access"
        assert access["jti"]
        assert refresh["token_type"] == "refresh"
        assert refresh["sid"] == access["sid"]

        user = User.objects.get(id=data["user"]["id"])
        assert user.phone == "13800138000"
        assert user.user_type == "internal"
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
            HTTP_AUTHORIZATION=f"Bearer {data['access_token']}",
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

    def test_phone_conflict_no_auto_merge(self, api_client, ww_app,
                                          tenant_default, monkeypatch):
        patch_wechat(monkeypatch)
        existing = User.objects.create_user(
            tenant=tenant_default, username="existing_phone",
            password="test1234", phone="13800138000", user_type="internal",
        )
        state = create_self_hosted_state(api_client, ww_app)
        resp = post_signed(api_client, ww_app, EXCHANGE_PATH, {
            "code": "CODE_1", "state": state, "redirect_uri": REDIRECT_URI,
        })
        assert resp.status_code == 409
        body = _json(resp)
        assert body["code"] == -10804
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        assert not SocialAccount.objects.filter(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        ).exists()
        existing.refresh_from_db()
        assert existing.last_login_at is None
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "binding_required"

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
        assert data["persisted"] is True
        assert data["user"]["user_type"] == "external"
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:OPENID_X"
        )
        assert social.identity_type == "external"
        assert social.user_id == data["user"]["id"]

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
        assert data["persisted"] is True
        assert resp["Cache-Control"] == "no-store"
        access = decode_access_token(data["access_token"])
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
        assert decode_access_token(data["access_token"])["login_mode"] == "self_hosted_qr"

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
        assert decode_access_token(data["access_token"])["login_mode"] == "self_hosted_oauth"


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
    def test_duplicate_corpid_rejected(self, api_client, staff_auth_headers, ww_app):
        other = Application.objects.create(
            tenant=ww_app.tenant, name="另一个应用",
            app_key="anotherkey001", app_secret="another_secret",
        )
        resp = api_client.put(
            f"/api/v1/admin/applications/{other.id}",
            json.dumps({"name": other.name, "wechat_work_corpid": CORPID}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 400
        body = _json(resp)
        assert body["code"] == -10602
        assert "CorpID" in body["message"]
        other.refresh_from_db()
        assert other.wechat_work_corpid is None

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
