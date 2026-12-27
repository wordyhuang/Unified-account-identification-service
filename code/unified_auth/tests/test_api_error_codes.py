"""API 错误码兜底契约测试：任何 API 端点发生错误都必须返回带错误码的 JSON。"""
import json
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from apps.accounts.models import WeChatWorkBindTicket
from apps.applications.models import Application
from apps.wework.bind_channel import hash_token

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content.decode("utf-8"))


class TestUnknownApiPath:
    def test_unknown_api_path_returns_json_error_code(self, api_client):
        resp = api_client.get("/api/v1/public/not-exists-endpoint")
        assert resp.status_code == 404
        assert resp["Content-Type"].startswith("application/json")
        body = _json(resp)
        assert isinstance(body.get("code"), int) and body["code"] < 0
        assert "message" in body


class TestUnhandledException:
    def test_drf_view_unhandled_exception_returns_internal_error_code(
        self, app, app_access_token, monkeypatch
    ):
        def _boom(self, *args, **kwargs):
            raise RuntimeError("unexpected boom")

        monkeypatch.setattr("apps.accounts.serializers.LoginSerializer.is_valid", _boom)
        client = Client(raise_request_exception=False)
        resp = client.post(
            f"/api/v1/auth/login?access_token={app_access_token}",
            data=json.dumps({"username": "x", "password": "y"}),
            content_type="application/json",
        )
        assert resp.status_code == 500
        body = _json(resp)
        assert body["code"] == -10901

    def test_plain_django_api_unhandled_exception_returns_internal_error_code(
        self, app, monkeypatch
    ):
        def _boom(app_obj, secret):
            raise RuntimeError("unexpected boom")

        monkeypatch.setattr("apps.oauth2.views.verify_app_secret", _boom)
        client = Client(raise_request_exception=False)
        resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": "any-code",
                "app_id": str(app.id),
                "app_secret": "any-secret",
                "redirect_uri": "https://app.example.com/callback",
            },
        )
        assert resp.status_code == 500
        body = _json(resp)
        assert body["code"] == -10901


class TestSpecificErrorPaths:
    def test_oauth_token_invalid_app_id_returns_error_code(self, api_client):
        resp = api_client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": "any-code",
                "app_id": "not-a-number",
                "app_secret": "any-secret",
                "redirect_uri": "https://app.example.com/callback",
            },
        )
        assert resp.status_code == 401
        body = _json(resp)
        assert body["code"] == -10501

    def test_open_api_invalid_timestamp_returns_error_code(self, api_client, app):
        resp = api_client.get(
            "/api/v1/open/users",
            HTTP_X_APP_KEY=app.app_key,
            HTTP_X_TIMESTAMP="not-a-timestamp",
            HTTP_X_SIGNATURE="a" * 64,
        )
        assert resp.status_code == 401
        body = _json(resp)
        assert body["code"] == -10003

    def test_bind_sms_send_preserves_rate_limit_error_code(
        self, tenant_default, normal_user, monkeypatch
    ):
        tenant_default.sms_provider = "aliyun"
        tenant_default.sms_access_key_id = "ak"
        tenant_default.sms_access_key_secret = "sk"
        tenant_default.sms_sign_name = "UAIS"
        tenant_default.sms_template_code = "SMS_001"
        tenant_default.save()
        normal_user.phone = "13800138000"
        normal_user.save(update_fields=["phone"])

        ww_app = Application.objects.create(
            tenant=tenant_default,
            name="托管绑定应用",
            app_key="bindkey001",
            app_secret="bind_app_secret",
            callback_urls=["https://app.example.com/wework/callback"],
            default_access_user_types=["internal", "external"],
            wechat_work_corpid="ww1234567890",
            wechat_work_agentid="1000002",
            wechat_work_secret="ww_secret_abc",
            unpersisted_user_policy="auto_create",
        )
        token = "test-bind-session-token"
        WeChatWorkBindTicket.objects.create(
            ticket_hash=hash_token(token),
            session_hash=hash_token(token),
            app=ww_app,
            tenant=tenant_default,
            user=normal_user,
            redirect_uri="https://app.example.com/wework/callback",
            expires_at=timezone.now() + timedelta(hours=1),
        )

        def fake_send_sms(phone, code, tenant=None):
            return True, "ok"

        monkeypatch.setattr("apps.accounts.views.send_sms", fake_send_sms)

        client = Client()
        client.cookies["uais_wework_bind"] = token

        first = client.post("/wework/bind/sms/send")
        assert first.status_code == 200

        second = client.post("/wework/bind/sms/send")
        assert second.status_code == 429
        assert _json(second)["code"] == -10401
