from datetime import date

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from apps.accounts.models import User
from apps.applications.models import Application, TenantApiCallStat
from apps.audit.models import AuditLog
from common.errors import BusinessError, ErrorCode

# 配额键与平台默认配置项映射
QUOTA_SETTING_MAP = {
    "max_apps": "SAAS_FREE_MAX_APPS",
    "max_users": "SAAS_FREE_MAX_USERS",
    "daily_api_calls": "SAAS_FREE_DAILY_API_CALLS",
    "daily_sms": "SAAS_FREE_DAILY_SMS",
}


def get_tenant_quota(tenant) -> dict:
    """租户配额 = 平台默认值 + tenant.quota_overrides 覆盖"""
    quota = {
        key: int(getattr(settings, setting_name))
        for key, setting_name in QUOTA_SETTING_MAP.items()
    }
    overrides = tenant.quota_overrides
    if isinstance(overrides, dict):
        for key in QUOTA_SETTING_MAP:
            value = overrides.get(key)
            if value is None:
                continue
            try:
                quota[key] = int(value)
            except (TypeError, ValueError):
                continue
    return quota


def get_daily_api_calls(tenant) -> int:
    total = (
        TenantApiCallStat.objects.filter(tenant=tenant, call_date=date.today())
        .aggregate(total=Sum("call_count"))
        .get("total")
    )
    return int(total or 0)


def get_daily_sms_usage(tenant) -> int:
    now = timezone.now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return AuditLog.objects.filter(
        tenant=tenant, action="sms.send", created_at__gte=day_start
    ).count()


def get_tenant_usage(tenant) -> dict:
    """实时用量：应用数 / 用户数 / 日 API 调用 / 日短信量"""
    return {
        "max_apps": Application.objects.filter(tenant=tenant).count(),
        "max_users": User.objects.filter(tenant=tenant).count(),
        "daily_api_calls": get_daily_api_calls(tenant),
        "daily_sms": get_daily_sms_usage(tenant),
    }


def check_quota(tenant, key: str) -> None:
    """校验租户配额，超限抛出 -11101（data 含 quota_key/limit/current）"""
    quota = get_tenant_quota(tenant)
    if key not in quota:
        return
    limit = quota[key]
    current = get_tenant_usage(tenant).get(key, 0)
    if current >= limit:
        raise BusinessError(
            ErrorCode.QUOTA_EXCEEDED,
            message=f"已达免费版配额上限（{limit}）",
            data={"quota_key": key, "limit": limit, "current": current},
        )


def get_tenant_quota_overview(tenant) -> dict:
    """管理端展示：各配额项用量与上限"""
    quota = get_tenant_quota(tenant)
    usage = get_tenant_usage(tenant)
    return {
        "apps": {"used": usage["max_apps"], "limit": quota["max_apps"]},
        "users": {"used": usage["max_users"], "limit": quota["max_users"]},
        "daily_api_calls": {
            "used": usage["daily_api_calls"],
            "limit": quota["daily_api_calls"],
        },
        "daily_sms": {"used": usage["daily_sms"], "limit": quota["daily_sms"]},
        "quota_overrides": tenant.quota_overrides,
    }
