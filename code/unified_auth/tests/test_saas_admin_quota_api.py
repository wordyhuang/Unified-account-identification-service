import json

import pytest
from django.test.utils import override_settings

from apps.accounts.models import User
from apps.applications.models import Application
from apps.rbac.models import Role
from common.utils import create_access_token

pytestmark = pytest.mark.django_db


def _bearer(token):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


class TestTenantQuotaApi:
    """T5.2：GET /api/v1/admin/tenant-quota 配额与用量查询"""

    @override_settings(
        SAAS_FREE_MAX_APPS=5,
        SAAS_FREE_MAX_USERS=10,
        SAAS_FREE_DAILY_API_CALLS=100000,
        SAAS_FREE_DAILY_SMS=20,
    )
    def test_quota_overview(
        self, api_client, tenant_default, staff_user, app, staff_auth_headers
    ):
        resp = api_client.get("/api/v1/admin/tenant-quota", **staff_auth_headers)
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        payload = data["data"]
        assert payload["apps"] == {"used": 1, "limit": 5}
        assert payload["users"] == {"used": 1, "limit": 10}
        assert payload["daily_api_calls"] == {"used": 0, "limit": 100000}
        assert payload["daily_sms"] == {"used": 0, "limit": 20}
        assert payload["quota_overrides"] is None

    @override_settings(SAAS_FREE_MAX_APPS=5, SAAS_FREE_MAX_USERS=10)
    def test_quota_overview_with_overrides(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        tenant_default.quota_overrides = {"max_apps": 9, "max_users": 30}
        tenant_default.save(update_fields=["quota_overrides"])

        resp = api_client.get("/api/v1/admin/tenant-quota", **staff_auth_headers)
        payload = json.loads(resp.content)["data"]
        assert payload["apps"]["limit"] == 9
        assert payload["users"]["limit"] == 30
        assert payload["quota_overrides"] == {"max_apps": 9, "max_users": 30}

    def test_quota_overview_requires_staff(
        self, api_client, tenant_default, normal_user
    ):
        token = create_access_token({
            "user_id": normal_user.id,
            "tenant_id": tenant_default.id,
            "user_type": normal_user.user_type,
        })
        resp = api_client.get("/api/v1/admin/tenant-quota", **_bearer(token))
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] != 0


class TestOnboardingApi:
    """T5.2：GET /api/v1/admin/onboarding 新手引导进度"""

    def test_initial_progress(self, api_client, tenant_default, staff_user, staff_auth_headers):
        resp = api_client.get("/api/v1/admin/onboarding", **staff_auth_headers)
        assert resp.status_code == 200
        data = json.loads(resp.content)
        assert data["code"] == 0
        payload = data["data"]
        steps = {step["key"]: step for step in payload["steps"]}
        assert steps["create_app"]["completed"] is False
        assert steps["configure_app_urls"]["completed"] is False
        assert steps["create_role"]["completed"] is False
        assert steps["create_user"]["completed"] is False
        assert payload["completed_count"] == 0
        assert payload["total"] == 4
        assert payload["all_completed"] is False

    def test_default_admin_role_does_not_count(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        Role.objects.create(tenant=tenant_default, name="管理员", code="admin")

        resp = api_client.get("/api/v1/admin/onboarding", **staff_auth_headers)
        steps = {s["key"]: s for s in json.loads(resp.content)["data"]["steps"]}
        assert steps["create_role"]["completed"] is False

    def test_all_steps_completed(
        self, api_client, tenant_default, staff_user, staff_auth_headers
    ):
        Application.objects.create(
            tenant=tenant_default,
            name="引导应用",
            app_key="onboarding_app_key",
            app_secret="onboarding_app_secret",
            callback_urls=["http://example.com/callback"],
        )
        Role.objects.create(tenant=tenant_default, name="运营", code="operator")
        User.objects.create(
            tenant=tenant_default, username="team_member", user_type="external"
        )

        resp = api_client.get("/api/v1/admin/onboarding", **staff_auth_headers)
        payload = json.loads(resp.content)["data"]
        steps = {s["key"]: s for s in payload["steps"]}
        assert all(step["completed"] for step in payload["steps"])
        assert steps["create_app"]["action_url"] == "/admin-panel/applications"
        assert steps["create_role"]["action_url"] == "/admin-panel/roles"
        assert steps["create_user"]["action_url"] == "/admin-panel/users"
        assert payload["completed_count"] == 4
        assert payload["all_completed"] is True
