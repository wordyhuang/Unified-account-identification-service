import json
import logging
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import jwt
import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test import override_settings

from apps.applications.models import Application
from common import token_security
from common.field_crypto import SecretDecryptionError
from common.logging_filters import RedactionFilter
from common.redaction import redact_text, redact_url
from common.token_security import consume_refresh_jti


pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _ensure_staff_user(staff_user):
    return staff_user


def _login(api_client, app_access_token, username="staff_user", password="test1234"):
    resp = api_client.post(
        f"/api/v1/auth/login?access_token={app_access_token}",
        {"username": username, "password": password},
        content_type="application/json",
    )
    return resp, json.loads(resp.content)


def _raw_secret(app_id, field="app_secret"):
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {field} FROM application WHERE id = %s", [app_id])
        return cursor.fetchone()[0]


def _decode(token):
    return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=["HS256"])


class TestTokenClaims:
    """Token 声明标准化、类型校验与 no-store"""

    def test_login_token_claims_and_no_store(self, api_client, app, app_access_token):
        resp, body = _login(api_client, app_access_token)
        assert body["code"] == 0
        assert resp["Cache-Control"] == "no-store"
        assert resp["Pragma"] == "no-cache"

        access_payload = _decode(body["data"]["token"])
        assert access_payload["token_type"] == "access"
        assert access_payload["jti"]
        assert access_payload["sid"]
        assert access_payload["app_id"] == app.id
        assert access_payload["app_key"] == app.app_key
        assert access_payload["tenant_id"] == app.tenant_id
        assert access_payload["provider"] == "password"
        assert access_payload["login_mode"] == "password"

        refresh_payload = _decode(body["data"]["refresh_token"])
        assert refresh_payload["token_type"] == "refresh"
        assert refresh_payload["jti"]
        assert refresh_payload["sid"] == access_payload["sid"]
        assert refresh_payload["jti"] != access_payload["jti"]

    def test_refresh_token_claims_and_no_store(self, api_client, app_access_token):
        _, login_body = _login(api_client, app_access_token)
        old_access = _decode(login_body["data"]["token"])
        refresh_resp = api_client.post(
            f"/api/v1/auth/token/refresh?access_token={app_access_token}",
            {"refresh_token": login_body["data"]["refresh_token"]},
            content_type="application/json",
        )
        assert refresh_resp["Cache-Control"] == "no-store"
        body = json.loads(refresh_resp.content)
        assert body["code"] == 0

        new_access = _decode(body["data"]["token"])
        new_refresh = _decode(body["data"]["refresh_token"])
        assert new_access["token_type"] == "access"
        assert new_refresh["token_type"] == "refresh"
        assert new_access["sid"] == old_access["sid"]
        assert new_refresh["sid"] == old_access["sid"]
        assert new_access["jti"] != old_access["jti"]
        assert new_refresh["jti"] != _decode(login_body["data"]["refresh_token"])["jti"]

    def test_refresh_token_rejected_as_bearer(self, api_client, app_access_token):
        _, login_body = _login(api_client, app_access_token)
        refresh_token = login_body["data"]["refresh_token"]
        resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {refresh_token}",
        )
        assert resp.status_code == 401

    def test_app_token_rejected_as_user_bearer(self, api_client, app_access_token):
        resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {app_access_token}",
        )
        assert resp.status_code == 401

    def test_legacy_token_without_claims_rejected(self, api_client, app_access_token, staff_user):
        legacy = jwt.encode({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
            "iat": int(__import__("time").time()),
            "exp": int(__import__("time").time()) + 3600,
        }, settings.JWT_SECRET_KEY, algorithm="HS256")
        resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {legacy}",
        )
        assert resp.status_code == 401
        assert json.loads(resp.content)["code"] == -10002

    def test_openapi_verify_rejects_refresh_token(
        self, api_client, app_with_all_perms, app_headers, app_access_token
    ):
        _, login_body = _login(api_client, app_access_token)
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": login_body["data"]["refresh_token"]},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["valid"] is False


class TestTokenBinding:
    """Token 应用/租户绑定校验"""

    def test_missing_app_binding_rejected(self, api_client, staff_auth_headers, app_access_token):
        resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            **staff_auth_headers,
        )
        assert resp.status_code == 401
        assert json.loads(resp.content)["code"] == -10002

    def test_token_bound_to_other_app_rejected(
        self, api_client, tenant_default, app, app_access_token, staff_user
    ):
        from common.utils import create_access_token

        other_app = Application.objects.create(
            tenant=tenant_default,
            name="同租户其他应用",
            app_key="other_same_tenant_key",
            app_secret="other_same_tenant_secret",
        )
        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
            "app_id": other_app.id,
            "app_key": other_app.app_key,
        })
        resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == -10103

    def test_token_bound_to_other_tenant_app_rejected(
        self, api_client, app, app_b, app_access_token, staff_user
    ):
        from common.utils import create_access_token

        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
            "app_id": app_b.id,
            "app_key": app_b.app_key,
        })
        resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 403


class TestSessionRevocation:
    """refresh 重用撤销会话与 logout 仅撤销当前会话"""

    def test_refresh_reuse_revokes_new_access_token(self, api_client, app_access_token):
        _, login_body = _login(api_client, app_access_token)
        old_refresh = login_body["data"]["refresh_token"]

        refresh_resp = api_client.post(
            f"/api/v1/auth/token/refresh?access_token={app_access_token}",
            {"refresh_token": old_refresh},
            content_type="application/json",
        )
        new_pair = json.loads(refresh_resp.content)["data"]

        replay_resp = api_client.post(
            f"/api/v1/auth/token/refresh?access_token={app_access_token}",
            {"refresh_token": old_refresh},
            content_type="application/json",
        )
        assert replay_resp.status_code == 401

        me_resp = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {new_pair['token']}",
        )
        assert me_resp.status_code == 401

    def test_logout_revokes_only_current_session(self, api_client, app_access_token):
        _, first = _login(api_client, app_access_token)
        _, second = _login(api_client, app_access_token)
        first_sid = _decode(first["data"]["token"])["sid"]
        second_sid = _decode(second["data"]["token"])["sid"]
        assert first_sid != second_sid

        logout_resp = api_client.post(
            f"/api/v1/auth/logout?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {first['data']['token']}",
        )
        assert logout_resp.status_code == 200

        first_me = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {first['data']['token']}",
        )
        assert first_me.status_code == 401

        second_me = api_client.get(
            f"/api/v1/auth/me?access_token={app_access_token}",
            HTTP_AUTHORIZATION=f"Bearer {second['data']['token']}",
        )
        assert second_me.status_code == 200

    def test_consume_refresh_jti_is_atomic_under_concurrency(self):
        jti = "concurrent-refresh-jti"
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda _: consume_refresh_jti(jti, ttl=60),
                range(2),
            ))
        assert results.count(True) == 1
        assert results.count(False) == 1


class TestCacheFailClosed:
    """共享缓存不可用时 fail-closed"""

    def test_cache_error_returns_503_on_auth(self, api_client, staff_app_headers, app_access_token):
        fake_cache = MagicMock()
        fake_cache.get.side_effect = RuntimeError("redis down")
        with patch("common.token_security.cache", fake_cache):
            resp = api_client.get(
                f"/api/v1/auth/me?access_token={app_access_token}",
                **staff_app_headers,
            )
        assert resp.status_code == 503
        assert json.loads(resp.content)["code"] == -10901

    def test_cache_error_returns_503_on_refresh(self, api_client, app_access_token):
        _, login_body = _login(api_client, app_access_token)
        fake_cache = MagicMock()
        fake_cache.get.side_effect = RuntimeError("redis down")
        with patch("common.token_security.cache", fake_cache):
            resp = api_client.post(
                f"/api/v1/auth/token/refresh?access_token={app_access_token}",
                {"refresh_token": login_body["data"]["refresh_token"]},
                content_type="application/json",
            )
        assert resp.status_code == 503

    def test_cache_error_returns_503_on_logout(self, api_client, app_access_token):
        _, login_body = _login(api_client, app_access_token)
        fake_cache = MagicMock()
        fake_cache.get.return_value = None
        fake_cache.set.side_effect = RuntimeError("redis down")
        with patch("common.token_security.cache", fake_cache):
            resp = api_client.post(
                f"/api/v1/auth/logout?access_token={app_access_token}",
                HTTP_AUTHORIZATION=f"Bearer {login_body['data']['token']}",
            )
        assert resp.status_code == 503

    def test_non_shared_cache_rejected_when_not_allowed(self):
        with override_settings(ALLOW_LOCAL_SECURITY_CACHE=False):
            with pytest.raises(token_security.CacheUnavailableError):
                token_security.is_token_revoked(jti="any-jti")

    def test_consume_refresh_cache_error_raises(self):
        fake_cache = MagicMock()
        fake_cache.add.side_effect = RuntimeError("redis down")
        with patch("common.token_security.cache", fake_cache):
            with pytest.raises(token_security.CacheUnavailableError):
                consume_refresh_jti("jti-down", ttl=60)


class TestSecretEncryption:
    """应用 Secret 加密存储、透明读取、存量回填与密钥错误"""

    def test_secret_encrypted_in_database(self, app):
        raw = _raw_secret(app.id)
        assert raw.startswith("enc:v1:")
        assert app.app_secret not in raw
        app.refresh_from_db()
        assert app.app_secret == "test_secret_key_for_signing"

    def test_wechat_secret_encrypted_in_database(self, tenant_default):
        wechat_app = Application.objects.create(
            tenant=tenant_default,
            name="加密测试微信应用",
            app_key="encrypt_wechat_key",
            app_secret="encrypt_wechat_secret",
            wechat_mp_app_secret="mp-secret-value",
            wechat_web_app_secret="web-secret-value",
            wechat_work_secret="work-secret-value",
        )
        for field in (
            "app_secret",
            "wechat_mp_app_secret",
            "wechat_web_app_secret",
            "wechat_work_secret",
        ):
            assert _raw_secret(wechat_app.id, field).startswith("enc:v1:")
        wechat_app.refresh_from_db()
        assert wechat_app.wechat_mp_app_secret == "mp-secret-value"
        assert wechat_app.wechat_web_app_secret == "web-secret-value"
        assert wechat_app.wechat_work_secret == "work-secret-value"

    def test_legacy_plaintext_readable_and_backfilled(self, app):
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE application SET app_secret = %s WHERE id = %s",
                ["legacy_plain_secret", app.id],
            )
        app.refresh_from_db()
        assert app.app_secret == "legacy_plain_secret"

        call_command("encrypt_app_secrets")
        backfilled_raw = _raw_secret(app.id)
        assert backfilled_raw.startswith("enc:v1:")
        app.refresh_from_db()
        assert app.app_secret == "legacy_plain_secret"

        call_command("encrypt_app_secrets")
        assert _raw_secret(app.id) == backfilled_raw

    def test_long_secret_supported(self, tenant_default):
        long_secret = "s" * 200
        long_app = Application.objects.create(
            tenant=tenant_default,
            name="长密钥应用",
            app_key="long_secret_key",
            app_secret=long_secret,
        )
        assert _raw_secret(long_app.id).startswith("enc:v1:")
        long_app.refresh_from_db()
        assert long_app.app_secret == long_secret

    def test_wrong_encryption_key_raises(self, app):
        with override_settings(FIELD_ENCRYPTION_KEY="ab" * 32):
            with pytest.raises(SecretDecryptionError):
                Application.objects.get(id=app.id).app_secret

    def test_openapi_app_token_with_encrypted_secret_no_store(self, api_client, app):
        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": app.app_key, "app_secret": app.app_secret},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert resp["Cache-Control"] == "no-store"

    def test_admin_secret_responses_no_store_and_encrypted(self, api_client, staff_auth_headers, app):
        create_resp = api_client.post(
            "/api/v1/admin/applications",
            {"name": "安全响应测试应用"},
            content_type="application/json",
            **staff_auth_headers,
        )
        create_data = json.loads(create_resp.content)
        assert create_data["code"] == 0
        assert create_resp["Cache-Control"] == "no-store"
        created_id = create_data["data"]["id"]
        created_secret = create_data["data"]["app_secret"]
        assert _raw_secret(created_id).startswith("enc:v1:")

        view_resp = api_client.get(
            f"/api/v1/admin/applications/{created_id}/secret",
            **staff_auth_headers,
        )
        view_data = json.loads(view_resp.content)
        assert view_data["data"]["app_secret"] == created_secret
        assert view_resp["Cache-Control"] == "no-store"

        regen_resp = api_client.post(
            f"/api/v1/admin/applications/{created_id}/regenerate-secret",
            **staff_auth_headers,
        )
        regen_data = json.loads(regen_resp.content)
        assert regen_data["code"] == 0
        assert regen_data["data"]["app_secret"] != created_secret
        assert regen_resp["Cache-Control"] == "no-store"
        assert _raw_secret(created_id).startswith("enc:v1:")
        Application.objects.get(id=created_id).refresh_from_db()
        assert Application.objects.get(id=created_id).app_secret == regen_data["data"]["app_secret"]


class TestRedaction:
    """日志与 URL 脱敏"""

    def test_redact_text_and_url(self):
        text = redact_text("GET /callback?access_token=abc123&corpsecret=xyz789 Bearer tok.en.value")
        assert "abc123" not in text
        assert "xyz789" not in text
        assert "tok.en.value" not in text
        url = redact_url("https://example.com/cb?access_token=secret-token&state=keep")
        assert "secret-token" not in url
        assert "state=keep" in url

    def test_logging_redaction_filter(self):
        record = logging.LogRecord(
            "test", logging.INFO, __file__, 1,
            "failed url=%s token=%s", ("https://x/cb?corpsecret=abc", "Bearer eyJ.abc.def"),
            None,
        )
        RedactionFilter().filter(record)
        message = record.getMessage()
        assert "abc" not in message
        assert "eyJ.abc.def" not in message
