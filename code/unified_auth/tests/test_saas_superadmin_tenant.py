import json

import pytest
from django.utils import timezone

from apps.accounts.models import Tenant
from apps.audit.models import AuditLog
from common.errors import ErrorCode
from common.utils import create_access_token

pytestmark = pytest.mark.django_db


def _bearer(token):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


def _auth_url(path, app_token):
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}access_token={app_token}"


def _suspend(client, tenant_id, headers, reason=""):
    return client.post(
        f"/api/v1/superadmin/tenants/{tenant_id}/suspend",
        {"reason": reason},
        content_type="application/json",
        **headers,
    )


def _resume(client, tenant_id, headers):
    return client.post(
        f"/api/v1/superadmin/tenants/{tenant_id}/resume",
        {},
        content_type="application/json",
        **headers,
    )


def _app_b_access_token(app_b):
    return create_access_token({
        "app_id": app_b.id,
        "tenant_id": app_b.tenant_id,
        "token_type": "app",
    })


def _admin_login(client, username, password):
    return client.post(
        "/api/v1/admin/login",
        {"username": username, "password": password},
        content_type="application/json",
    )


class TestSuspendResumePermissions:
    """T4.3：超管暂停/恢复租户的权限与参数校验"""

    def test_non_superadmin_cannot_suspend(
        self, api_client, tenant_b, staff_user_b, staff_auth_headers
    ):
        resp = _suspend(api_client, tenant_b.id, staff_auth_headers, reason="越权")
        assert resp.status_code == 403
        data = json.loads(resp.content)
        assert data["code"] == ErrorCode.PERMISSION_DENIED

        tenant_b.refresh_from_db()
        assert tenant_b.status is True

    def test_suspend_unknown_tenant_returns_404(self, api_client, superadmin_headers):
        resp = _suspend(api_client, 999999, superadmin_headers, reason="不存在")
        assert resp.status_code == 404
        assert json.loads(resp.content)["code"] < 0

    def test_resume_unknown_tenant_returns_404(self, api_client, superadmin_headers):
        resp = _resume(api_client, 999999, superadmin_headers)
        assert resp.status_code == 404
        assert json.loads(resp.content)["code"] < 0


class TestSuspendResumeStateAndAudit:
    """T4.3：暂停/恢复租户的状态变更与审计日志"""

    def test_suspend_sets_status_reason_and_writes_audit(
        self, api_client, tenant_b, superadmin_headers
    ):
        resp = _suspend(api_client, tenant_b.id, superadmin_headers, reason="违规内容")
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["id"] == tenant_b.id
        assert data["data"]["status"] is False
        assert data["data"]["suspend_reason"] == "违规内容"
        assert data["data"]["revoked_sessions"] >= 0

        tenant_b.refresh_from_db()
        assert tenant_b.status is False
        assert tenant_b.suspend_reason == "违规内容"

        log = AuditLog.objects.filter(
            action="superadmin.tenant.suspend", resource_id=tenant_b.id
        ).first()
        assert log is not None
        assert log.actor_name == "admin"
        assert log.detail["reason"] == "违规内容"
        assert log.detail["tenant_name"] == tenant_b.name

    def test_resume_restores_status_and_writes_audit(
        self, api_client, tenant_b, superadmin_headers
    ):
        _suspend(api_client, tenant_b.id, superadmin_headers, reason="违规内容")
        resp = _resume(api_client, tenant_b.id, superadmin_headers)
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["status"] is True
        assert data["data"]["suspend_reason"] == ""

        tenant_b.refresh_from_db()
        assert tenant_b.status is True
        assert tenant_b.suspend_reason == ""

        assert AuditLog.objects.filter(
            action="superadmin.tenant.resume", resource_id=tenant_b.id
        ).exists()


class TestSuspendRevokesTenantSessions:
    """T4.3：暂停租户立即撤销活跃会话，恢复后旧会话仍失效，新登录可用"""

    def test_suspend_revokes_sessions_and_resume_allows_relogin(
        self, api_client, tenant_b, staff_user_b, app_b, superadmin_headers
    ):
        app_b.default_access_user_types = ["internal", "external"]
        app_b.save(update_fields=["default_access_user_types"])
        app_b_token = _app_b_access_token(app_b)
        me_url = _auth_url("/api/v1/auth/me", app_b_token)

        login_resp = api_client.post(
            _auth_url("/api/v1/auth/login", app_b_token),
            {"username": "staff_b", "password": "test1234"},
            content_type="application/json",
        )
        login_data = json.loads(login_resp.content)
        assert login_data["code"] == 0, login_data
        old_access_token = login_data["data"]["token"]
        old_refresh_token = login_data["data"]["refresh_token"]

        admin_users = api_client.get("/api/v1/admin/users", **_bearer(old_access_token))
        assert admin_users.status_code == 200
        me_resp = api_client.get(me_url, **_bearer(old_access_token))
        assert me_resp.status_code == 200

        # 暂停租户：撤销该租户活跃会话
        resp = _suspend(api_client, tenant_b.id, superadmin_headers, reason="滥用")
        assert resp.status_code == 200
        assert json.loads(resp.content)["data"]["revoked_sessions"] >= 1

        # 存量 access_token / refresh_token 均失效
        resp = api_client.get("/api/v1/admin/users", **_bearer(old_access_token))
        assert resp.status_code == 401
        assert json.loads(resp.content)["code"] == ErrorCode.TOKEN_INVALID

        resp = api_client.post(
            "/api/v1/auth/token/refresh",
            {"refresh_token": old_refresh_token},
            content_type="application/json",
        )
        assert resp.status_code == 401
        assert json.loads(resp.content)["code"] == ErrorCode.TOKEN_INVALID

        # 停用期间重新登录被拒绝
        denied = _admin_login(api_client, "staff_b", "test1234")
        assert denied.status_code == 403
        assert json.loads(denied.content)["code"] == ErrorCode.TENANT_DISABLED

        # 恢复租户
        resp = _resume(api_client, tenant_b.id, superadmin_headers)
        assert resp.status_code == 200

        # 恢复后旧会话仍然失效
        resp = api_client.get("/api/v1/admin/users", **_bearer(old_access_token))
        assert resp.status_code == 401
        assert json.loads(resp.content)["code"] == ErrorCode.TOKEN_INVALID

        resp = api_client.post(
            "/api/v1/auth/token/refresh",
            {"refresh_token": old_refresh_token},
            content_type="application/json",
        )
        assert resp.status_code == 401
        assert json.loads(resp.content)["code"] == ErrorCode.TOKEN_INVALID

        # 恢复后重新登录成功，新会话可用
        relogin = _admin_login(api_client, "staff_b", "test1234")
        assert relogin.status_code == 200
        new_access_token = json.loads(relogin.content)["data"]["access_token"]

        resp = api_client.get("/api/v1/admin/users", **_bearer(new_access_token))
        assert resp.status_code == 200
        assert json.loads(resp.content)["code"] == 0

    def test_suspend_without_registered_session_still_blocks_new_requests(
        self, api_client, tenant_b, staff_user_b, superadmin_headers
    ):
        # 直接签发的 Token（未登记会话）依赖数据库租户状态拦截
        direct_token = create_access_token({
            "user_id": staff_user_b.id,
            "tenant_id": tenant_b.id,
            "user_type": staff_user_b.user_type,
        })
        _suspend(api_client, tenant_b.id, superadmin_headers, reason="停用")

        resp = api_client.get("/api/v1/admin/users", **_bearer(direct_token))
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == ErrorCode.TENANT_DISABLED

    def test_tenant_updated_at_refreshed(self, api_client, tenant_b, superadmin_headers):
        before = timezone.now()
        _suspend(api_client, tenant_b.id, superadmin_headers, reason="停用")
        tenant_b.refresh_from_db()
        assert tenant_b.updated_at is not None
        assert tenant_b.updated_at >= before.replace(microsecond=0)
