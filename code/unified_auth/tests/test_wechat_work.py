import json
import threading
import time
from datetime import timedelta
from urllib.parse import urlparse, parse_qs

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.utils import timezone

from apps.accounts.models import SocialAccount, Tenant, User, WeChatWorkAuthState
from apps.accounts import wechat_work_utils as wtu
from apps.applications.models import Application
from apps.audit.models import AuditLog
from common.errors import ErrorCode
from common.utils import create_access_token, decode_access_token, generate_refresh_token

CORPID = "ww1234567890"
AGENTID = "1000002"
WB_SECRET = "ww_secret_abc"
REDIRECT_URI = "https://app.example.com/callback"
CALLBACK_PATH = "/api/v1/auth/wechat_work/callback"
AUTHORIZE_PATH = "/api/v1/auth/wechat_work/authorize"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="企微应用",
        app_key="ww_key_001",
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


@pytest.fixture
def pass_app_token(pass_app):
    return create_access_token({
        "app_id": pass_app.id,
        "app_key": pass_app.app_key,
        "tenant_id": pass_app.tenant_id,
        "token_type": "app",
    })


class FakeWeChat:
    """可编排的企业微信 API mock"""

    def __init__(self, token=None, userinfo=None, user_detail=None,
                 getuserdetail=None):
        self.token = token if token is not None else {
            "errcode": 0, "access_token": "mock_access_token", "expires_in": 7200
        }
        self.userinfo = userinfo if userinfo is not None else {"errcode": 0}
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

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, params))
        if url.endswith("/cgi-bin/gettoken"):
            data = self._next(self.token)
        elif url.endswith("/cgi-bin/auth/getuserinfo"):
            data = self._next(self.userinfo)
        elif url.endswith("/cgi-bin/user/get"):
            data = self._next(self.user_detail)
        elif url.endswith("/cgi-bin/corp/get_corp_info"):
            data = {"errcode": 0, "corp_name": "测试企业"}
        else:
            raise AssertionError(f"unexpected GET {url}")

        class Resp:
            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        return Resp(data)

    def post(self, url, params=None, json=None, timeout=None):
        self.calls.append(("POST", url, {"params": params, "body": json}))
        if url.endswith("/cgi-bin/auth/getuserdetail"):
            data = self._next(self.getuserdetail)
        else:
            raise AssertionError(f"unexpected POST {url}")

        class Resp:
            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        return Resp(data)


def patch_wechat(monkeypatch, **kwargs):
    fake = FakeWeChat(**kwargs)
    monkeypatch.setattr(wtu.requests, "get", fake.get)
    monkeypatch.setattr(wtu.requests, "post", fake.post)
    return fake


def authorize_and_state(api_client, app, **params):
    query = {
        "app_key": app.app_key,
        "redirect_uri": app.callback_urls[0],
    }
    query.update(params)
    resp = api_client.get(AUTHORIZE_PATH, query)
    data = _json(resp)
    assert data["code"] == 0, data
    state = WeChatWorkAuthState.objects.order_by("-id").first()
    return resp, data, state


def callback(api_client, state, **params):
    query = {"state": state.state}
    query.update(params)
    return api_client.get(CALLBACK_PATH, query)


def _params_with_exchange_code(params):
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


def location_params(resp):
    location = resp["Location"]
    parsed = urlparse(location)
    return parsed, _params_with_exchange_code(parse_qs(parsed.query))


def location_params_from_url(url):
    parsed = urlparse(url)
    return parsed, _params_with_exchange_code(parse_qs(parsed.query))


def callback_choice_token(resp):
    """从托管回调 302 地址中提取账号选择页临时凭证"""
    parsed, query = location_params(resp)
    assert parsed.path == "/wecom-login/choice"
    return query["token"][0]


def pending_new_account(api_client, token, password="NewPass1234"):
    resp = api_client.post(
        f"/api/v1/public/wecom-login/{token}/new-account",
        {"password": password, "confirm_password": password, "confirm_bind": True},
        content_type="application/json",
    )
    data = _json(resp)
    assert resp.status_code == 200 and data["code"] == 0, data
    return location_params_from_url(data["data"]["redirect_url"])


def pending_login_existing(api_client, token, account, password="test1234"):
    resp = api_client.post(
        f"/api/v1/public/wecom-login/{token}/login",
        {"account": account, "password": password, "confirm_bind": True},
        content_type="application/json",
    )
    data = _json(resp)
    assert resp.status_code == 200 and data["code"] == 0, data
    return location_params_from_url(data["data"]["redirect_url"])


# ==================== authorize ====================


class TestWechatWorkAuthorize:
    def test_authorize_oauth_default(self, api_client, ww_app):
        resp, data, state = authorize_and_state(api_client, ww_app, state="CLIENT_STATE")
        body = data["data"]
        assert body["mode"] == "oauth"
        assert body["expires_in"] == 600
        url = body["authorize_url"]
        assert url.startswith("https://open.weixin.qq.com/connect/oauth2/authorize?")
        assert url.endswith("#wechat_redirect")
        query = parse_qs(url.split("?", 1)[1].split("#", 1)[0])
        assert query["appid"] == [CORPID]
        assert query["redirect_uri"] == ["http://testserver" + CALLBACK_PATH]
        assert query["response_type"] == ["code"]
        assert query["scope"] == ["snsapi_base"]
        assert query["state"] == [state.state]
        assert query["agentid"] == [AGENTID]
        assert state.redirect_uri == REDIRECT_URI
        assert state.client_state == "CLIENT_STATE"
        assert state.mode == "oauth"
        assert state.scope == "snsapi_base"
        delta = (state.expires_at - state.created_at).total_seconds()
        assert 599 <= delta <= 601

    def test_authorize_oauth_privateinfo_scope(self, api_client, ww_app):
        _, data, state = authorize_and_state(
            api_client, ww_app, scope="snsapi_privateinfo"
        )
        url = data["data"]["authorize_url"]
        query = parse_qs(url.split("?", 1)[1].split("#", 1)[0])
        assert query["scope"] == ["snsapi_privateinfo"]
        assert state.scope == "snsapi_privateinfo"

    def test_authorize_qr_mode(self, api_client, ww_app):
        _, data, state = authorize_and_state(api_client, ww_app, mode="qr")
        body = data["data"]
        assert body["mode"] == "qr"
        url = body["authorize_url"]
        assert url.startswith("https://login.work.weixin.qq.com/wwlogin/sso/login?")
        query = parse_qs(urlparse(url).query)
        assert query["login_type"] == ["CorpApp"]
        assert query["appid"] == [CORPID]
        assert query["agentid"] == [AGENTID]
        assert query["redirect_uri"] == ["http://testserver" + CALLBACK_PATH]
        assert query["state"] == [state.state]
        assert "scope" not in query
        assert state.mode == "qr"

    def test_authorize_qr_ignores_invalid_scope(self, api_client, ww_app):
        resp, data, _ = authorize_and_state(
            api_client, ww_app, mode="qr", scope="snsapi_userinfo"
        )
        assert resp.status_code == 200
        assert data["code"] == 0

    @pytest.mark.parametrize("params", [
        {"redirect_uri": REDIRECT_URI},
        {"app_key": "ww_key_001"},
    ])
    def test_authorize_missing_required_params(self, api_client, ww_app, params):
        resp = api_client.get(AUTHORIZE_PATH, params)
        data = _json(resp)
        assert resp.status_code == 400
        assert data["code"] == -10601

    def test_authorize_app_not_found(self, api_client, ww_app):
        resp = api_client.get(
            AUTHORIZE_PATH,
            {"app_key": "no_such_key", "redirect_uri": REDIRECT_URI},
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10501

    def test_authorize_app_disabled(self, api_client, ww_app):
        ww_app.status = False
        ww_app.save()
        resp = api_client.get(
            AUTHORIZE_PATH,
            {"app_key": ww_app.app_key, "redirect_uri": REDIRECT_URI},
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10502

    def test_authorize_tenant_disabled(self, api_client, ww_app, tenant_default):
        tenant_default.status = False
        tenant_default.save()
        resp = api_client.get(
            AUTHORIZE_PATH,
            {"app_key": ww_app.app_key, "redirect_uri": REDIRECT_URI},
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10205

    @pytest.mark.parametrize("field", [
        "wechat_work_corpid", "wechat_work_agentid", "wechat_work_secret"
    ])
    def test_authorize_config_incomplete(self, api_client, ww_app, field):
        setattr(ww_app, field, "")
        ww_app.save()
        resp = api_client.get(
            AUTHORIZE_PATH,
            {"app_key": ww_app.app_key, "redirect_uri": REDIRECT_URI},
        )
        data = _json(resp)
        assert resp.status_code == 400
        assert data["code"] == -10801
        assert data["message"] == "企业微信应用未配置，请联系管理员"

    @pytest.mark.parametrize("redirect_uri", [
        "https://app.example.com/callback/",
        "https://app.example.com/callback/extra",
        "https://app.example.com/call",
        "https://evil.example.com/callback",
    ])
    def test_authorize_redirect_uri_not_in_whitelist(self, api_client, ww_app, redirect_uri):
        resp = api_client.get(
            AUTHORIZE_PATH,
            {"app_key": ww_app.app_key, "redirect_uri": redirect_uri},
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_authorize_invalid_oauth_scope(self, api_client, ww_app):
        resp = api_client.get(AUTHORIZE_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "scope": "snsapi_userinfo",
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_authorize_invalid_mode(self, api_client, ww_app):
        resp = api_client.get(AUTHORIZE_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "mode": "unknown",
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_authorize_policy_pass_without_external(self, api_client, ww_app):
        ww_app.unpersisted_user_policy = "pass_without_persist"
        ww_app.default_access_user_types = ["internal"]
        ww_app.save()
        resp = api_client.get(AUTHORIZE_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
        })
        data = _json(resp)
        assert resp.status_code == 400
        assert data["code"] == -10602
        assert data["message"] == "开启登录放行不落库前请先开放外部用户"

    def test_authorize_callback_url_setting(self, api_client, ww_app, settings):
        settings.WECHAT_WORK_CALLBACK_URL = "https://auth.example.com/ww/cb"
        _, data, _ = authorize_and_state(api_client, ww_app)
        url = data["data"]["authorize_url"]
        query = parse_qs(url.split("?", 1)[1].split("#", 1)[0])
        assert query["redirect_uri"] == ["https://auth.example.com/ww/cb"]

    def test_authorize_state_too_long(self, api_client, ww_app):
        resp = api_client.get(AUTHORIZE_PATH, {
            "app_key": ww_app.app_key,
            "redirect_uri": REDIRECT_URI,
            "state": "x" * 257,
        })
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_authorize_validation_order(self, api_client, ww_app, tenant_default):
        ww_app.status = False
        ww_app.wechat_work_corpid = ""
        ww_app.save()
        resp = api_client.get(AUTHORIZE_PATH, {
            "app_key": ww_app.app_key, "redirect_uri": REDIRECT_URI,
        })
        assert _json(resp)["code"] == -10502


# ==================== callback：state ====================


class TestWechatWorkCallbackState:
    def test_callback_missing_state(self, api_client):
        resp = api_client.get(CALLBACK_PATH, {"code": "abc"})
        data = _json(resp)
        assert resp.status_code == 400
        assert data["code"] == -10602
        assert data["message"] == "state 无效或已过期"

    def test_callback_invalid_state(self, api_client):
        resp = api_client.get(CALLBACK_PATH, {"state": "not_exist", "code": "abc"})
        assert resp.status_code == 400
        assert _json(resp)["message"] == "state 无效或已过期"

    def test_callback_expired_state(self, api_client, ww_app):
        state = WeChatWorkAuthState.objects.create(
            state="expired_state", app_key=ww_app.app_key,
            redirect_uri=REDIRECT_URI, scope="snsapi_base", mode="oauth",
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        resp = callback(api_client, state, code="abc")
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_callback_used_state(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        first = callback(api_client, state, code="abc")
        assert first.status_code == 302
        second = callback(api_client, state, code="abc")
        assert second.status_code == 400
        assert _json(second)["code"] == -10602

    @pytest.mark.django_db(transaction=True)
    def test_callback_uses_db_state_across_connections(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        cache.clear()
        state_id = state.id
        results = []

        def worker():
            try:
                from apps.accounts.models import WeChatWorkAuthState as Model
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT state FROM accounts_wechat_work_auth_state WHERE id = %s",
                        [state_id],
                    )
                    results.append(cursor.fetchone())
            finally:
                connection.close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        assert results and results[0][0] == state.state

    @pytest.mark.django_db(transaction=True)
    def test_callback_state_concurrent_consume(self, ww_app):
        state = WeChatWorkAuthState.objects.create(
            state="concurrent_state", app_key=ww_app.app_key,
            redirect_uri=REDIRECT_URI, scope="snsapi_base", mode="oauth",
            expires_at=timezone.now() + timedelta(seconds=600),
        )
        outcomes = []
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        def worker():
            try:
                barrier.wait(timeout=5)
                result = None
                for _ in range(20):
                    try:
                        result = wtu.consume_state(state.state)
                        break
                    except Exception:
                        time.sleep(0.02)
                with lock:
                    outcomes.append(result is not None)
            except Exception:
                with lock:
                    outcomes.append(False)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count(True) == 1

    def test_callback_allows_qr_authorized_state(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app, mode="qr")
        resp = callback(api_client, state, code="abc")
        assert resp.status_code == 302
        assert callback_choice_token(resp)


# ==================== callback：失败重定向 ====================


class TestWechatWorkCallbackErrors:
    def test_callback_invalid_code_expired(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 40029, "errmsg": "invalid code"})
        _, _, state = authorize_and_state(api_client, ww_app, state="APP_STATE")
        resp = callback(api_client, state, code="bad")
        assert resp.status_code == 302
        parsed, params = location_params(resp)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
        assert params["error_code"] == ["-10803"]
        assert params["error_message"] == ["企业微信授权码无效或已过期"]
        assert params["state"] == ["APP_STATE"]
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"

    def test_callback_wechat_api_error(self, api_client, ww_app, monkeypatch):
        patch_wechat(monkeypatch, userinfo={"errcode": 50001, "errmsg": "server error"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="abc")
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["error_code"] == ["-10802"]
        assert params["error_message"] == ["企业微信API调用失败"]
        assert params["wechat_errcode"] == ["50001"]
        assert params["wechat_errmsg"] == ["server error"]
        assert "state" not in params

    def test_callback_user_denied(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, error="access_denied",
                        error_description="用户拒绝授权")
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["error_code"] == ["-10602"]
        assert params["error_message"] == ["用户拒绝授权"]

    def test_callback_missing_code(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state)
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["error_code"] == ["-10602"]

    def test_callback_config_missing_after_authorize(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        ww_app.wechat_work_secret = ""
        ww_app.save()
        resp = callback(api_client, state, code="abc")
        _, params = location_params(resp)
        assert params["error_code"] == ["-10801"]
        assert params["error_message"] == ["企业微信应用未配置，请联系管理员"]

    def test_callback_redirect_uri_comes_from_state(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = api_client.get(CALLBACK_PATH, {
            "state": state.state, "code": "abc",
            "redirect_uri": "https://evil.example.com/steal",
        })
        assert resp.status_code == 302
        assert resp["Location"].startswith(REDIRECT_URI)

    def test_callback_preserves_existing_query(self, api_client, ww_app):
        app_cb = "https://app.example.com/callback?foo=1"
        ww_app.callback_urls = [app_cb]
        ww_app.save()
        _, _, state = authorize_and_state(
            api_client, ww_app, redirect_uri=app_cb, state="S"
        )
        resp = callback(api_client, state)
        assert resp.status_code == 302
        assert resp["Location"].startswith(app_cb + "&error_code=")
        parsed, params = location_params(resp)
        assert params["foo"] == ["1"]
        assert params["state"] == ["S"]

    def test_callback_policy_changed_after_authorize(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        ww_app.unpersisted_user_policy = "pass_without_persist"
        ww_app.default_access_user_types = ["internal"]
        ww_app.save()
        resp = callback(api_client, state, code="abc")
        _, params = location_params(resp)
        assert params["error_code"] == ["-10602"]
        assert params["error_message"] == ["开启登录放行不落库前请先开放外部用户"]

    def test_callback_tenant_disabled_after_authorize(self, api_client, ww_app, tenant_default):
        _, _, state = authorize_and_state(api_client, ww_app)
        tenant_default.status = False
        tenant_default.save()
        resp = callback(api_client, state, code="abc")
        _, params = location_params(resp)
        assert params["error_code"] == ["-10205"]

    def test_callback_app_disabled_after_authorize(self, api_client, ww_app):
        _, _, state = authorize_and_state(api_client, ww_app)
        ww_app.status = False
        ww_app.save()
        resp = callback(api_client, state, code="abc")
        _, params = location_params(resp)
        assert params["error_code"] == ["-10502"]

    def test_callback_wechat_network_failure_redirects_api_error(self, api_client, ww_app, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(wtu.requests, "get", boom)
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="abc")
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["error_code"] == ["-10802"]
        assert params["error_message"] == ["企业微信API调用失败"]

    def test_callback_internal_exception_redirects(self, api_client, ww_app, monkeypatch):
        from apps.accounts import wechat_work_views as wwv

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        _, _, state = authorize_and_state(api_client, ww_app)
        monkeypatch.setattr(wwv, "_handle_callback", boom)
        resp = callback(api_client, state, code="abc")
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["error_code"] == ["-10901"]


# ==================== callback：用户匹配与落库 ====================


class TestWechatWorkUserResolution:
    def test_internal_login_new_account_base(self, api_client, ww_app, monkeypatch, tenant_default):
        fake = patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app, state="S")
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        # 未绑定账号不再自动建号，进入账号选择流程
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 0

        info = api_client.get(f"/api/v1/public/wecom-login/{token}")
        preview = _json(info)["data"]
        assert preview["suggested_username"] == "zhangsan"

        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        assert params["state"] == ["S"]
        access = decode_access_token(params["access_token"][0])
        refresh = decode_access_token(params["refresh_token"][0])
        assert refresh["token_type"] == "refresh"
        user = User.objects.get(id=access["user_id"])
        assert user.tenant_id == tenant_default.id
        assert user.user_type == "internal"
        assert user.username == "zhangsan"
        assert user.nickname == "张三"
        assert user.phone == "13800138000"
        assert user.last_login_at is not None
        assert user.must_change_password is False
        assert user.check_password("NewPass1234")
        assert params["created_new_user"] == ["true"]
        assert params["must_change_password"] == ["false"]
        assert "mismatched_fields" not in params
        assert access["tenant_id"] == tenant_default.id
        social = SocialAccount.objects.get(provider="wechat_work", open_id=f"{CORPID}:zhangsan")
        assert social.user_id == user.id
        assert social.extra_data["corpid"] == CORPID
        assert social.extra_data["userid"] == "zhangsan"
        assert social.extra_data["identity_type"] == "internal"
        # 未携带 user_ticket → 调用 user/get 详情
        assert any("user/get" in c[1] for c in fake.calls if c[0] == "GET")

    def test_unbound_callback_binds_pending_to_browser(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app, state="S")
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        morsel = resp.cookies["uais_wecom_pending"]
        assert morsel.value
        assert morsel["httponly"]
        assert morsel["samesite"] == "Lax"
        assert morsel["path"] == "/"

        # 其他浏览器仅拿到链接无法查看或完成绑定
        other = Client()
        blocked_info = other.get(f"/api/v1/public/wecom-login/{token}")
        assert blocked_info.status_code == 403
        assert "同一浏览器" in _json(blocked_info)["message"]
        blocked_bind = other.post(
            f"/api/v1/public/wecom-login/{token}/new-account",
            {"password": "NewPass1234", "confirm_password": "NewPass1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert blocked_bind.status_code == 403
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 0

        # 发起登录的浏览器可看到待绑定企微身份并完成绑定
        info = api_client.get(f"/api/v1/public/wecom-login/{token}")
        assert info.status_code == 200
        assert _json(info)["data"]["wechat_work_identity"]["name"] == "张三"
        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        assert SocialAccount.objects.filter(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        ).exists()

    def test_internal_auto_create_assigns_auto_groups(self, api_client, ww_app, monkeypatch,
                                                      tenant_default, tenant_b):
        from apps.users.models import UserGroup, UserGroupMember
        active_group = UserGroup.objects.create(tenant=tenant_default, name="企微自动落库组")
        disabled_group = UserGroup.objects.create(
            tenant=tenant_default, name="停用组", status=False,
        )
        other_tenant_group = UserGroup.objects.create(tenant=tenant_b, name="其他租户组")
        ww_app.wechat_work_auto_group_ids = [
            active_group.id, disabled_group.id, other_tenant_group.id, 999999,
        ]
        ww_app.save(update_fields=["wechat_work_auto_group_ids"])

        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "wangwu"})
        _, _, state = authorize_and_state(api_client, ww_app, state="G")
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["created_new_user"] == ["true"]
        user = User.objects.get(tenant_id=tenant_default.id, username="wangwu")
        assert list(
            UserGroupMember.objects.filter(user=user).values_list("group_id", flat=True)
        ) == [active_group.id]

    def test_new_user_password_meets_policy(self, monkeypatch):
        monkeypatch.setenv("PASSWORD_MIN_LENGTH", "20")
        monkeypatch.setenv("PASSWORD_MUST_HAVE_DIGIT", "true")
        monkeypatch.setenv("PASSWORD_MUST_HAVE_UPPER", "true")
        from apps.accounts.wechat_work_service import _generate_policy_password
        password = _generate_policy_password()
        assert len(password) >= 20
        assert any(ch.isdigit() for ch in password)
        assert any(ch.isupper() for ch in password)
        assert any(ch.islower() for ch in password)

    def test_internal_privateinfo_detail_and_phone_match(self, api_client, ww_app, monkeypatch, tenant_default):
        existing = User.objects.create_user(
            tenant=tenant_default, username="existing_by_phone",
            password="test1234", phone="13800138000", user_type="internal",
        )
        fake = patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "userid": "zhangsan", "user_ticket": "TICKET"},
            getuserdetail={
                "errcode": 0, "name": "张三", "mobile": "13800138000",
                "email": "z@example.com", "avatar": "https://wx/a.png",
                "department_name": "研发部",
            },
        )
        _, _, state = authorize_and_state(api_client, ww_app, scope="snsapi_privateinfo")
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        # 未绑定时不自动按手机号匹配，选择「我有账号」登录后建立绑定
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        _, params = pending_login_existing(api_client, token, existing.username)
        assert params["persisted"] == ["true"]
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == existing.id
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.user_id == existing.id
        assert social.extra_data["identity_type"] == "internal"
        assert any(c[0] == "POST" and "getuserdetail" in c[1] for c in fake.calls)
        existing.refresh_from_db()
        assert existing.last_login_at is not None
        assert existing.username == "existing_by_phone"
        assert existing.nickname != "张三"
        assert params["created_new_user"] == ["false"]
        assert params["mismatched_fields"] == [
            "username", "nickname", "avatar", "department", "email",
        ]

    def test_social_account_match_updates_last_login(self, api_client, ww_app, monkeypatch, tenant_default):
        user = User.objects.create_user(
            tenant=tenant_default, username="social_user",
            password="test1234", user_type="internal",
        )
        SocialAccount.objects.create(
            user=user, provider="wechat_work", open_id=f"{CORPID}:zhangsan",
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        _, params = location_params(resp)
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == user.id
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        user.refresh_from_db()
        assert user.last_login_at is not None

    def test_social_bound_disabled_user_rejected(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        user = User.objects.create_user(
            tenant=tenant_default, username="disabled_social",
            password="test1234", user_type="internal", status=0,
        )
        SocialAccount.objects.create(
            user=user, provider="wechat_work", open_id=f"{CORPID}:zhangsan",
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app, state="S")
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["error_code"] == [str(ErrorCode.USER_DISABLED)]
        assert "access_token" not in params
        audit = AuditLog.objects.filter(action="wechat_work.login").latest("id")
        assert audit.detail["result"] == "failure"
        assert audit.detail["reason"] == "user_disabled"

    def test_detail_failure_degrades_gracefully(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "userid": "zhangsan"},
            user_detail={"errcode": 60011, "errmsg": "no privilege"},
        )
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        user = User.objects.get(id=decode_access_token(params["access_token"][0])["user_id"])
        assert user.nickname == "企业微信用户"
        assert user.phone is None

    def test_detail_post_failure_degrades_gracefully(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "userid": "zhangsan", "user_ticket": "T"},
            getuserdetail={"errcode": 48002, "errmsg": "api forbidden"},
        )
        _, _, state = authorize_and_state(api_client, ww_app, scope="snsapi_privateinfo")
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        user = User.objects.get(id=decode_access_token(params["access_token"][0])["user_id"])
        assert user.nickname == "企业微信用户"

    def test_identity_fields_case_insensitive(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "UserId": "lisi", "UserTicket": "TICKET"},
            getuserdetail={"errcode": 0, "Name": "李四", "Mobile": "13900139000"},
        )
        _, _, state = authorize_and_state(api_client, ww_app, scope="snsapi_privateinfo")
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        user = User.objects.get(id=decode_access_token(params["access_token"][0])["user_id"])
        assert user.username == "lisi"
        assert user.nickname == "李四"
        assert user.phone == "13900139000"

    def test_token_cached_between_logins(self, api_client, ww_app, monkeypatch):
        fake = patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state1 = authorize_and_state(api_client, ww_app)
        assert callback(api_client, state1, code="C1").status_code == 302
        _, _, state2 = authorize_and_state(api_client, ww_app)
        assert callback(api_client, state2, code="C2").status_code == 302
        gettoken_calls = [c for c in fake.calls if c[1].endswith("/cgi-bin/gettoken")]
        assert len(gettoken_calls) == 1
        assert cache.get(f"wechat_work:access_token:{ww_app.id}") == "mock_access_token"

    @pytest.mark.parametrize("retry_errcode", [40001, 42001])
    def test_token_invalid_retry_once(self, api_client, ww_app, monkeypatch, retry_errcode):
        fake = patch_wechat(
            monkeypatch,
            token=[
                {"errcode": 0, "access_token": "token_1"},
                {"errcode": 0, "access_token": "token_2"},
            ],
            userinfo=[
                {"errcode": retry_errcode, "errmsg": "token expired"},
                {"errcode": 0, "userid": "zhangsan"},
            ],
        )
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        gettoken_calls = [c for c in fake.calls if c[1].endswith("/cgi-bin/gettoken")]
        assert len(gettoken_calls) == 2
        userinfo_calls = [c for c in fake.calls if "getuserinfo" in c[1]]
        assert len(userinfo_calls) == 2
        assert cache.get(f"wechat_work:access_token:{ww_app.id}") == "token_2"

    def test_token_retry_only_once(self, api_client, ww_app, monkeypatch):
        patch_wechat(
            monkeypatch,
            token=[
                {"errcode": 0, "access_token": "token_1"},
                {"errcode": 0, "access_token": "token_2"},
            ],
            userinfo=[
                {"errcode": 40001},
                {"errcode": 40001},
            ],
        )
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        _, params = location_params(resp)
        assert params["error_code"] == ["-10802"]

    def test_external_user_no_detail_call(self, api_client, ww_app, monkeypatch, tenant_default):
        fake = patch_wechat(monkeypatch, userinfo={"errcode": 0, "openid": "oEXT123"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        user = User.objects.get(id=decode_access_token(params["access_token"][0])["user_id"])
        assert user.user_type == "external"
        assert user.username == "oEXT123"
        assert user.nickname == "企业微信用户"
        assert user.phone is None
        assert not any("getuserdetail" in c[1] for c in fake.calls)
        assert not any(c[1].endswith("/cgi-bin/user/get") for c in fake.calls)
        social = SocialAccount.objects.get(provider="wechat_work", open_id=f"{CORPID}:oEXT123")
        assert social.extra_data["identity_type"] == "external"
        assert social.extra_data["openid"] == "oEXT123"

    def test_cross_tenant_social_account_isolated(
        self, api_client, ww_app, user_b, tenant_b, monkeypatch, tenant_default
    ):
        SocialAccount.objects.create(
            user=user_b, provider="wechat_work", open_id=f"{CORPID}:zhangsan",
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        # 社交绑定按租户隔离：同 open_id 在其他租户已绑定不影响本租户登录
        assert params["persisted"] == ["true"]
        assert "access_token" in params
        new_user = User.objects.get(
            id=decode_access_token(params["access_token"][0])["user_id"]
        )
        assert new_user.tenant_id == tenant_default.id
        assert new_user.id != user_b.id
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        assert User.objects.filter(tenant_id=tenant_b.id).count() == 1
        assert SocialAccount.objects.filter(
            tenant_id=tenant_default.id, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", user_id=new_user.id,
        ).exists()
        assert SocialAccount.objects.filter(
            tenant_id=tenant_b.id, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan", user_id=user_b.id,
        ).exists()

    def test_username_case_insensitive_match_binds_existing(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        existing = User.objects.create_user(
            tenant=tenant_default, username="ZhangSan",
            password="test1234", user_type="internal",
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        # 登录名大小写不敏感匹配已有账号，但需由用户确认登录后绑定
        _, params = pending_login_existing(api_client, token, "zhangsan")
        assert params["persisted"] == ["true"]
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == existing.id
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1
        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.user_id == existing.id
        existing.refresh_from_db()
        assert existing.last_login_at is not None
        assert existing.username == "ZhangSan"
        assert params["created_new_user"] == ["false"]
        # 登录名命中大小写不敏感，但实际字符串不同需作为差异字段返回
        assert "username" in params.get("mismatched_fields", [])

    def test_username_conflict_with_inactive_user_append_suffix(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        existing = User.objects.create_user(
            tenant=tenant_default, username="zhangsan",
            password="test1234", user_type="internal", status=0,
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["persisted"] == ["true"]
        new_user = User.objects.get(
            id=decode_access_token(params["access_token"][0])["user_id"]
        )
        assert new_user.id != existing.id
        assert new_user.username != existing.username
        assert new_user.username.startswith("zhangsan_")
        assert len(new_user.username) <= 64

    def test_username_too_long_truncated(self, api_client, ww_app, monkeypatch):
        long_id = "u" * 80
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": long_id})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        user = User.objects.get(id=decode_access_token(params["access_token"][0])["user_id"])
        assert len(user.username) <= 64
        assert user.username.startswith("u" * 50)

    def test_callback_login_audit_logged(self, api_client, ww_app, monkeypatch, tenant_default):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        pending_new_account(api_client, token)
        assert AuditLog.objects.filter(
            tenant=tenant_default, action="wechat_work.login"
        ).exists()


# ==================== pass_without_persist / 临时身份 ====================


def transient_token(app, **overrides):
    payload = {
        "user_id": None,
        "transient": True,
        "tenant_id": app.tenant_id,
        "app_id": app.id,
        "app_key": app.app_key,
        "provider": "wechat_work",
        "open_id": "oEXT",
        "identity_type": "external",
        "user_type": "external",
        "profile": {
            "nickname": "外部用户",
            "avatar": "https://wx.example.com/a.png",
            "mobile": "13800138000",
            "email": "ext@example.com",
            "department": "外部单位",
        },
    }
    payload.update(overrides)
    return create_access_token(payload)


def bearer(token):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


def auth_url(path, pass_app_token):
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}access_token={pass_app_token}"


def transient_login_params(api_client, pass_app, monkeypatch, userinfo=None):
    patch_wechat(
        monkeypatch,
        userinfo=userinfo or {"errcode": 0, "openid": "oEXT"},
    )
    _, _, state = authorize_and_state(api_client, pass_app)
    resp = callback(api_client, state, code="CODE")
    assert resp.status_code == 302
    _, params = location_params(resp)
    return params


class TestPassWithoutPersistCallback:
    def test_pass_without_persist_no_user_created(
        self, api_client, pass_app, monkeypatch, tenant_default
    ):
        params = transient_login_params(api_client, pass_app, monkeypatch)
        assert params["persisted"] == ["false"]
        access = decode_access_token(params["access_token"][0])
        refresh = decode_access_token(params["refresh_token"][0])
        assert access["transient"] is True
        assert access["user_id"] is None
        assert access["tenant_id"] == tenant_default.id
        assert access["app_id"] == pass_app.id
        assert access["app_key"] == pass_app.app_key
        assert access["provider"] == "wechat_work"
        assert access["open_id"] == "oEXT"
        assert access["identity_type"] == "external"
        assert access["user_type"] == "external"
        assert access["profile"]["nickname"] == "企业微信用户"
        assert access["profile"]["avatar"] is None
        assert access["profile"]["mobile"] is None
        assert access["profile"]["email"] is None
        assert access["profile"]["department"] is None
        assert refresh["transient"] is True
        assert refresh["token_type"] == "refresh"
        assert refresh["open_id"] == "oEXT"
        assert refresh["profile"] == access["profile"]
        assert not User.objects.filter(tenant_id=tenant_default.id).exists()
        assert not SocialAccount.objects.exclude(provider="wechat_work").exists()
        assert not SocialAccount.objects.filter(provider="wechat_work").exists()

    def test_pass_without_persist_matched_user_normal_login(
        self, api_client, pass_app, monkeypatch, tenant_default
    ):
        user = User.objects.create_user(
            tenant=tenant_default, username="bound_user",
            password="test1234", user_type="internal",
        )
        SocialAccount.objects.create(
            user=user, provider="wechat_work", open_id=f"{CORPID}:zhangsan",
        )
        params = transient_login_params(
            api_client, pass_app, monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"}
        )
        assert params["persisted"] == ["true"]
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == user.id
        assert access.get("transient") is not True
        assert User.objects.filter(tenant_id=tenant_default.id).count() == 1

    def test_pass_without_persist_privateinfo_profile_claims(
        self, api_client, pass_app, monkeypatch
    ):
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "userid": "zhangsan", "user_ticket": "T"},
            getuserdetail={
                "errcode": 0, "name": "张三", "mobile": "13800138000",
                "email": "z@example.com", "avatar": "https://wx/a.png",
                "department_name": "研发部",
            },
        )
        _, _, state = authorize_and_state(
            api_client, pass_app, scope="snsapi_privateinfo"
        )
        resp = callback(api_client, state, code="CODE")
        _, params = location_params(resp)
        assert params["persisted"] == ["false"]
        access = decode_access_token(params["access_token"][0])
        assert access["open_id"] == "zhangsan"
        assert access["identity_type"] == "internal"
        assert access["profile"] == {
            "nickname": "张三",
            "avatar": "https://wx/a.png",
            "mobile": "13800138000",
            "email": "z@example.com",
            "department": "研发部",
        }
        assert not User.objects.filter(tenant_id=pass_app.tenant_id).exists()

    def test_new_account_does_not_auto_match_by_phone(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        existing = User.objects.create_user(
            tenant=tenant_default, username="only_phone_user",
            password="test1234", phone="13800138000", user_type="internal",
        )
        patch_wechat(
            monkeypatch,
            userinfo={"errcode": 0, "userid": "zhangsan"},
            user_detail={"errcode": 0, "name": "张三"},
        )
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        new_id = decode_access_token(params["access_token"][0])["user_id"]
        assert new_id != existing.id


class TestTransientMiddleware:
    def test_whitelist_allows_me_get(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 200
        assert _json(resp)["code"] == 0

    def test_whitelist_allows_me_profile_get(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        resp = api_client.get(
            auth_url("/api/v1/auth/me/profile", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 200
        assert _json(resp)["code"] == 0

    @pytest.mark.parametrize("method,path", [
        ("put", "/api/v1/auth/me"),
        ("put", "/api/v1/auth/me/profile"),
        ("patch", "/api/v1/auth/me/password"),
        ("post", "/api/v1/auth/me/password/entry"),
        ("get", "/api/v1/auth/me/password"),
        ("get", "/api/v1/auth/me/tags"),
    ])
    def test_whitelist_rejects_other_paths(
        self, api_client, pass_app, pass_app_token, method, path
    ):
        token = transient_token(pass_app)
        fn = getattr(api_client, method)
        kwargs = bearer(token)
        if method in ("put", "patch", "post"):
            kwargs["data"] = json.dumps({"password": "newpass123"})
            kwargs["content_type"] = "application/json"
        resp = fn(auth_url(path, pass_app_token), **kwargs)
        data = _json(resp)
        assert resp.status_code == 403
        assert data["code"] == -10106
        assert data["message"] == "未落库用户不支持该操作"

    def test_transient_logout(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        resp = api_client.post(
            auth_url("/api/v1/auth/logout", pass_app_token),
            content_type="application/json",
            data=json.dumps({}), **bearer(token),
        )
        assert resp.status_code == 200
        assert _json(resp)["code"] == 0

    @pytest.mark.parametrize("field", ["tenant_id", "app_id", "provider", "open_id"])
    @pytest.mark.parametrize("value", [None, ""])
    def test_claims_incomplete(self, api_client, pass_app, pass_app_token, field, value):
        token = transient_token(pass_app, **{field: value})
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10002

    @pytest.mark.parametrize("claim", ["is_superadmin", "is_staff"])
    def test_conflict_claims_rejected(
        self, api_client, pass_app, pass_app_token, claim
    ):
        token = transient_token(pass_app, **{claim: True})
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10002

    def test_tenant_disabled(
        self, api_client, pass_app, pass_app_token, tenant_default
    ):
        token = transient_token(pass_app)
        tenant_default.status = False
        tenant_default.save()
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10205

    def test_app_disabled(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        pass_app.status = False
        pass_app.save()
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        # URL 应用认证先于 Token 中间件拦截已禁用的应用
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10501

        # 直接调用 Token 中间件验证 transient 分支的 APP_DISABLED 兜底
        from django.test import RequestFactory
        from middlewares.token_auth import TokenAuthenticationMiddleware

        request = RequestFactory().get("/api/v1/auth/me")
        request.META["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        request.app = pass_app
        result = TokenAuthenticationMiddleware(lambda req: None).process_request(request)
        assert result.status_code == 403
        assert json.loads(result.content)["code"] == -10502

    def test_app_not_found(self, api_client, pass_app, pass_app_token):
        app_id = pass_app.id
        token = transient_token(pass_app, app_id=app_id + 99999)
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10501

    def test_app_cross_tenant(self, api_client, pass_app, pass_app_token, tenant_b):
        token = transient_token(pass_app, tenant_id=tenant_b.id)
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10501

    def test_policy_changed(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        pass_app.unpersisted_user_policy = "auto_create"
        pass_app.save()
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10103

    def test_external_removed(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        pass_app.default_access_user_types = ["internal"]
        pass_app.save()
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10103

    def test_transient_refresh_preserves_claims(
        self, api_client, pass_app, pass_app_token, monkeypatch
    ):
        params = transient_login_params(api_client, pass_app, monkeypatch)
        refresh_token = params["refresh_token"][0]
        resp = api_client.post(
            "/api/v1/auth/token/refresh",
            json.dumps({"refresh_token": refresh_token}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        new_access = decode_access_token(data["token"])
        new_refresh = decode_access_token(data["refresh_token"])
        assert new_access["transient"] is True
        assert new_access["user_id"] is None
        assert new_access["tenant_id"] == pass_app.tenant_id
        assert new_access["app_id"] == pass_app.id
        assert new_access["app_key"] == pass_app.app_key
        assert new_access["provider"] == "wechat_work"
        assert new_access["open_id"] == "oEXT"
        assert new_access["identity_type"] == "external"
        assert new_access["user_type"] == "external"
        assert new_access["profile"] == {
            "nickname": "企业微信用户", "avatar": None,
            "mobile": None, "email": None, "department": None,
        }
        assert new_refresh["token_type"] == "refresh"
        assert new_refresh["transient"] is True
        assert new_refresh["open_id"] == "oEXT"
        # 刷新后的 Token 可继续访问白名单接口
        resp2 = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(data["token"])
        )
        assert resp2.status_code == 200


class TestTransientAuthContracts:
    def test_auth_me_transient_contract(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app, profile={
            "nickname": "张三", "avatar": "https://wx/a.png",
            "mobile": "13800138000", "email": "z@example.com",
            "department": None,
        })
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["id"] is None
        assert data["uuid"] is None
        assert data["user_type"] == "external"
        assert data["username"] is None
        assert data["email"] == "z@example.com"
        assert data["phone"] == "13800138000"
        assert data["nickname"] == "张三"
        assert data["avatar"] == "https://wx/a.png"
        assert data["department"] is None
        assert data["status"] is None
        assert data["tenant_id"] == pass_app.tenant_id
        assert data["last_login_at"] is None
        assert data["created_at"] is None
        assert data["tags"] == []
        assert data["company"] is None
        assert data["persisted"] is False
        assert data["transient"] is True
        assert data["provider"] == "wechat_work"
        assert data["open_id"] == "oEXT"
        assert data["identity_type"] == "external"
        assert data["app_id"] == pass_app.id
        assert data["app_key"] == pass_app.app_key

    def test_auth_me_transient_missing_profile_nulls(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app, profile={})
        resp = api_client.get(
            auth_url("/api/v1/auth/me", pass_app_token), **bearer(token)
        )
        data = _json(resp)["data"]
        assert data["nickname"] == "企业微信用户"
        assert data["email"] is None
        assert data["phone"] is None
        assert data["avatar"] is None
        assert data["department"] is None

    def test_auth_profile_transient_contract(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app, profile={
            "nickname": "张三", "avatar": "https://wx/a.png",
            "mobile": "13800138000", "email": "z@example.com",
            "department": "研发部",
        })
        resp = api_client.get(
            auth_url("/api/v1/auth/me/profile", pass_app_token), **bearer(token)
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["id"] is None
        assert data["avatar"] == "https://wx/a.png"
        for field in (
            "real_name", "gender", "birthday", "id_card", "nationality",
            "address", "zip_code", "emergency_contact", "emergency_phone",
            "job_title", "company", "employee_id", "hire_date", "work_email",
            "work_phone", "wechat", "qq", "weibo", "bio", "interests",
            "created_at", "updated_at", "username", "user_id",
        ):
            assert data[field] is None, field
        assert data["tags"] == []
        assert data["extra_data"] == {
            "provider": "wechat_work",
            "open_id": "oEXT",
            "identity_type": "external",
        }
        assert data["persisted"] is False
        assert data["transient"] is True
        assert data["nickname"] == "张三"
        assert data["phone"] == "13800138000"
        assert data["email"] == "z@example.com"
        assert data["department"] == "研发部"
        assert data["provider"] == "wechat_work"
        assert data["open_id"] == "oEXT"
        assert data["identity_type"] == "external"
        assert data["tenant_id"] == pass_app.tenant_id
        assert data["app_id"] == pass_app.id
        assert data["app_key"] == pass_app.app_key

    def test_auth_profile_transient_put_forbidden(self, api_client, pass_app, pass_app_token):
        token = transient_token(pass_app)
        resp = api_client.put(
            auth_url("/api/v1/auth/me/profile", pass_app_token),
            json.dumps({"real_name": "改名"}),
            content_type="application/json",
            **bearer(token),
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10106


# ==================== 开放接口 ====================


class TestOpenapiTransient:
    @pytest.fixture
    def open_app(self, app_with_all_perms):
        app_with_all_perms.unpersisted_user_policy = "pass_without_persist"
        app_with_all_perms.default_access_user_types = ["internal", "external"]
        app_with_all_perms.save()
        return app_with_all_perms

    def _token(self, open_app, **overrides):
        return transient_token(open_app, **overrides)

    def test_openapi_verify_token_normal(
        self, api_client, app_with_all_perms, app_headers, staff_user
    ):
        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
        })
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": token},
            content_type="application/json",
            **app_headers,
        )
        data = _json(resp)["data"]
        assert data["valid"] is True
        assert data["user_id"] == staff_user.id
        assert data["tenant_id"] == staff_user.tenant_id
        assert data["user_type"] == staff_user.user_type
        assert data["persisted"] is True
        assert data["transient"] is False

    def test_openapi_verify_token_transient(
        self, api_client, open_app, app_headers
    ):
        token = self._token(
            open_app, open_id="zhangsan", identity_type="internal",
            profile={
                "nickname": "张三", "avatar": "https://wx/a.png",
                "mobile": None, "email": None, "department": None,
            },
        )
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": token},
            content_type="application/json",
            **app_headers,
        )
        data = _json(resp)["data"]
        assert data["valid"] is True
        assert data["user_id"] is None
        assert data["tenant_id"] == open_app.tenant_id
        assert data["user_type"] == "external"
        assert data["persisted"] is False
        assert data["transient"] is True
        assert data["provider"] == "wechat_work"
        assert data["open_id"] == "zhangsan"
        assert data["identity_type"] == "internal"
        assert data["nickname"] == "张三"
        assert data["avatar"] == "https://wx/a.png"

    def test_openapi_verify_token_transient_default_fields(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app, profile={})
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": token},
            content_type="application/json",
            **app_headers,
        )
        data = _json(resp)["data"]
        assert data["valid"] is True
        assert data["nickname"] == "企业微信用户"
        assert data["avatar"] is None

    def _assert_invalid(self, api_client, token, app_headers):
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": token},
            content_type="application/json",
            **app_headers,
        )
        data = _json(resp)["data"]
        assert data == {
            "valid": False,
            "user_id": None,
            "tenant_id": None,
            "user_type": None,
            "persisted": None,
            "transient": None,
        }

    def test_openapi_verify_transient_cross_tenant(
        self, api_client, open_app, app_headers, tenant_b
    ):
        token = self._token(open_app, tenant_id=tenant_b.id)
        self._assert_invalid(api_client, token, app_headers)

    def test_openapi_verify_transient_cross_app(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app, app_id=open_app.id + 99999)
        self._assert_invalid(api_client, token, app_headers)

    def test_openapi_verify_transient_policy_changed(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app)
        open_app.unpersisted_user_policy = "auto_create"
        open_app.save()
        self._assert_invalid(api_client, token, app_headers)

    def test_openapi_verify_transient_external_removed(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app)
        open_app.default_access_user_types = ["internal"]
        open_app.save()
        self._assert_invalid(api_client, token, app_headers)

    def test_openapi_verify_transient_tenant_disabled(
        self, api_client, open_app, app_headers, tenant_default
    ):
        token = self._token(open_app)
        tenant_default.status = False
        tenant_default.save()
        self._assert_invalid(api_client, token, app_headers)

    def test_openapi_verify_transient_missing_claim(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app, app_id=None)
        self._assert_invalid(api_client, token, app_headers)

    def test_openapi_profile_transient_contract(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app, open_id="zhangsan", identity_type="internal")
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token}, **app_headers,
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["user_id"] is None
        assert data["username"] is None
        assert data["nickname"] == "外部用户"
        assert data["avatar"] == "https://wx.example.com/a.png"
        for field in (
            "real_name", "gender", "birthday", "id_card", "nationality",
            "address", "zip_code", "emergency_contact", "emergency_phone",
            "job_title", "company", "employee_id", "hire_date", "work_email",
            "work_phone", "wechat", "qq", "weibo", "bio", "interests",
        ):
            assert data[field] is None, field
        assert data["tags"] == []
        assert data["extra_data"] == {
            "provider": "wechat_work",
            "open_id": "zhangsan",
            "identity_type": "internal",
        }
        assert data["persisted"] is False
        assert data["transient"] is True
        assert data["provider"] == "wechat_work"
        assert data["open_id"] == "zhangsan"
        assert data["identity_type"] == "internal"
        assert data["tenant_id"] == open_app.tenant_id
        assert data["app_id"] == open_app.id

    def test_openapi_profile_transient_put_forbidden(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app)
        resp = api_client.put(
            "/api/v1/open/users/me/profile",
            {"access_token": token, "real_name": "改名"},
            content_type="application/json",
            **app_headers,
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10106

    def test_openapi_profile_transient_invalid_token(
        self, api_client, app_with_all_perms, app_headers
    ):
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": "bad.token.value"}, **app_headers,
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10002

    def test_openapi_profile_transient_cross_tenant(
        self, api_client, open_app, app_headers, tenant_b
    ):
        token = self._token(open_app, tenant_id=tenant_b.id)
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token}, **app_headers,
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10103

    def test_openapi_profile_transient_cross_app(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app, app_id=open_app.id + 99999)
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token}, **app_headers,
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10103

    def test_openapi_profile_transient_policy_changed(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app)
        open_app.unpersisted_user_policy = "auto_create"
        open_app.save()
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token}, **app_headers,
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10103

    def test_openapi_profile_transient_missing_claim(
        self, api_client, open_app, app_headers
    ):
        token = self._token(open_app, provider=None)
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token}, **app_headers,
        )
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10002


# ==================== 管理端应用编辑 ====================


class TestAdminWechatWorkConfig:
    def _put(self, api_client, headers, app, payload):
        body = {"name": app.name}
        body.update(payload)
        resp = api_client.put(
            f"/api/v1/admin/applications/{app.id}",
            json.dumps(body),
            content_type="application/json",
            **headers,
        )
        return resp, _json(resp)

    def test_get_app_detail_returns_wechat_work_fields(
        self, api_client, staff_auth_headers, ww_app
    ):
        resp = api_client.get(
            f"/api/v1/admin/applications/{ww_app.id}", **staff_auth_headers
        )
        data = _json(resp)["data"]
        assert data["wechat_work_corpid"] == CORPID
        assert data["wechat_work_agentid"] == AGENTID
        assert data["wechat_work_secret"] == "***"
        assert data["unpersisted_user_policy"] == "auto_create"
        assert WB_SECRET not in resp.content.decode("utf-8")

    def test_get_app_detail_secret_empty(self, api_client, staff_auth_headers, app):
        app.wechat_work_corpid = "ww1"
        app.save()
        resp = api_client.get(
            f"/api/v1/admin/applications/{app.id}", **staff_auth_headers
        )
        data = _json(resp)["data"]
        assert data["wechat_work_secret"] == ""
        assert data["unpersisted_user_policy"] == "auto_create"

    def test_update_wechat_work_fields(
        self, api_client, staff_auth_headers, ww_app
    ):
        resp, body = self._put(api_client, staff_auth_headers, ww_app, {
            "wechat_work_corpid": "ww_new",
            "wechat_work_agentid": "2000002",
            "wechat_work_secret": "new_secret_value",
            "unpersisted_user_policy": "pass_without_persist",
            "default_access_user_types": ["internal", "external"],
        })
        assert resp.status_code == 200
        assert body["code"] == 0
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_corpid == "ww_new"
        assert ww_app.wechat_work_agentid == "2000002"
        assert ww_app.wechat_work_secret == "new_secret_value"
        assert ww_app.unpersisted_user_policy == "pass_without_persist"
        assert body["data"]["wechat_work_corpid"] == "ww_new"
        assert body["data"]["wechat_work_secret"] == "***"

    @pytest.mark.parametrize("secret_value", ["", "***"])
    def test_update_secret_placeholder_keeps_original(
        self, api_client, staff_auth_headers, ww_app, secret_value
    ):
        resp, body = self._put(api_client, staff_auth_headers, ww_app, {
            "wechat_work_corpid": "ww_2",
            "wechat_work_agentid": "3000003",
            "wechat_work_secret": secret_value,
        })
        assert resp.status_code == 200
        assert body["code"] == 0
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_corpid == "ww_2"
        assert ww_app.wechat_work_agentid == "3000003"
        assert ww_app.wechat_work_secret == WB_SECRET

    def test_update_corpid_agentid_can_clear(self, api_client, staff_auth_headers, ww_app):
        resp, body = self._put(api_client, staff_auth_headers, ww_app, {
            "wechat_work_corpid": "",
            "wechat_work_agentid": "",
        })
        assert resp.status_code == 200
        ww_app.refresh_from_db()
        # 空 CorpID / AgentId 规范化为 NULL，配合普通唯一约束允许多个应用未配置
        assert ww_app.wechat_work_corpid is None
        assert ww_app.wechat_work_agentid is None

    @pytest.mark.parametrize("value", ["invalid", None, ""])
    def test_update_invalid_policy(
        self, api_client, staff_auth_headers, ww_app, value
    ):
        resp, body = self._put(api_client, staff_auth_headers, ww_app, {
            "unpersisted_user_policy": value,
        })
        assert resp.status_code == 400
        assert body["code"] == -10602

    def test_update_policy_pass_without_external(
        self, api_client, staff_auth_headers, ww_app
    ):
        resp, body = self._put(api_client, staff_auth_headers, ww_app, {
            "unpersisted_user_policy": "pass_without_persist",
            "default_access_user_types": ["internal"],
        })
        assert resp.status_code == 400
        assert body["code"] == -10602
        assert body["message"] == "开启登录放行不落库前请先开放外部用户"
        ww_app.refresh_from_db()
        assert ww_app.unpersisted_user_policy == "auto_create"

    def test_update_remove_external_with_existing_pass_policy(
        self, api_client, staff_auth_headers, pass_app
    ):
        resp, body = self._put(api_client, staff_auth_headers, pass_app, {
            "default_access_user_types": ["internal"],
        })
        assert resp.status_code == 400
        assert body["code"] == -10602
        pass_app.refresh_from_db()
        assert pass_app.default_access_user_types == ["internal", "external"]

    def test_update_audit_masks_secrets(
        self, api_client, staff_auth_headers, ww_app, tenant_default
    ):
        resp, _ = self._put(api_client, staff_auth_headers, ww_app, {
            "wechat_mp_app_secret": "mp_plain_secret",
            "wechat_mp_app_id": "wx_mp",
            "wechat_web_app_secret": "web_plain_secret",
            "wechat_web_app_id": "wx_web",
            "wechat_work_secret": "ww_plain_secret",
        })
        assert resp.status_code == 200
        log = AuditLog.objects.filter(
            tenant=tenant_default, action="admin.app.update"
        ).order_by("-id").first()
        assert log is not None
        detail = log.detail
        assert detail["wechat_work_secret"] == "***"
        assert detail["wechat_mp_app_secret"] == "***"
        assert detail["wechat_web_app_secret"] == "***"
        serialized = json.dumps(detail)
        assert "mp_plain_secret" not in serialized
        assert "web_plain_secret" not in serialized
        assert "ww_plain_secret" not in serialized
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_secret == "ww_plain_secret"

    def test_app_list_does_not_leak_secret(
        self, api_client, staff_auth_headers, ww_app
    ):
        resp = api_client.get("/api/v1/admin/applications", **staff_auth_headers)
        assert resp.status_code == 200
        assert WB_SECRET not in resp.content.decode("utf-8")
        items = _json(resp)["data"]["apps"]
        item = [x for x in items if x["id"] == ww_app.id][0]
        assert item["wechat_work_secret"] == "***"
        assert item["unpersisted_user_policy"] == "auto_create"


# ==================== must_change_password ====================


class TestWechatWorkMustChangePassword:
    def test_hosted_callback_new_account_user_not_require_change(
        self, api_client, ww_app, monkeypatch
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        _, params = pending_new_account(api_client, token)
        assert params["created_new_user"] == ["true"]
        assert params["must_change_password"] == ["false"]

    def test_hosted_callback_false_after_password_changed(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        token = callback_choice_token(resp)
        pending_new_account(api_client, token)
        User.objects.filter(
            tenant=tenant_default, username="zhangsan"
        ).update(must_change_password=False)

        # 已完成绑定后再次企微登录直接签发令牌，不再进入账号选择
        _, _, state2 = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state2, code="CODE")
        assert resp.status_code == 302
        _, params = location_params(resp)
        assert params["persisted"] == ["true"]
        assert params["created_new_user"] == ["false"]
        assert params["must_change_password"] == ["false"]

    def test_hosted_callback_existing_user_false(
        self, api_client, ww_app, monkeypatch, tenant_default
    ):
        User.objects.create_user(
            tenant=tenant_default, username="zhangsan", password="test1234",
            user_type="internal",
        )
        patch_wechat(monkeypatch, userinfo={"errcode": 0, "userid": "zhangsan"})
        _, _, state = authorize_and_state(api_client, ww_app)
        resp = callback(api_client, state, code="CODE")
        assert resp.status_code == 302
        token = callback_choice_token(resp)
        _, params = pending_login_existing(api_client, token, "zhangsan")
        assert params["created_new_user"] == ["false"]
        assert params["must_change_password"] == ["false"]

    def test_hosted_callback_transient_false(self, api_client, pass_app, monkeypatch):
        params = transient_login_params(api_client, pass_app, monkeypatch)
        assert params["persisted"] == ["false"]
        assert params["must_change_password"] == ["false"]
