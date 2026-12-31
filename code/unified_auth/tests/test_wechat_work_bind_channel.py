import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.test import Client
from django.utils import timezone

from apps.accounts import wechat_work_utils as wtu
from apps.accounts.models import SocialAccount, User, WeChatWorkBindTicket, WeChatWorkAuthState
from apps.applications.models import Application
from common.utils import create_access_token

CORPID = "ww1234567890"
AGENTID = "1000002"
WB_SECRET = "ww_secret_abc"
REDIRECT_URI = "https://app.example.com/wework/callback"
TICKETS_PATH = "/api/v1/wework/self_hosted/bind_tickets"
BIND_PAGE_PATH = "/wework/bind"
BIND_START_PATH = "/wework/bind/start"
BIND_CALLBACK_PATH = "/wework/bind/callback"
BIND_COOKIE = "uais_wework_bind"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="托管绑定应用",
        app_key="bindkey001",
        app_secret="bind_app_secret",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WB_SECRET,
        unpersisted_user_policy="auto_create",
    )


def _make_headers(app, path, raw_body):
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(8)
    body_hash = hashlib.sha256(raw_body).hexdigest()
    source = "\n".join(["POST", path, app.app_key, timestamp, nonce, body_hash])
    signature = hmac.new(
        app.app_secret.encode("utf-8"), source.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "content_type": "application/json",
        "HTTP_X_APP_KEY": app.app_key,
        "HTTP_X_TIMESTAMP": timestamp,
        "HTTP_X_NONCE": nonce,
        "HTTP_X_SIGNATURE": signature,
    }


def _post_signed(client, app, path, payload, token=None):
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _make_headers(app, path, raw_body)
    content_type = headers.pop("content_type")
    if token:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return client.post(path, data=raw_body, content_type=content_type, **headers)


def _user_token(user, app=None):
    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }
    if app is not None:
        claims.update({"app_id": app.id, "app_key": app.app_key})
    return create_access_token(claims)


def _create_ticket(client, app, user, **payload_overrides):
    payload = {"redirect_uri": REDIRECT_URI}
    payload.update(payload_overrides)
    resp = _post_signed(client, app, TICKETS_PATH, payload, _user_token(user, app))
    body = _json(resp)
    assert resp.status_code == 200, body
    return body["data"]


def _open_bind_session(client, app, user, **payload_overrides):
    data = _create_ticket(client, app, user, **payload_overrides)
    parsed = urlparse(data["bind_url"])
    resp = client.get(f"{parsed.path}?{parsed.query}")
    assert resp.status_code == 302, resp.content
    assert resp["Location"] == BIND_PAGE_PATH
    return client.get(BIND_PAGE_PATH)


def _verify_with_password(client, user, password="test1234"):
    resp = client.post("/wework/bind/verify/password", {"password": password})
    assert resp.status_code == 302
    assert resp["Location"] == BIND_PAGE_PATH


def _start_bind(client):
    resp = client.post(BIND_START_PATH)
    assert resp.status_code == 302
    parsed = urlparse(resp["Location"])
    state = parse_qs(parsed.query).get("state", [""])[0]
    return resp, state


class FakeWeChat:
    def __init__(self, userinfo=None):
        self.userinfo = userinfo or {"errcode": 0, "userid": "zhangsan"}
        self.calls = []

    @staticmethod
    def _resp(payload):
        class Resp:
            def json(self):
                return payload

        return Resp()

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, params))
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
        self.calls.append(("POST", url, json))
        return self._resp({"errcode": 0})


def _patch_wechat(monkeypatch, userinfo=None):
    fake = FakeWeChat(userinfo=userinfo)
    monkeypatch.setattr(wtu.requests, "get", fake.get)
    monkeypatch.setattr(wtu.requests, "post", fake.post)
    return fake


# ==================== 票据签发接口 ====================


class TestBindTicketIssue:
    def test_issue_ticket_returns_bind_url_and_stores_hash(self, api_client, ww_app, normal_user):
        data = _create_ticket(api_client, ww_app, normal_user, state="client-abc")
        assert data["expires_in"] == 900
        assert data["scene"] == "qr"
        assert "/wework/bind?ticket=ww_bind_" in data["bind_url"]

        ticket = WeChatWorkBindTicket.objects.get()
        raw_ticket = parse_qs(urlparse(data["bind_url"]).query)["ticket"][0]
        assert ticket.ticket_hash == hashlib.sha256(raw_ticket.encode()).hexdigest()
        assert ticket.ticket_hash != raw_ticket
        assert ticket.user_id == normal_user.id
        assert ticket.app_id == ww_app.id
        assert ticket.tenant_id == ww_app.tenant_id
        assert ticket.client_state == "client-abc"
        assert ticket.redirect_uri == REDIRECT_URI

    def test_issue_ticket_requires_bearer_token(self, api_client, ww_app, normal_user):
        resp = _post_signed(api_client, ww_app, TICKETS_PATH, {"redirect_uri": REDIRECT_URI})
        assert resp.status_code == 401
        assert _json(resp)["code"] == -10002

    def test_issue_ticket_redirect_uri_must_be_whitelisted(self, api_client, ww_app, normal_user):
        resp = _post_signed(
            api_client,
            ww_app,
            TICKETS_PATH,
            {"redirect_uri": "https://evil.example.com/cb"},
            _user_token(normal_user, ww_app),
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602
        assert "白名单" in _json(resp)["message"]

    def test_issue_ticket_rejects_unconfigured_wechat_app(
        self, api_client, ww_app, normal_user
    ):
        ww_app.wechat_work_secret = ""
        ww_app.save(update_fields=["wechat_work_secret"])
        resp = _post_signed(
            api_client,
            ww_app,
            TICKETS_PATH,
            {"redirect_uri": REDIRECT_URI},
            _user_token(normal_user, ww_app),
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10801

    def test_issue_ticket_oauth_scene_defaults_scope(self, api_client, ww_app, normal_user):
        data = _create_ticket(api_client, ww_app, normal_user, scene="oauth")
        ticket = WeChatWorkBindTicket.objects.get()
        assert data["scene"] == "oauth"
        assert ticket.scope == "snsapi_base"

    def test_issue_ticket_rejects_invalid_scene(self, api_client, ww_app, normal_user):
        resp = _post_signed(
            api_client,
            ww_app,
            TICKETS_PATH,
            {"redirect_uri": REDIRECT_URI, "scene": "popup"},
            _user_token(normal_user, ww_app),
        )
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_issue_ticket_rejects_cross_tenant_token(
        self, api_client, ww_app, user_b
    ):
        resp = _post_signed(
            api_client,
            ww_app,
            TICKETS_PATH,
            {"redirect_uri": REDIRECT_URI},
            _user_token(user_b, ww_app),
        )
        assert resp.status_code == 403
        assert _json(resp)["code"] == -10103


# ==================== 绑定页入口与会话 ====================


class TestBindPageSession:
    def test_ticket_exchange_sets_httponly_cookie_and_clean_url(
        self, api_client, ww_app, normal_user
    ):
        data = _create_ticket(api_client, ww_app, normal_user)
        parsed = urlparse(data["bind_url"])
        resp = api_client.get(f"{parsed.path}?{parsed.query}")
        assert resp.status_code == 302
        assert resp["Location"] == BIND_PAGE_PATH
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "no-referrer"
        cookie = resp.cookies[BIND_COOKIE]
        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.ticket_used_at is not None
        assert ticket.session_hash
        assert ticket.session_hash != cookie.value

    def test_bind_page_renders_verify_form_and_hides_raw_phone(
        self, api_client, ww_app, normal_user
    ):
        normal_user.phone = "13800138000"
        normal_user.save(update_fields=["phone"])
        resp = _open_bind_session(api_client, ww_app, normal_user)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定企业微信" in html
        assert "托管绑定应用" in html
        assert "密码验证" in html
        assert "138****8000" in html
        assert "13800138000" not in html
        assert "Content-Security-Policy" in resp
        # 确认页表单提交后 302 跳企业微信授权，form-action 必须放行企业微信域名
        assert "form-action 'self' https://*.weixin.qq.com" in resp["Content-Security-Policy"]
        assert 'name="csrfmiddlewaretoken"' in html

    def test_ticket_replay_rejected_from_other_client(
        self, api_client, ww_app, normal_user
    ):
        data = _create_ticket(api_client, ww_app, normal_user)
        parsed = urlparse(data["bind_url"])
        url = f"{parsed.path}?{parsed.query}"
        assert api_client.get(url).status_code == 302

        other = Client()
        replay = other.get(url)
        assert replay.status_code == 400
        assert "绑定链接已使用" in replay.content.decode("utf-8")

    def test_invalid_or_expired_ticket_rejected(self, api_client, ww_app, normal_user):
        resp = api_client.get(f"{BIND_PAGE_PATH}?ticket=ww_bind_invalid")
        assert resp.status_code == 400
        assert "绑定链接无效或已过期" in resp.content.decode("utf-8")

        data = _create_ticket(api_client, ww_app, normal_user)
        WeChatWorkBindTicket.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        parsed = urlparse(data["bind_url"])
        resp = api_client.get(f"{parsed.path}?{parsed.query}")
        assert resp.status_code == 400
        assert "绑定链接无效或已过期" in resp.content.decode("utf-8")

    def test_bind_page_without_session_rejected(self, api_client):
        resp = api_client.get(BIND_PAGE_PATH)
        assert resp.status_code == 400
        assert "绑定会话无效或已过期" in resp.content.decode("utf-8")

    def test_expired_session_rejected(self, api_client, ww_app, normal_user):
        _open_bind_session(api_client, ww_app, normal_user)
        WeChatWorkBindTicket.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        resp = api_client.get(BIND_PAGE_PATH)
        assert resp.status_code == 400

    def test_entry_disabled_user_shows_specific_message(
        self, api_client, ww_app, normal_user
    ):
        data = _create_ticket(api_client, ww_app, normal_user)
        normal_user.status = 0
        normal_user.save(update_fields=["status"])
        parsed = urlparse(data["bind_url"])
        resp = api_client.get(f"{parsed.path}?{parsed.query}")
        assert resp.status_code == 403
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "绑定账号已被禁用" in html


# ==================== 二次验证 ====================


class TestBindSecondaryVerification:
    def test_password_required_before_bind_start(self, api_client, ww_app, normal_user):
        _open_bind_session(api_client, ww_app, normal_user)
        # 未验证直接请求发起授权，只能回到绑定页，不会签发企业微信 state
        resp = api_client.post(BIND_START_PATH)
        assert resp.status_code == 302
        assert resp["Location"] == BIND_PAGE_PATH
        assert WeChatWorkAuthState.objects.count() == 0

    def test_password_verify_success_then_confirm_page(
        self, api_client, ww_app, normal_user
    ):
        _open_bind_session(api_client, ww_app, normal_user)
        resp = api_client.post("/wework/bind/verify/password", {"password": "wrong-pass"})
        assert resp.status_code == 400
        assert "密码错误" in resp.content.decode("utf-8")

        _verify_with_password(api_client, normal_user)
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.verified_at is not None
        assert ticket.verification_method == "password"

        page = api_client.get(BIND_PAGE_PATH)
        html = page.content.decode("utf-8")
        assert "前往企业微信授权绑定" in html
        assert "密码验证" not in html

    def test_verify_password_disabled_user_shows_specific_message(
        self, api_client, ww_app, normal_user
    ):
        _open_bind_session(api_client, ww_app, normal_user)
        normal_user.status = 0
        normal_user.save(update_fields=["status"])
        resp = api_client.post("/wework/bind/verify/password", {"password": "test1234"})
        assert resp.status_code == 403
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "绑定账号已被禁用" in html

    def test_password_attempt_limit(self, api_client, ww_app, normal_user):
        _open_bind_session(api_client, ww_app, normal_user)
        for _ in range(5):
            resp = api_client.post("/wework/bind/verify/password", {"password": "bad"})
        assert resp.status_code == 429
        assert "验证失败次数过多" in resp.content.decode("utf-8")
        resp = api_client.post("/wework/bind/verify/password", {"password": "test1234"})
        assert resp.status_code == 429
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.verified_at is None

    def test_no_password_and_no_sms_degrades_to_skip(
        self, api_client, ww_app, normal_user
    ):
        normal_user.set_unusable_password()
        normal_user.save(update_fields=["password"])
        resp = _open_bind_session(api_client, ww_app, normal_user)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "前往企业微信授权绑定" in html
        assert "降级" in html
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.verification_method == "degraded"
        assert ticket.verified_at is not None

    def test_no_sms_config_keeps_password_verification(
        self, api_client, ww_app, normal_user
    ):
        normal_user.phone = "13800138000"
        normal_user.save(update_fields=["phone"])
        # 测试环境 SMS_PROVIDER=mock 且租户未配置短信渠道 → 短信不可用，仍需密码
        resp = _open_bind_session(api_client, ww_app, normal_user)
        html = resp.content.decode("utf-8")
        assert "密码验证" in html
        assert "短信验证" not in html
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.verified_at is None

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

    def test_sms_send_disabled_user_returns_specific_message(
        self, api_client, ww_app, normal_user, sms_ready
    ):
        _open_bind_session(api_client, ww_app, normal_user)
        normal_user.status = 0
        normal_user.save(update_fields=["status"])
        resp = api_client.post("/wework/bind/sms/send")
        assert resp.status_code == 403
        body = _json(resp)
        assert "绑定账号已被禁用" in body["message"]

    def test_sms_verify_flow(self, api_client, ww_app, normal_user, sms_ready):
        resp = _open_bind_session(api_client, ww_app, normal_user)
        html = resp.content.decode("utf-8")
        assert "短信验证" in html

        send = api_client.post("/wework/bind/sms/send")
        assert send.status_code == 200
        assert _json(send)["code"] == 0
        code = sms_ready["code"]
        assert len(code) == 6

        wrong = "000000" if code != "000000" else "111111"
        bad = api_client.post("/wework/bind/verify/sms", {"code": wrong})
        assert bad.status_code == 400
        assert "验证码错误" in bad.content.decode("utf-8")

        ok = api_client.post("/wework/bind/verify/sms", {"code": code})
        assert ok.status_code == 302
        assert ok["Location"] == BIND_PAGE_PATH
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.verification_method == "sms"
        assert ticket.verified_at is not None

    def test_sms_send_rejected_when_not_configured(
        self, api_client, ww_app, normal_user
    ):
        normal_user.phone = "13800138000"
        normal_user.save(update_fields=["phone"])
        _open_bind_session(api_client, ww_app, normal_user)
        resp = api_client.post("/wework/bind/sms/send")
        assert resp.status_code == 400
        assert _json(resp)["code"] == -10602

    def test_sms_verify_rejects_expired_code(
        self, api_client, ww_app, normal_user, sms_ready, settings
    ):
        settings.SMS_PHONE_DAILY_LIMIT = 100
        _open_bind_session(api_client, ww_app, normal_user)
        assert api_client.post("/wework/bind/sms/send").status_code == 200
        from django.core.cache import cache

        ticket = WeChatWorkBindTicket.objects.get()
        cache.delete(f"wework:bind:sms:{ticket.id}")
        resp = api_client.post("/wework/bind/verify/sms", {"code": "123456"})
        assert resp.status_code == 400
        assert "验证码已失效" in resp.content.decode("utf-8")


# ==================== 发起授权与回调绑定 ====================


class TestBindStartAndCallback:
    def _ready_client(self, api_client, ww_app, normal_user, **payload_overrides):
        _open_bind_session(api_client, ww_app, normal_user, **payload_overrides)
        _verify_with_password(api_client, normal_user)
        return api_client

    def test_bind_start_redirects_to_wecom_with_bind_state(
        self, api_client, ww_app, normal_user
    ):
        self._ready_client(api_client, ww_app, normal_user)
        resp, state = _start_bind(api_client)
        location = resp["Location"]
        assert location.startswith("https://login.work.weixin.qq.com/wwlogin/sso/login?")
        query = parse_qs(urlparse(location).query)
        assert query["appid"] == [CORPID]
        assert query["agentid"] == [AGENTID]
        assert query["state"] == [state]
        assert query["redirect_uri"] == [f"http://testserver{BIND_CALLBACK_PATH}"]

        state_record = WeChatWorkAuthState.objects.get(state=state)
        assert state_record.mode == "self_hosted_bind_qr"
        assert state_record.bind_user_id == normal_user.id
        assert state_record.redirect_uri == REDIRECT_URI
        assert state_record.app_key == ww_app.app_key
        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.auth_state == state

    def test_bind_start_oauth_scene_uses_oauth_url(
        self, api_client, ww_app, normal_user
    ):
        self._ready_client(api_client, ww_app, normal_user, scene="oauth")
        resp, state = _start_bind(api_client)
        assert resp["Location"].startswith("https://open.weixin.qq.com/connect/oauth2/authorize?")
        state_record = WeChatWorkAuthState.objects.get(state=state)
        assert state_record.mode == "self_hosted_bind_oauth"

    def test_callback_success_binds_identity_and_redirects_with_result(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(monkeypatch)
        self._ready_client(
            api_client, ww_app, normal_user, state="client-state-1"
        )
        _resp, state = _start_bind(api_client)
        users_before = User.objects.count()

        resp = api_client.get(
            f"{BIND_CALLBACK_PATH}?code=auth-code-1&state={state}"
        )
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定成功" in html
        assert "即将跳转回应用" in html
        assert REDIRECT_URI in html
        assert "wework_bind=success" in html
        assert "already_bound=false" in html
        assert "state=client-state-1" in html
        assert "access_token" not in html
        assert "refresh_token" not in html
        assert resp["Cache-Control"] == "no-store"
        assert BIND_COOKIE not in resp.cookies or resp.cookies[BIND_COOKIE].value == ""

        social = SocialAccount.objects.get(provider="wechat_work")
        assert social.open_id == f"{CORPID}:zhangsan"
        assert social.user_id == normal_user.id
        assert social.tenant_id == ww_app.tenant_id
        assert social.identity_type == "internal"
        assert User.objects.count() == users_before

        ticket = WeChatWorkBindTicket.objects.get()
        assert ticket.completed_at is not None
        assert ticket.result_status == "success"

    def test_callback_already_bound_same_user_is_idempotent(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(monkeypatch)
        SocialAccount.objects.create(
            tenant=ww_app.tenant,
            user=normal_user,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        self._ready_client(api_client, ww_app, normal_user)
        _resp, state = _start_bind(api_client)
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定成功" in html
        assert "无需重复绑定" in html
        assert "wework_bind=success" in html
        assert "already_bound=true" in html
        assert SocialAccount.objects.filter(provider="wechat_work").count() == 1
        assert WeChatWorkBindTicket.objects.get().result_status == "already_bound"

    def test_callback_identity_bound_to_other_user_returns_error(
        self, api_client, ww_app, normal_user, user_b, monkeypatch
    ):
        _patch_wechat(monkeypatch)
        SocialAccount.objects.create(
            tenant=ww_app.tenant,
            user=user_b,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
            identity_type="internal",
        )
        self._ready_client(api_client, ww_app, normal_user)
        _resp, state = _start_bind(api_client)
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "已绑定其他账号" in html
        assert SocialAccount.objects.filter(user=user_b).count() == 1
        assert WeChatWorkBindTicket.objects.get().result_status == "error"

    def test_callback_wechat_api_error_returns_errcode_detail(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(
            monkeypatch,
            userinfo={"errcode": 50001, "errmsg": "server error"},
        )
        self._ready_client(api_client, ww_app, normal_user)
        _resp, state = _start_bind(api_client)
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "企业微信" in html
        assert WeChatWorkBindTicket.objects.get().result_status == "error"

    def test_callback_user_cancelled_returns_error_with_state(
        self, api_client, ww_app, normal_user
    ):
        self._ready_client(api_client, ww_app, normal_user, state="s-keep")
        _resp, state = _start_bind(api_client)
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?error=access_denied&state={state}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "用户取消授权或授权失败" in html
        assert WeChatWorkBindTicket.objects.get().result_status == "cancelled"

    def test_callback_invalid_state_renders_error_page(self, api_client):
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state=unknown")
        assert resp.status_code == 400
        assert "授权回调无效或已过期" in resp.content.decode("utf-8")

    def test_callback_replay_after_completion_rejected(
        self, api_client, ww_app, normal_user, monkeypatch
    ):
        _patch_wechat(monkeypatch)
        self._ready_client(api_client, ww_app, normal_user)
        _resp, state = _start_bind(api_client)
        first = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert first.status_code == 200
        assert "绑定成功" in first.content.decode("utf-8")
        assert "即将跳转回应用" in first.content.decode("utf-8")
        second = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert second.status_code == 400
        assert "该绑定请求已完成" in second.content.decode("utf-8")

    def test_callback_expired_ticket_redirects_with_error(
        self, api_client, ww_app, normal_user
    ):
        self._ready_client(api_client, ww_app, normal_user)
        _resp, state = _start_bind(api_client)
        WeChatWorkBindTicket.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "绑定请求已过期" in html
        assert WeChatWorkBindTicket.objects.get().result_status == "expired"

    def test_callback_rejects_disabled_user(self, api_client, ww_app, normal_user):
        self._ready_client(api_client, ww_app, normal_user)
        _resp, state = _start_bind(api_client)
        normal_user.status = 0
        normal_user.save(update_fields=["status"])
        resp = api_client.get(f"{BIND_CALLBACK_PATH}?code=code&state={state}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "绑定未完成" in html
        assert "绑定账号已被禁用" in html
        assert WeChatWorkBindTicket.objects.get().result_status == "error"
