from datetime import date, timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import Tenant, User
from apps.applications.models import Application, TenantApiCallStat
from apps.audit.models import AuditLog
from common.errors import BusinessError, ErrorCode
from services import quota_service

pytestmark = pytest.mark.django_db


class TestGetTenantQuota:
    def test_defaults(self, tenant_default):
        quota = quota_service.get_tenant_quota(tenant_default)
        assert quota == {
            "max_apps": 3,
            "max_users": 100,
            "daily_api_calls": 100000,
            "daily_sms": 20,
        }

    def test_settings_override_defaults(self, tenant_default):
        with override_settings(
            SAAS_FREE_MAX_APPS=5,
            SAAS_FREE_MAX_USERS=200,
            SAAS_FREE_DAILY_API_CALLS=5000,
            SAAS_FREE_DAILY_SMS=50,
        ):
            quota = quota_service.get_tenant_quota(tenant_default)
        assert quota == {
            "max_apps": 5,
            "max_users": 200,
            "daily_api_calls": 5000,
            "daily_sms": 50,
        }

    def test_tenant_overrides_take_priority(self, tenant_default):
        tenant_default.quota_overrides = {"max_apps": 10, "daily_sms": 100}
        tenant_default.save(update_fields=["quota_overrides"])
        quota = quota_service.get_tenant_quota(tenant_default)
        assert quota["max_apps"] == 10
        assert quota["daily_sms"] == 100
        # 未覆盖项仍用平台默认
        assert quota["max_users"] == 100
        assert quota["daily_api_calls"] == 100000

    def test_invalid_override_value_ignored(self, tenant_default):
        tenant_default.quota_overrides = {"max_apps": "bad", "max_users": None}
        tenant_default.save(update_fields=["quota_overrides"])
        quota = quota_service.get_tenant_quota(tenant_default)
        assert quota["max_apps"] == 3
        assert quota["max_users"] == 100


class TestUsageStats:
    def test_tenant_usage_counts_only_own_tenant(self, tenant_default, tenant_b, app, app_b):
        assert quota_service.get_tenant_usage(tenant_default)["max_apps"] == 1
        assert quota_service.get_tenant_usage(tenant_b)["max_apps"] == 1
        Application.objects.create(tenant=tenant_default, name="a2", app_key="k2", app_secret="s2")
        assert quota_service.get_tenant_usage(tenant_default)["max_apps"] == 2

    def test_daily_api_calls_sums_today_only(self, tenant_default, tenant_b):
        today = date.today()
        yesterday = today - timedelta(days=1)
        TenantApiCallStat.objects.create(
            tenant=tenant_default, api_path="/p1", call_date=today, call_count=5
        )
        TenantApiCallStat.objects.create(
            tenant=tenant_default, api_path="/p2", call_date=today, call_count=7
        )
        TenantApiCallStat.objects.create(
            tenant=tenant_default, api_path="/p1", call_date=yesterday, call_count=100
        )
        TenantApiCallStat.objects.create(
            tenant=tenant_b, api_path="/p1", call_date=today, call_count=9
        )
        assert quota_service.get_daily_api_calls(tenant_default) == 12
        assert quota_service.get_daily_api_calls(tenant_b) == 9

    def test_daily_sms_usage_counts_sms_send_today(self, tenant_default, tenant_b):
        AuditLog.objects.create(tenant=tenant_default, action="sms.send")
        AuditLog.objects.create(tenant=tenant_default, action="sms.send")
        AuditLog.objects.create(tenant=tenant_default, action="admin.login")
        AuditLog.objects.create(tenant=tenant_b, action="sms.send")
        old = AuditLog.objects.create(tenant=tenant_default, action="sms.send")
        yesterday = timezone.now() - timedelta(days=1)
        AuditLog.objects.filter(id=old.id).update(created_at=yesterday)
        assert quota_service.get_daily_sms_usage(tenant_default) == 2
        assert quota_service.get_daily_sms_usage(tenant_b) == 1

    def test_tenant_usage_users(self, tenant_default, staff_user, normal_user, user_b):
        usage = quota_service.get_tenant_usage(tenant_default)
        assert usage["max_users"] == 2


class TestCheckQuota:
    def test_max_apps_under_limit_passes(self, tenant_default, app):
        with override_settings(SAAS_FREE_MAX_APPS=2):
            quota_service.check_quota(tenant_default, "max_apps")

    def test_max_apps_exceeded_raises_quota_exceeded(self, tenant_default, app):
        Application.objects.create(tenant=tenant_default, name="a2", app_key="k2", app_secret="s2")
        Application.objects.create(tenant=tenant_default, name="a3", app_key="k3", app_secret="s3")
        with override_settings(SAAS_FREE_MAX_APPS=3):
            with pytest.raises(BusinessError) as exc:
                quota_service.check_quota(tenant_default, "max_apps")
        assert exc.value.code == ErrorCode.QUOTA_EXCEEDED
        assert exc.value.data == {"quota_key": "max_apps", "limit": 3, "current": 3}

    def test_max_users_exceeded_to_tenant_behind(self, tenant_default, staff_user, normal_user):
        with override_settings(SAAS_FREE_MAX_USERS=2):
            with pytest.raises(BusinessError) as exc:
                quota_service.check_quota(tenant_default, "max_users")
        assert exc.value.code == ErrorCode.QUOTA_EXCEEDED
        assert exc.value.data == {"quota_key": "max_users", "limit": 2, "current": 2}

    def test_tenant_override_applies_to_check(self, tenant_default, app):
        tenant_default.quota_overrides = {"max_apps": 1}
        tenant_default.save(update_fields=["quota_overrides"])
        with pytest.raises(BusinessError) as exc:
            quota_service.check_quota(tenant_default, "max_apps")
        assert exc.value.data["limit"] == 1

    def test_unknown_key_noop(self, tenant_default):
        quota_service.check_quota(tenant_default, "not_exist")


class TestQuotaOverview:
    def test_overview_shape(self, tenant_default, app, staff_user):
        tenant_default.quota_overrides = {"max_users": 50}
        tenant_default.save(update_fields=["quota_overrides"])
        today = date.today()
        TenantApiCallStat.objects.create(
            tenant=tenant_default, api_path="/p", call_date=today, call_count=8
        )
        AuditLog.objects.create(tenant=tenant_default, action="sms.send")
        with override_settings(SAAS_FREE_MAX_APPS=3, SAAS_FREE_MAX_USERS=100):
            overview = quota_service.get_tenant_quota_overview(tenant_default)
        assert overview["apps"] == {"used": 1, "limit": 3}
        assert overview["users"] == {"used": 1, "limit": 50}
        assert overview["daily_api_calls"] == {"used": 8, "limit": 100000}
        assert overview["daily_sms"] == {"used": 1, "limit": 20}
        assert overview["quota_overrides"] == {"max_users": 50}
