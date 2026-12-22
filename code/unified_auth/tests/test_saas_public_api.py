import json
import re

import pytest
from django.test import Client

from apps.accounts.models import Tenant
from services import email_service

pytestmark = pytest.mark.django_db

API = "/api/v1/public/platform"


@pytest.fixture
def public_settings(settings, monkeypatch):
    monkeypatch.setenv("SMS_PROVIDER", "mock")
    settings.SAAS_SIGNUP_ENABLED = True
    settings.SAAS_SIGNUP_CHANNELS = ["email", "sms"]
    settings.EMAIL_HOST = "smtp.test.com"
    settings.EMAIL_PORT = 587
    settings.EMAIL_HOST_USER = "noreply@test.com"
    settings.SAAS_SIGNUP_CODE_COOLDOWN_SECONDS = 60
    settings.PLATFORM_TERMS_VERSION = "v1.0"
    return settings


def _post_json(client, url, payload, **extra):
    return client.post(
        url,
        data=json.dumps(payload),
        content_type="application/json",
        **extra,
    )


def _capture_email(monkeypatch):
    state = {"code": None}

    def fake_send_mail(subject, message, from_email, recipient_list, fail_silently=False):
        state["code"] = re.search(r"验证码为：(\d+)", message).group(1)

    monkeypatch.setattr(email_service, "send_mail", fake_send_mail)
    return state


@pytest.fixture
def api_client():
    return Client()


class TestSignupConfig:
    def test_config_disabled(self, api_client, public_settings):
        public_settings.SAAS_SIGNUP_ENABLED = False
        resp = api_client.get(f"{API}/signup-config")
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0
        assert body["data"]["enabled"] is False

    def test_config_degraded(self, api_client, public_settings):
        resp = api_client.get(f"{API}/signup-config")
        body = resp.json()
        data = body["data"]
        assert body["code"] == 0
        assert data["enabled"] is True
        assert data["channels"] == ["email"]
        assert data["email_required"] is True
        assert data["phone_verification_required"] is False
        assert data["terms_version"] == "v1.0"
        assert data["terms_url"] == "/terms"
        assert data["privacy_url"] == "/privacy"
        assert set(data["password_policy"].keys()) == {"min_length", "require_digit", "require_upper"}
        assert data["slug_pattern"] == r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$"
        assert data["captcha_enabled"] is False


class TestCheckSlug:
    def test_available(self, api_client, tenant_default):
        resp = api_client.get(f"{API}/signup/check-slug", {"slug": "brand-new"})
        body = resp.json()
        assert body["code"] == 0
        assert body["data"] == {"available": True, "reason": ""}

    def test_reserved(self, api_client, tenant_default):
        resp = api_client.get(f"{API}/signup/check-slug", {"slug": "admin"})
        data = resp.json()["data"]
        assert data["available"] is False
        assert "保留" in data["reason"]

    def test_occupied(self, api_client, tenant_default):
        Tenant.objects.create(name="占用企业", slug="occupied-co")
        resp = api_client.get(f"{API}/signup/check-slug", {"slug": "occupied-co"})
        data = resp.json()["data"]
        assert data["available"] is False
        assert "占用" in data["reason"]

    def test_invalid(self, api_client, tenant_default):
        resp = api_client.get(f"{API}/signup/check-slug", {"slug": "A"})
        data = resp.json()["data"]
        assert data["available"] is False


class TestSendCode:
    def test_disabled_returns_403_and_code(self, api_client, public_settings, monkeypatch):
        _capture_email(monkeypatch)
        public_settings.SAAS_SIGNUP_ENABLED = False
        resp = _post_json(api_client, f"{API}/signup/code", {
            "channel": "email", "target": "owner@example.com"
        })
        assert resp.status_code == 403
        assert resp.json()["code"] == -11001

    def test_sms_unavailable_returns_send_failed(self, api_client, public_settings):
        resp = _post_json(api_client, f"{API}/signup/code", {
            "channel": "sms", "target": "13800138000"
        })
        assert resp.status_code == 400
        assert resp.json()["code"] == -11004

    def test_email_code_success(self, api_client, public_settings, monkeypatch):
        state = _capture_email(monkeypatch)
        resp = _post_json(api_client, f"{API}/signup/code", {
            "channel": "email", "target": "owner@example.com"
        })
        body = resp.json()
        assert resp.status_code == 200
        assert body["code"] == 0
        assert body["data"] == {"expires_in": 600, "cooldown": 60, "channel": "email"}
        assert state["code"] not in resp.content.decode("utf-8")

    def test_email_code_rate_limited_returns_429(self, api_client, public_settings, monkeypatch):
        _capture_email(monkeypatch)
        payload = {"channel": "email", "target": "owner@example.com"}
        assert _post_json(api_client, f"{API}/signup/code", payload).status_code == 200
        resp = _post_json(api_client, f"{API}/signup/code", payload)
        assert resp.status_code == 429
        assert resp.json()["code"] == -10401


class TestSignupCreate:
    def _payload(self, email_code, **overrides):
        data = {
            "tenant_name": "星河科技",
            "slug": "xinghe-tech",
            "username": "xinghe_admin",
            "email": "owner@example.com",
            "email_code": email_code,
            "phone": "13800138000",
            "password": "Passw0rd!",
            "agreed_terms": True,
        }
        data.update(overrides)
        return data

    def test_full_signup_and_token_accesses_admin_api(
        self, api_client, public_settings, monkeypatch, permissions
    ):
        state = _capture_email(monkeypatch)
        _post_json(api_client, f"{API}/signup/code", {
            "channel": "email", "target": "owner@example.com"
        })
        resp = _post_json(api_client, f"{API}/signup", self._payload(state["code"]))
        assert resp.status_code == 201
        assert resp["Cache-Control"] == "no-store"
        assert resp["Pragma"] == "no-cache"
        body = resp.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["access_token"]
        assert data["refresh_token"]
        assert data["tenant"]["slug"] == "xinghe-tech"
        assert data["tenant_id"] == data["tenant"]["id"]
        assert data["tenant_name"] == "星河科技"
        assert data["is_staff"] is True
        assert data["is_superuser"] is False
        assert data["is_superadmin"] is False
        # 返回体不包含任何明文验证码
        assert state["code"] not in resp.content.decode("utf-8")

        stats = api_client.get(
            "/api/v1/admin/stats",
            HTTP_AUTHORIZATION=f"Bearer {data['access_token']}",
        )
        assert stats.status_code == 200
        stats_body = stats.json()
        assert stats_body["code"] == 0
        assert stats_body["data"]["total_users"] == 1
        assert stats_body["data"]["total_apps"] == 0

    def test_reserved_slug_returns_param_error_code(self, api_client, public_settings, monkeypatch):
        state = _capture_email(monkeypatch)
        _post_json(api_client, f"{API}/signup/code", {
            "channel": "email", "target": "owner@example.com"
        })
        resp = _post_json(
            api_client, f"{API}/signup", self._payload(state["code"], slug="admin")
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == -11005

    def test_signup_disabled_returns_403(self, api_client, public_settings):
        public_settings.SAAS_SIGNUP_ENABLED = False
        resp = _post_json(api_client, f"{API}/signup", self._payload("123456"))
        assert resp.status_code == 403
        assert resp.json()["code"] == -11001

    def test_missing_field_returns_param_invalid(self, api_client, public_settings):
        resp = _post_json(api_client, f"{API}/signup", {})
        assert resp.status_code == 400
        assert resp.json()["code"] == -10602

    def test_wrong_code_returns_code_invalid(self, api_client, public_settings, monkeypatch):
        _capture_email(monkeypatch)
        _post_json(api_client, f"{API}/signup/code", {
            "channel": "email", "target": "owner@example.com"
        })
        resp = _post_json(api_client, f"{API}/signup", self._payload("000000"))
        assert resp.status_code == 400
        assert resp.json()["code"] == -11002


class TestPublicPages:
    def test_signup_page_renders(self, api_client):
        resp = api_client.get("/signup")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert '<meta charset="UTF-8">' in html
        assert "/api/v1/public/platform/signup-config" in html
        assert "Author" not in html

    def test_terms_page_renders_with_version(self, api_client, settings):
        settings.PLATFORM_TERMS_VERSION = "v9.9"
        resp = api_client.get("/terms")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert '<meta charset="UTF-8">' in html
        assert "v9.9" in html

    def test_privacy_page_renders(self, api_client):
        resp = api_client.get("/privacy")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert '<meta charset="UTF-8">' in html
        assert "隐私政策" in html

    def test_login_page_has_signup_entry_hook(self, api_client):
        resp = api_client.get("/admin-panel/login/")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "/signup" in html
        assert "/api/v1/public/platform/signup-config" in html
