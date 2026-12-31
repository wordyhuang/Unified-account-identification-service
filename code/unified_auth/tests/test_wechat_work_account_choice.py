"""企业微信与账号绑定流程：账号选择、密码登录引导、强制绑定与配置开关。"""
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.accounts.models import (
    SocialAccount,
    User,
    WeChatWorkBindTicket,
    WeChatWorkPendingLogin,
)
from apps.accounts.wechat_work_service import create_pending_wechat_login
from apps.applications.models import Application
from apps.audit.models import AuditLog
from common.errors import ErrorCode
from common.utils import create_access_token, decode_access_token

CORPID = "ww_choice_corp"
AGENTID = "1000099"
WB_SECRET = "choice_ww_secret"
REDIRECT_URI = "https://app.example.com/callback"
PUBLIC_PENDING = "/api/v1/public/wecom-login"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="企微账号选择应用",
        app_key="choicekey001",
        app_secret="choice_app_secret",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WB_SECRET,
    )


@pytest.fixture
def ww_app_token(ww_app):
    return create_access_token({
        "app_id": ww_app.id,
        "app_key": ww_app.app_key,
        "tenant_id": ww_app.tenant_id,
        "token_type": "app",
    })


def _make_pending(
    app,
    tenant,
    identity_value="zhangsan",
    identity_type="internal",
    detail=None,
    mobile="13800138000",
    redirect_uri=REDIRECT_URI,
    client_state="st-1",
    login_mode="self_hosted_qr",
    flow="hosted",
    browser_token=None,
):
    if detail is None:
        detail = {"name": "张三", "mobile": mobile, "corp_name": "测试企业"}
    return create_pending_wechat_login(
        app,
        tenant,
        identity_type,
        identity_value,
        CORPID,
        detail,
        mobile,
        "snsapi_base",
        login_mode,
        redirect_uri,
        client_state,
        flow,
        browser_token=browser_token,
    )


def _redirect_query(redirect_url):
    parsed = urlparse(redirect_url)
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


class TestPendingLoginChoice:
    def test_choice_page_and_info_preview(self, api_client, ww_app, tenant_default):
        _, token = _make_pending(ww_app, tenant_default)
        page = api_client.get(f"/wecom-login/choice?token={token}")
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "我有账号" in html
        assert "我没有账号" in html
        assert page["Cache-Control"] == "no-store"

        resp = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"
        data = _json(resp)["data"]
        assert data["app_name"] == ww_app.name
        assert data["tenant_name"] == tenant_default.name
        assert data["suggested_username"] == "zhangsan"
        assert data["wechat_work_force_bind"] is False
        assert data["wechat_work_identity"]["name"] == "张三"
        assert data["wechat_work_identity"]["corpid"] == CORPID
        assert data["wechat_work_identity"]["corp_name"] == "测试企业"
        assert 0 < data["expires_in"] <= 600
        assert "待绑定的企业微信身份" in html
        assert "confirmBind" in html
        assert "当前企业微信身份尚未绑定账号" in html
        assert "identity.name" in html
        assert "identity.corp_name" in html
        assert "identity.department" not in html
        assert "identity.corpid" not in html
        assert 'class="choice primary"' not in html
        assert 'id="choiceView"' in html
        assert ww_app.name not in html
        assert tenant_default.name not in html

    def test_choice_preview_does_not_fallback_to_identity_id(
        self, api_client, ww_app, tenant_default
    ):
        _, token = _make_pending(
            ww_app, tenant_default, detail={"corp_name": "测试企业"}
        )
        resp = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert resp.status_code == 200
        identity = _json(resp)["data"]["wechat_work_identity"]
        assert identity["name"] == ""

    def test_bind_requires_explicit_confirmation(self, api_client, ww_app, tenant_default, normal_user):
        _, token = _make_pending(ww_app, tenant_default)
        missing = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234"},
            content_type="application/json",
        )
        assert missing.status_code == 400
        body = _json(missing)
        assert body["code"] == ErrorCode.PARAM_INVALID
        assert "请先确认" in body["message"]
        assert SocialAccount.objects.count() == 0
        assert WeChatWorkPendingLogin.objects.get().used_at is None

        missing_new = api_client.post(
            f"{PUBLIC_PENDING}/{token}/new-account",
            {"password": "NewPass1234", "confirm_password": "NewPass1234"},
            content_type="application/json",
        )
        assert missing_new.status_code == 400
        assert "请先确认" in _json(missing_new)["message"]
        assert User.objects.filter(tenant=tenant_default).count() == 1

        ok = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert ok.status_code == 200
        assert SocialAccount.objects.filter(
            user=normal_user, open_id=f"{CORPID}:zhangsan"
        ).exists()

    def test_browser_bound_pending_requires_matching_cookie(
        self, api_client, ww_app, tenant_default, normal_user
    ):
        _, token = _make_pending(ww_app, tenant_default, browser_token="browser-secret-1")
        missing_cookie = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert missing_cookie.status_code == 403
        assert "同一浏览器" in _json(missing_cookie)["message"]
        cross_browser = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert cross_browser.status_code == 403
        assert SocialAccount.objects.count() == 0
        assert WeChatWorkPendingLogin.objects.get().used_at is None

        api_client.cookies["uais_wecom_pending"] = "wrong-secret"
        wrong = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert wrong.status_code == 403

        api_client.cookies["uais_wecom_pending"] = "browser-secret-1"
        info = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert info.status_code == 200
        ok = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert ok.status_code == 200
        assert ok.cookies["uais_wecom_pending"].value == ""
        assert SocialAccount.objects.filter(
            user=normal_user, open_id=f"{CORPID}:zhangsan"
        ).exists()

    def test_existing_account_password_login_binds(self, api_client, ww_app, tenant_default, normal_user):
        _, token = _make_pending(ww_app, tenant_default)
        wrong = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "bad-password", "confirm_bind": True},
            content_type="application/json",
        )
        assert wrong.status_code == 400
        wrong_body = _json(wrong)
        assert wrong_body["code"] == ErrorCode.PARAM_INVALID
        assert "账号或密码错误" in wrong_body["message"]
        assert SocialAccount.objects.count() == 0
        # 密码错误不消耗凭证
        assert WeChatWorkPendingLogin.objects.get().used_at is None

        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"
        data = _json(resp)["data"]
        assert data["user"]["id"] == normal_user.id
        params = _redirect_query(data["redirect_url"])
        assert params["persisted"] == ["true"]
        assert params["created_new_user"] == ["false"]
        assert params["state"] == ["st-1"]
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == normal_user.id
        assert access["app_id"] == ww_app.id
        assert access["login_mode"] == "self_hosted_qr"

        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:zhangsan"
        )
        assert social.user_id == normal_user.id
        assert social.tenant_id == tenant_default.id
        assert WeChatWorkPendingLogin.objects.get().used_at is not None

        # 临时凭证一次性使用
        again = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert again.status_code == 400

    def test_new_account_sets_password_and_binds(self, api_client, ww_app, tenant_default):
        _, token = _make_pending(ww_app, tenant_default, identity_value="newbie")
        mismatch = api_client.post(
            f"{PUBLIC_PENDING}/{token}/new-account",
            {"password": "NewPass1234", "confirm_password": "OtherPass1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert mismatch.status_code == 400
        assert "不一致" in _json(mismatch)["message"]

        weak = api_client.post(
            f"{PUBLIC_PENDING}/{token}/new-account",
            {"password": "123", "confirm_password": "123", "confirm_bind": True},
            content_type="application/json",
        )
        assert weak.status_code == 400
        assert _json(weak)["code"] == ErrorCode.PARAM_INVALID
        assert User.objects.filter(tenant=tenant_default).count() == 0

        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/new-account",
            {"password": "NewPass1234", "confirm_password": "NewPass1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["user"]["username"] == "newbie"
        user = User.objects.get(id=data["user"]["id"])
        assert user.tenant_id == tenant_default.id
        assert user.check_password("NewPass1234")
        assert user.must_change_password is False
        assert user.user_type == "internal"
        assert user.nickname == "张三"
        assert user.phone == "13800138000"

        params = _redirect_query(data["redirect_url"])
        assert params["created_new_user"] == ["true"]
        assert params["must_change_password"] == ["false"]
        assert params["persisted"] == ["true"]
        access = decode_access_token(params["access_token"][0])
        assert access["user_id"] == user.id

        social = SocialAccount.objects.get(
            provider="wechat_work", open_id=f"{CORPID}:newbie"
        )
        assert social.user_id == user.id
        assert AuditLog.objects.filter(
            tenant=tenant_default, action="wechat_work.bind"
        ).exists()
        assert AuditLog.objects.filter(
            tenant=tenant_default, action="wechat_work.login"
        ).exists()

    def test_suggested_username_avoids_conflict(self, api_client, ww_app, tenant_default, normal_user):
        _, token = _make_pending(
            ww_app, tenant_default, identity_value=normal_user.username
        )
        info = api_client.get(f"{PUBLIC_PENDING}/{token}")
        suggested = _json(info)["data"]["suggested_username"]
        assert suggested != normal_user.username
        assert suggested.startswith(normal_user.username)
        assert len(suggested) <= 64

    def test_new_account_conflict_rejects_and_releases_token(
        self, api_client, ww_app, tenant_default, normal_user, user_b
    ):
        SocialAccount.objects.create(
            user=normal_user,
            tenant=tenant_default,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        )
        _, token = _make_pending(ww_app, tenant_default)
        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/new-account",
            {"password": "NewPass1234", "confirm_password": "NewPass1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 409
        body = _json(resp)
        assert body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert "请联系管理员解绑" in body["message"]
        assert "CorpID" not in body["message"]
        assert User.objects.filter(tenant=tenant_default).count() == 1
        assert WeChatWorkPendingLogin.objects.get().used_at is None

    def test_existing_account_conflict_rejects_and_releases_token(
        self, api_client, ww_app, tenant_default, normal_user
    ):
        SocialAccount.objects.create(
            user=normal_user,
            tenant=tenant_default,
            provider="wechat_work",
            open_id=f"{CORPID}:other_identity",
        )
        _, token = _make_pending(ww_app, tenant_default)
        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 409
        body = _json(resp)
        assert body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert "该账号在当前企业已绑定其他企业微信身份" in body["message"]
        assert "请联系管理员解绑" in body["message"]
        assert "CorpID" not in body["message"]
        assert SocialAccount.objects.filter(user=normal_user).count() == 1
        assert WeChatWorkPendingLogin.objects.get().used_at is None

    def test_sms_login_binds_existing_account(
        self, api_client, ww_app, tenant_default, normal_user, monkeypatch
    ):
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
        pending, token = _make_pending(ww_app, tenant_default)

        # 未注册手机号不发送短信但返回成功，避免枚举
        unknown = api_client.post(
            f"{PUBLIC_PENDING}/{token}/sms/send",
            {"phone": "13900000000"},
            content_type="application/json",
        )
        assert unknown.status_code == 200
        assert sent == {}
        unknown_cache_key = f"sms:wl:{pending.id}:13900000000"
        unknown_code = cache.get(unknown_cache_key)
        assert unknown_code
        wrong_unknown = "000000" if unknown_code != "000000" else "111111"
        bad_unknown = api_client.post(
            f"{PUBLIC_PENDING}/{token}/sms/verify",
            {"phone": "13900000000", "code": wrong_unknown, "confirm_bind": True},
            content_type="application/json",
        )
        assert bad_unknown.status_code == 400
        assert _json(bad_unknown)["code"] == ErrorCode.SMS_CODE_INVALID

        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/sms/send",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert sent["phone"] == "13800138000"
        sms_code = sent["code"]
        cache_key = f"sms:wl:{WeChatWorkPendingLogin.objects.get().id}:13800138000"
        assert cache.get(cache_key) == sms_code

        wrong = "000000" if sms_code != "000000" else "111111"
        bad = api_client.post(
            f"{PUBLIC_PENDING}/{token}/sms/verify",
            {"phone": "13800138000", "code": wrong, "confirm_bind": True},
            content_type="application/json",
        )
        assert bad.status_code == 400
        assert _json(bad)["code"] == ErrorCode.SMS_CODE_INVALID

        verified = api_client.post(
            f"{PUBLIC_PENDING}/{token}/sms/verify",
            {"phone": "13800138000", "code": sms_code, "confirm_bind": True},
            content_type="application/json",
        )
        assert verified.status_code == 200
        data = _json(verified)["data"]
        assert data["user"]["id"] == normal_user.id
        params = _redirect_query(data["redirect_url"])
        assert params["created_new_user"] == ["false"]
        assert SocialAccount.objects.filter(
            user=normal_user, open_id=f"{CORPID}:zhangsan"
        ).exists()

    def test_expired_pending_rejected(self, api_client, ww_app, tenant_default, normal_user):
        pending, token = _make_pending(ww_app, tenant_default)
        WeChatWorkPendingLogin.objects.filter(id=pending.id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        resp = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert resp.status_code == 400
        assert _json(resp)["code"] == ErrorCode.PARAM_INVALID
        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_disabled_app_or_login_rejects_pending(
        self, api_client, ww_app, tenant_default, normal_user
    ):
        _, token = _make_pending(ww_app, tenant_default)
        ww_app.wechat_work_login_enabled = False
        ww_app.save(update_fields=["wechat_work_login_enabled"])
        resp = api_client.get(f"{PUBLIC_PENDING}/{token}")
        assert resp.status_code == 400
        ww_app.wechat_work_login_enabled = True
        ww_app.status = False
        ww_app.save(update_fields=["wechat_work_login_enabled", "status"])
        resp = api_client.post(
            f"{PUBLIC_PENDING}/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 400


class TestPasswordLoginBindGuide:
    def _login(self, api_client, ww_app_token, username, password="test1234"):
        return api_client.post(
            f"/api/v1/auth/login?access_token={ww_app_token}",
            {"username": username, "password": password},
            content_type="application/json",
        )

    def test_unbound_user_gets_bind_url_and_preverified_ticket(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        resp = self._login(api_client, ww_app_token, normal_user.username)
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_bound"] is False
        assert data["wechat_work_bind_required"] is False
        assert "/wework/bind?ticket=ww_bind_" in data["wechat_work_bind_url"]

        ticket = WeChatWorkBindTicket.objects.get(user=normal_user)
        assert ticket.verified_at is not None
        assert ticket.verification_method == "password"
        assert ticket.bind_code_id is None

        parsed = urlparse(data["wechat_work_bind_url"])
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        page = api_client.get("/wework/bind")
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "前往企业微信授权绑定" in html
        assert "密码验证" not in html

    def test_bound_user_reports_bound_without_bind_url(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default
    ):
        SocialAccount.objects.create(
            user=normal_user,
            tenant=tenant_default,
            provider="wechat_work",
            open_id=f"{CORPID}:{normal_user.username}",
        )
        resp = self._login(api_client, ww_app_token, normal_user.username)
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_bound"] is True
        assert data["wechat_work_bind_required"] is False
        assert data["wechat_work_bind_url"] is None
        assert WeChatWorkBindTicket.objects.count() == 0

    def test_other_corp_binding_does_not_satisfy_current_app_corp(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default
    ):
        SocialAccount.objects.create(
            user=normal_user,
            tenant=tenant_default,
            provider="wechat_work",
            open_id="ww_other_corp:zhangsan",
        )
        ww_app.wechat_work_force_bind = True
        ww_app.save(update_fields=["wechat_work_force_bind"])
        resp = self._login(api_client, ww_app_token, normal_user.username)
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_bound"] is False
        assert data["wechat_work_bind_required"] is True
        assert "/wework/bind?ticket=ww_bind_" in data["wechat_work_bind_url"]

        SocialAccount.objects.create(
            user=normal_user,
            tenant=tenant_default,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        )
        resp2 = self._login(api_client, ww_app_token, normal_user.username)
        assert resp2.status_code == 200
        data2 = _json(resp2)["data"]
        assert data2["wechat_work_bound"] is True
        assert data2["wechat_work_bind_required"] is False
        assert data2["wechat_work_bind_url"] is None

    def test_login_disabled_returns_no_guide(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        ww_app.wechat_work_login_enabled = False
        ww_app.save(update_fields=["wechat_work_login_enabled"])
        resp = self._login(api_client, ww_app_token, normal_user.username)
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert data["wechat_work_bound"] is False
        assert data["wechat_work_bind_required"] is False
        assert data["wechat_work_bind_url"] is None

    def test_return_url_in_trusted_origin_redirects_after_bind(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default, monkeypatch
    ):
        ww_app.cors_origins = ["https://portal.example.com"]
        ww_app.save(update_fields=["cors_origins"])
        return_url = "https://portal.example.com/home?from=login"
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={ww_app_token}",
            {"username": normal_user.username, "password": "test1234",
             "return_url": return_url},
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = _json(resp)["data"]
        assert "/wework/bind?ticket=ww_bind_" in data["wechat_work_bind_url"]
        ticket = WeChatWorkBindTicket.objects.get(user=normal_user)
        assert ticket.redirect_uri == return_url
        assert ticket.verified_at is not None

        parsed = urlparse(data["wechat_work_bind_url"])
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        assert api_client.get("/wework/bind").status_code == 200
        start = api_client.post("/wework/bind/start")
        assert start.status_code == 302
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        monkeypatch.setattr(
            "apps.wework.bind_views.get_identity_with_retry",
            lambda app, code: ({"userid": "zhangsan"}, "token"),
        )
        monkeypatch.setattr(
            "apps.accounts.wechat_work_service.get_user_detail",
            lambda *args, **kwargs: {},
        )
        done = api_client.get(f"/wework/bind/callback?code=CODE&state={state}")
        assert done.status_code == 200
        html = done.content.decode("utf-8")
        assert "绑定成功" in html
        assert "即将跳转回应用" in html
        assert "https://portal.example.com/home?from=login&amp;wework_bind=success&amp;already_bound=false" in html
        assert SocialAccount.objects.filter(
            tenant_id=tenant_default.id,
            provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        ).exists()

    def test_return_url_outside_trusted_origins_rejected(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        ww_app.cors_origins = ["https://portal.example.com"]
        ww_app.save(update_fields=["cors_origins"])
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={ww_app_token}",
            {"username": normal_user.username, "password": "test1234",
             "return_url": "https://evil.example.com/steal"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert "信任域" in _json(resp)["message"]
        assert WeChatWorkBindTicket.objects.count() == 0

    def test_return_url_invalid_scheme_rejected(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        ww_app.cors_origins = ["https://portal.example.com"]
        ww_app.save(update_fields=["cors_origins"])
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={ww_app_token}",
            {"username": normal_user.username, "password": "test1234",
             "return_url": "javascript:alert(1)"},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert "HTTP(S)" in _json(resp)["message"]


class TestWechatWorkForceBind:
    def _login_token(self, api_client, app_token, username):
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={app_token}",
            {"username": username, "password": "test1234"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        return _json(resp)["data"]

    def test_force_bind_blocks_until_bound(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default
    ):
        ww_app.wechat_work_force_bind = True
        ww_app.save(update_fields=["wechat_work_force_bind"])
        data = self._login_token(api_client, ww_app_token, normal_user.username)
        assert data["wechat_work_bind_required"] is True
        assert "/wework/bind?ticket=ww_bind_" in data["wechat_work_bind_url"]
        headers = {"HTTP_AUTHORIZATION": f"Bearer {data['token']}"}

        blocked = api_client.get(
            f"/api/v1/auth/me/profile?access_token={ww_app_token}", **headers
        )
        assert blocked.status_code == 403
        blocked_body = _json(blocked)
        assert blocked_body["code"] == ErrorCode.WECHAT_WORK_BINDING_REQUIRED
        assert blocked_body["data"]["wechat_work_bind_required"] is True

        allowed_me = api_client.get(
            f"/api/v1/auth/me?access_token={ww_app_token}", **headers
        )
        assert allowed_me.status_code == 200
        allowed_social = api_client.get(
            f"/api/v1/auth/me/social-accounts?access_token={ww_app_token}", **headers
        )
        assert allowed_social.status_code == 200

        SocialAccount.objects.create(
            user=normal_user,
            tenant=tenant_default,
            provider="wechat_work",
            open_id=f"{CORPID}:{normal_user.username}",
        )
        unblocked = api_client.get(
            f"/api/v1/auth/me/profile?access_token={ww_app_token}", **headers
        )
        assert unblocked.status_code == 200

    def test_force_bind_ignored_when_login_disabled(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        ww_app.wechat_work_force_bind = True
        ww_app.wechat_work_login_enabled = False
        ww_app.save(update_fields=["wechat_work_force_bind", "wechat_work_login_enabled"])
        data = self._login_token(api_client, ww_app_token, normal_user.username)
        assert data["wechat_work_bind_required"] is False
        assert data["wechat_work_bind_url"] is None
        headers = {"HTTP_AUTHORIZATION": f"Bearer {data['token']}"}
        resp = api_client.get(
            f"/api/v1/auth/me/profile?access_token={ww_app_token}", **headers
        )
        assert resp.status_code == 200


class TestWechatWorkForceBindAdminConfig:
    def test_admin_can_toggle_force_bind(self, staff_auth_headers, ww_app):
        client = Client()
        detail_path = f"/api/v1/admin/applications/{ww_app.id}"
        resp = client.get(detail_path, **staff_auth_headers)
        assert resp.status_code == 200
        assert _json(resp)["data"]["wechat_work_force_bind"] is False

        resp = client.put(
            detail_path,
            data=json.dumps({"wechat_work_force_bind": True}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        assert _json(resp)["data"]["wechat_work_force_bind"] is True
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_force_bind is True

        resp = client.put(
            detail_path,
            data=json.dumps({"wechat_work_force_bind": False}),
            content_type="application/json",
            **staff_auth_headers,
        )
        assert resp.status_code == 200
        ww_app.refresh_from_db()
        assert ww_app.wechat_work_force_bind is False


class TestBindPhoneImport:
    """绑定企微时按选项导入企微手机号"""

    def _login_and_enter_bind(self, api_client, ww_app_token, user):
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={ww_app_token}",
            {"username": user.username, "password": "test1234"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        bind_url = _json(resp)["data"]["wechat_work_bind_url"]
        assert bind_url
        parsed = urlparse(bind_url)
        enter = api_client.get(f"{parsed.path}?{parsed.query}")
        assert enter.status_code == 302
        page = api_client.get("/wework/bind")
        assert page.status_code == 200
        return page

    def _start_and_callback(self, api_client, monkeypatch, start_data=None, mobile="13800138000"):
        monkeypatch.setattr(
            "apps.wework.bind_views.get_identity_with_retry",
            lambda app, code: ({"userid": "zhangsan"}, "token"),
        )
        monkeypatch.setattr(
            "apps.accounts.wechat_work_service.get_user_detail",
            lambda access_token, userid, user_ticket=None: {"mobile": mobile},
        )
        start = api_client.post("/wework/bind/start", start_data or {})
        assert start.status_code == 302
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        return api_client.get(f"/wework/bind/callback?code=CODE&state={state}")

    def test_hosted_bind_confirm_page_shows_import_phone_checked_by_default(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        page = self._login_and_enter_bind(api_client, ww_app_token, normal_user)
        html = page.content.decode("utf-8")
        assert "导入企业微信手机号" in html
        assert 'name="import_phone"' in html
        assert 'value="1" checked' in html

    def test_hosted_bind_confirm_page_hides_import_phone_when_user_has_phone(
        self, api_client, ww_app, ww_app_token, normal_user
    ):
        normal_user.phone = "13900001111"
        normal_user.save(update_fields=["phone"])
        page = self._login_and_enter_bind(api_client, ww_app_token, normal_user)
        html = page.content.decode("utf-8")
        assert "导入企业微信手机号" not in html

    def test_hosted_bind_imports_wecom_phone_by_default(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default, monkeypatch
    ):
        self._login_and_enter_bind(api_client, ww_app_token, normal_user)
        done = self._start_and_callback(api_client, monkeypatch, start_data={})
        assert done.status_code == 200
        assert "绑定成功" in done.content.decode("utf-8")
        assert "即将跳转回应用" in done.content.decode("utf-8")
        normal_user.refresh_from_db()
        assert normal_user.phone == "13800138000"
        ticket = WeChatWorkBindTicket.objects.get(user=normal_user)
        assert ticket.import_phone is True
        audit = AuditLog.objects.filter(
            action="wechat_work.bind", tenant_id=tenant_default.id
        ).latest("id")
        assert audit.detail["phone_imported"] is True

    def test_hosted_bind_skips_import_when_unchecked(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default, monkeypatch
    ):
        self._login_and_enter_bind(api_client, ww_app_token, normal_user)
        done = self._start_and_callback(
            api_client, monkeypatch, start_data={"import_phone": "0"}
        )
        assert done.status_code == 200
        assert "绑定成功" in done.content.decode("utf-8")
        normal_user.refresh_from_db()
        assert not (normal_user.phone or "").strip()
        ticket = WeChatWorkBindTicket.objects.get(user=normal_user)
        assert ticket.import_phone is False
        assert SocialAccount.objects.filter(
            tenant_id=tenant_default.id, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        ).exists()

    def test_hosted_bind_does_not_overwrite_existing_phone(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default, monkeypatch
    ):
        normal_user.phone = "13900001111"
        normal_user.save(update_fields=["phone"])
        self._login_and_enter_bind(api_client, ww_app_token, normal_user)
        done = self._start_and_callback(api_client, monkeypatch)
        assert done.status_code == 200
        assert "绑定成功" in done.content.decode("utf-8")
        normal_user.refresh_from_db()
        assert normal_user.phone == "13900001111"
        audit = AuditLog.objects.filter(
            action="wechat_work.bind", tenant_id=tenant_default.id
        ).latest("id")
        assert audit.detail["phone_imported"] is False

    def test_hosted_bind_skips_import_when_phone_conflicts(
        self, api_client, ww_app, ww_app_token, normal_user, tenant_default, monkeypatch
    ):
        User.objects.create_user(
            tenant=tenant_default, username="phone_owner", password="test1234",
            phone="13800138000",
        )
        self._login_and_enter_bind(api_client, ww_app_token, normal_user)
        done = self._start_and_callback(api_client, monkeypatch)
        assert done.status_code == 200
        assert "绑定成功" in done.content.decode("utf-8")
        normal_user.refresh_from_db()
        assert not (normal_user.phone or "").strip()
        assert SocialAccount.objects.filter(
            tenant_id=tenant_default.id, provider="wechat_work",
            open_id=f"{CORPID}:zhangsan",
        ).exists()
        audit = AuditLog.objects.filter(
            action="wechat_work.bind", tenant_id=tenant_default.id
        ).latest("id")
        assert audit.detail["phone_imported"] is False

    def test_choice_existing_account_bind_imports_pending_mobile(
        self, api_client, ww_app, tenant_default, normal_user
    ):
        _pending, token = _make_pending(
            ww_app, tenant_default, mobile="13700001234"
        )
        resp = api_client.post(
            f"/api/v1/public/wecom-login/{token}/login",
            {"account": normal_user.username, "password": "test1234", "confirm_bind": True},
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
        normal_user.refresh_from_db()
        assert normal_user.phone == "13700001234"
