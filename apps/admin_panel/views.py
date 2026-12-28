import json
import csv
import io
import os
import re
import hashlib
import secrets
import urllib.request
from datetime import datetime, timedelta, timezone
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone as tz
from rest_framework.decorators import api_view
from rest_framework.response import Response
from common.response import success, error, apply_no_store
from common.errors import BusinessError, ErrorCode
from services.quota_service import (
    check_quota,
    get_tenant_quota,
    get_tenant_quota_overview,
)
from services.sms_service import is_platform_sms_configured
from services.email_service import is_email_configured
from common.field_crypto import SecretDecryptionError, decrypt_value
from common.utils import create_access_token, generate_refresh_token, new_session_id
from common.token_security import (
    CacheUnavailableError,
    register_tenant_session,
    revoke_tenant_sessions,
)
from apps.accounts.models import Tenant, User, Department, UserProfile, SocialAccount
from apps.accounts.wechat_work_service import (
    serialize_social_account,
    wechat_work_open_id_corpid,
    write_social_binding_audit,
)
from apps.applications.models import Application
from apps.rbac.models import Role, ApiPermission, RolePermission, AppRoleBinding
from apps.audit.models import AuditLog
from .serializers import (
    AdminCreateUserSerializer, AdminUpdateUserSerializer,
    AdminUserStatusSerializer,
    AdminCreateAppSerializer, AdminUpdateAppSerializer,
    AdminAppStatusSerializer,
    AdminCreateRoleSerializer, AdminUpdateRoleSerializer,
    AdminBatchUserStatusSerializer, AdminBatchUserTypeSerializer, AdminBatchUserDeleteSerializer,
    AdminDepartmentSerializer, AdminDepartmentUpdateSerializer,
    AdminAppRoleSerializer, AdminCopyRoleSerializer,
    AdminUserImportSerializer, AdminImpersonateSerializer,
    SuperAdminCreateTenantSerializer, SuperAdminUpdateTenantSerializer,
    AdminTenantSmsConfigSerializer,
    AdminUserGroupSerializer, AdminUserGroupUpdateSerializer,
    AdminUserGroupMembersSerializer, AdminAppGroupsSerializer,
)


APP_ENCRYPTED_SECRET_FIELDS = (
    "app_secret",
    "wechat_mp_app_secret",
    "wechat_web_app_secret",
    "wechat_work_secret",
)
APP_SECRET_LABELS = {
    "app_secret": "AppSecret",
    "wechat_mp_app_secret": "微信公众号 AppSecret",
    "wechat_web_app_secret": "微信开放平台 AppSecret",
    "wechat_work_secret": "企业微信 Secret",
}


def _admin_app_queryset(qs=None):
    """管理后台加载应用时延迟加密字段，避免个别历史密文无法解密导致页面不可用。"""
    qs = Application.objects.all() if qs is None else qs
    return qs.defer(*APP_ENCRYPTED_SECRET_FIELDS)


def _get_admin_app(app_id, tenant_id):
    return _admin_app_queryset(Application.objects.filter(id=app_id, tenant_id=tenant_id)).first()


def _app_secret_metadata(app_ids):
    """读取原始密文，返回各应用密钥是否存在及是否能被当前密钥解密。"""
    ids = [int(app_id) for app_id in app_ids if app_id is not None]
    result = {app_id: {"flags": {}, "failed": []} for app_id in ids}
    if not ids:
        return result
    table = connection.ops.quote_name(Application._meta.db_table)
    pk_column = connection.ops.quote_name(Application._meta.pk.column)
    select_columns = [pk_column]
    field_columns = []
    for field_name in APP_ENCRYPTED_SECRET_FIELDS:
        column = connection.ops.quote_name(Application._meta.get_field(field_name).column)
        field_columns.append((field_name, column))
        select_columns.append(column)
    placeholders = ", ".join(["%s"] * len(ids))
    sql = "SELECT {} FROM {} WHERE {} IN ({})".format(
        ", ".join(select_columns), table, pk_column, placeholders
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, ids)
        rows = cursor.fetchall()
    for row in rows:
        app_id = row[0]
        entry = result.setdefault(app_id, {"flags": {}, "failed": []})
        for index, (field_name, _) in enumerate(field_columns, start=1):
            raw_value = row[index]
            present = bool(raw_value)
            entry["flags"][field_name] = present
            if present:
                try:
                    decrypt_value(raw_value)
                except SecretDecryptionError:
                    entry["failed"].append(field_name)
    return result


def _user_serialize(u):
    role_ids = list(u.roles.values_list("id", flat=True))
    role_names = list(u.roles.values_list("name", flat=True))

    groups = [
        {"id": m.group_id, "name": m.group.name}
        for m in u.group_memberships.all()
        if m.group.status
    ]

    profile = {}
    try:
        p = u.profile
        profile = {
            "real_name": p.real_name, "gender": p.gender,
            "birthday": p.birthday.isoformat() if p.birthday else None,
            "job_title": p.job_title, "company": p.company, "employee_id": p.employee_id,
            "work_email": p.work_email, "work_phone": p.work_phone,
        }
    except UserProfile.DoesNotExist:
        pass
    
    tags = []
    try:
        from apps.tags.models import UserTagBinding
        bindings = UserTagBinding.objects.filter(user=u).select_related("tag")
        tags = [{"id": b.tag.id, "name": b.tag.name, "color": b.tag.color, "description": b.tag.description} for b in bindings]
    except Exception:
        pass
    
    return {
        "id": u.id, "uuid": str(u.uuid), "username": u.username,
        "user_type": u.user_type,
        "email": u.email, "phone": u.phone, "nickname": u.nickname,
        "avatar": u.avatar, "department": u.department,
        "dept_id": u.dept_id,
        "status": u.status, "is_staff": u.is_staff,
        "is_superuser": u.is_superuser,
        "must_change_password": bool(u.must_change_password),
        "tenant_id": u.tenant_id,
        "role_ids": role_ids,
        "role_names": role_names,
        "groups": groups,
        "tags": tags,
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "profile": profile,
    }


def _check_registration_urls(cors_origins, payload):
    """校验邀请注册页三个地址：必须与跨域/页面对接域白名单同源，且不得指向内网。"""
    from apps.invites.services import url_allowed_for_origins

    labels = (
        ("registration_page_url", "注册页地址"),
        ("registration_success_url", "注册成功跳转地址"),
        ("webhook_url", "Webhook 地址"),
    )
    for key, label in labels:
        value = payload.get(key)
        if value and not url_allowed_for_origins(cors_origins, value):
            return f"{label}必须与跨域/页面对接域白名单同源，且不能指向内网地址"
    return None


def _check_password_change_page(mode, url, cors_origins):
    """校验密码修改页配置：自定义模式必填地址，地址须与跨域域白名单同源且非内网。"""
    from apps.invites.services import url_allowed_for_origins

    url = url or ""
    if mode == "custom" and not url:
        return "选择应用自定义密码修改页时必须填写密码修改页地址"
    if url and not url_allowed_for_origins(cors_origins, url):
        return "密码修改页地址必须与跨域/页面对接域白名单同源，且不能指向内网地址"
    return None


def _app_serialize(a, secret_meta=None):
    from apps.rbac.models import AppRoleBinding
    if secret_meta is None:
        secret_meta = _app_secret_metadata([a.id]).get(a.id, {"flags": {}, "failed": []})
    secret_flags = secret_meta.get("flags", {})
    failed_secret_fields = secret_meta.get("failed", [])
    bindings = AppRoleBinding.objects.filter(app=a).select_related("role")
    role_ids = [b.role_id for b in bindings]
    roles = [{"id": b.role_id, "name": b.role.name, "code": b.role.code} for b in bindings]
    group_bindings = list(a.group_bindings.all())
    group_ids = [b.group_id for b in group_bindings]
    return {
        "id": a.id, "uuid": str(a.uuid), "tenant_id": a.tenant_id,
        "name": a.name, "app_key": a.app_key,
        "callback_urls": a.callback_urls or [],
        "cors_origins": a.cors_origins or [],
        "registration_page_url": a.registration_page_url or "",
        "registration_success_url": a.registration_success_url or "",
        "webhook_url": a.webhook_url or "",
        "password_change_mode": a.password_change_mode or "builtin",
        "password_change_page_url": a.password_change_page_url or "",
        "default_access_user_types": a.default_access_user_types or [],
        "role_ids": role_ids,
        "roles": roles,
        # 准入用户组：勾选外部用户（开放应用）时用户组不生效
        "group_ids": group_ids,
        "group_names": [b.group.name for b in group_bindings],
        "group_mode": (
            "external" not in (a.default_access_user_types or [])
        ) and bool(group_ids),
        "wechat_mp_app_id": a.wechat_mp_app_id or "",
        "wechat_mp_app_secret": "***" if secret_flags.get("wechat_mp_app_secret") else "",
        "wechat_web_app_id": a.wechat_web_app_id or "",
        "wechat_web_app_secret": "***" if secret_flags.get("wechat_web_app_secret") else "",
        "wechat_work_corpid": a.wechat_work_corpid or "",
        "wechat_work_agentid": a.wechat_work_agentid or "",
        "wechat_work_secret": "***" if secret_flags.get("wechat_work_secret") else "",
        "secret_decrypt_failed": failed_secret_fields,
        "secret_decrypt_failed_labels": [APP_SECRET_LABELS.get(name, name) for name in failed_secret_fields],
        "wechat_work_login_redirect_uri": a.wechat_work_login_redirect_uri or "",
        "wechat_work_bind_redirect_uri": a.wechat_work_bind_redirect_uri or "",
        "wechat_work_login_enabled": a.wechat_work_login_enabled,
        "wechat_work_force_bind": a.wechat_work_force_bind,
        "unpersisted_user_policy": a.unpersisted_user_policy or "auto_create",
        "wechat_work_auto_group_ids": a.wechat_work_auto_group_ids or [],
        "status": a.status,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }


def _role_serialize(r):
    perms = r.permissions.all().values("id", "code", "name", "description", "category")
    return {
        "id": r.id, "tenant_id": r.tenant_id, "name": r.name,
        "code": r.code,
        "permission_ids": [p["id"] for p in perms],
        "permissions": list(perms),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


# ======================== 仪表盘 ========================


@api_view(["GET"])
def stats(request):
    total_users = User.objects.filter(tenant_id=request.tenant_id).count()
    active_users = User.objects.filter(tenant_id=request.tenant_id, status=1).count()
    total_apps = Application.objects.filter(tenant_id=request.tenant_id).count()
    active_apps = Application.objects.filter(tenant_id=request.tenant_id, status=True).count()
    today = tz.now().date()
    today_users = User.objects.filter(tenant_id=request.tenant_id, created_at__date=today).count()
    total_roles = Role.objects.filter(tenant_id=request.tenant_id).count()

    from apps.applications.models import AppApiCallStat
    from django.db.models import Sum
    seven_days_ago = today - timedelta(days=6)
    apps = Application.objects.filter(tenant_id=request.tenant_id).values("id", "name", "app_key", "status", "created_at")
    app_stats = []
    for app in apps:
        call_count = AppApiCallStat.objects.filter(
            app_id=app["id"], call_date__gte=seven_days_ago
        ).aggregate(total=Sum("call_count"))["total"] or 0
        app_stats.append({
            "id": app["id"],
            "name": app["name"],
            "app_key": app["app_key"][:8] + "..." if app["app_key"] else "",
            "status": app["status"],
            "call_count_7d": call_count,
            "created_at": app["created_at"].isoformat() if app["created_at"] else None,
        })

    return Response(success({
        "total_users": total_users,
        "active_users": active_users,
        "total_apps": total_apps,
        "active_apps": active_apps,
        "today_new_users": today_users,
        "total_roles": total_roles,
        "app_stats": app_stats,
    }))


@api_view(["GET"])
def recent_activities(request):
    logs = AuditLog.objects.filter(tenant_id=request.tenant_id).order_by("-created_at")[:10]
    return Response(success({
        "activities": [
            {
                "id": log.id,
                "actor_name": log.actor_name,
                "action": log.action,
                "resource_type": log.resource_type,
                "resource_id": log.resource_id,
                "detail": log.detail,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in logs
        ],
    }))



# ======================== 统计报表 API ========================


def _login_action_filter():
    return {"action__in": ["auth.login", "admin.login", "sms_login", "social_login", "superadmin.login"]}


def _login_trend_data(tenant_id, days):
    from django.db.models.functions import TruncDate
    qs = AuditLog.objects.filter(**_login_action_filter())
    if tenant_id:
        qs = qs.filter(tenant_id=tenant_id)
    start = tz.now().date() - timedelta(days=days - 1)
    qs = qs.filter(created_at__date__gte=start)
    return (
        qs.annotate(date=TruncDate("created_at"))
        .values("date")
        .annotate(count=Count("id"))
        .order_by("date")
    )


@api_view(["GET"])
def login_trend_view(request):
    days = _parse_days(request, 7)
    data = list(_login_trend_data(request.tenant_id, days))
    counts = {}
    for item in data:
        day = item["date"]
        if isinstance(day, datetime):
            day = day.date()
        counts[str(day)] = item["count"]
    start = tz.now().date() - timedelta(days=days - 1)
    trend = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        count = counts.get(str(day), 0)
        trend.append({"date": day.isoformat(), "total": count, "success": count, "fail": 0})
    return Response(success({"days": days, "trend": trend}))


@api_view(["GET"])
def login_distribution_view(request):
    qs = AuditLog.objects.filter(**_login_action_filter(), tenant_id=request.tenant_id)
    data = qs.values("action").annotate(count=Count("id")).order_by("-count")
    labels = {"auth.login": "密码登录", "admin.login": "管理员登录", "sms_login": "短信登录", "social_login": "社交登录", "superadmin.login": "超管登录"}
    total = sum(d["count"] for d in data) or 1
    items = {}
    for d in data:
        label = labels.get(d["action"], d["action"])
        items[label] = {"count": d["count"], "percentage": f"{(d['count'] / total * 100):.1f}%"}
    return Response(success({"items": items}))


@api_view(["GET"])
def user_growth_view(request):
    days = _parse_days(request, 30)
    start = datetime.now(tz.get_current_timezone()).date() - timedelta(days=days - 1)
    from django.db.models.functions import TruncDate
    data = (
        User.objects.filter(tenant_id=request.tenant_id, created_at__date__gte=start)
        .annotate(date=TruncDate("created_at"))
        .values("date")
        .annotate(new_users=Count("id"))
        .order_by("date")
    )
    return Response(success({
        "days": days,
        "trend": [{"date": d["date"].isoformat(), "new_users": d["new_users"]} for d in data],
        "current_total": User.objects.filter(tenant_id=request.tenant_id).count(),
    }))


@api_view(["GET"])
def user_type_distribution_view(request):
    qs = User.objects.filter(tenant_id=request.tenant_id)
    total = qs.count() or 1
    data = qs.values("user_type").annotate(count=Count("id")).order_by("-count")
    labels = {"internal": "内部用户", "external": "外部用户", "admin": "管理员"}
    items = {}
    for d in data:
        label = labels.get(d["user_type"], d["user_type"])
        items[label] = {"count": d["count"], "percentage": f"{(d['count'] / total * 100):.1f}%"}
    return Response(success({"items": items}))


@api_view(["GET"])
def active_users_view(request):
    from django.db.models.functions import TruncDate
    tenant_id = request.tenant_id
    today = datetime.now(tz.get_current_timezone()).date()
    yesterday = today - timedelta(days=1)

    def dau(date):
        return User.objects.filter(tenant_id=tenant_id, last_login__date=date).count()

    def active_7d(date):
        start = date - timedelta(days=6)
        return User.objects.filter(tenant_id=tenant_id, last_login__date__gte=start).count()

    dau_today = dau(today)
    dau_yesterday = dau(yesterday)
    avg_7d = sum(dau(today - timedelta(days=i)) for i in range(7)) / 7.0
    mau_current = User.objects.filter(
        tenant_id=tenant_id,
        last_login__month=today.month,
        last_login__year=today.year,
    ).count()
    last_month = today.replace(day=1) - timedelta(days=1)
    mau_last = User.objects.filter(
        tenant_id=tenant_id,
        last_login__month=last_month.month,
        last_login__year=last_month.year,
    ).count()
    total = User.objects.filter(tenant_id=tenant_id).count() or 1
    return Response(success({
        "dau": {"today": dau_today, "yesterday": dau_yesterday, "avg_7d": round(avg_7d, 1)},
        "mau": {"current_month": mau_current, "last_month": mau_last},
        "active_rate": f"{(dau_today / total * 100):.1f}%",
    }))


def _parse_days(request, default):
    days = request.GET.get("days", str(default))
    try:
        return max(1, min(365, int(days)))
    except ValueError:
        return default


# ======================== 用户管理 ========================


@api_view(["GET", "POST"])
def users_view(request):
    if request.method == "GET":
        search = request.GET.get("search", "").strip()
        status_filter = request.GET.get("status", "")
        is_staff_filter = request.GET.get("is_staff", "")
        tag_id = request.GET.get("tag_id", "").strip()
        page = int(request.GET.get("page", 1))
        page_size = int(request.GET.get("page_size", 20))

        qs = User.objects.filter(tenant_id=request.tenant_id)
        if search:
            qs = qs.filter(
                username__icontains=search
            ) | qs.filter(phone__icontains=search) | qs.filter(email__icontains=search)
        if status_filter in ("0", "1"):
            qs = qs.filter(status=int(status_filter))
        if is_staff_filter == "1":
            qs = qs.filter(is_staff=True)
        elif is_staff_filter == "0":
            qs = qs.filter(is_staff=False)
        if tag_id:
            from apps.tags.models import UserTagBinding
            qs = qs.filter(tag_bindings__tag_id=tag_id)

        total = qs.count()
        users = qs.prefetch_related("group_memberships__group").order_by("-created_at")[(page - 1) * page_size:page * page_size]
        return Response(success({
            "users": [_user_serialize(u) for u in users],
            "total": total,
            "page": page,
            "page_size": page_size,
        }))

    ser = AdminCreateUserSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data

    username = (data.get("username") or "").strip()
    if not username:
        if data.get("phone"):
            username = data["phone"]
        elif data.get("email"):
            username = data["email"].split("@")[0]
        else:
            username = "user_" + secrets.token_hex(4)

    if User.objects.filter(tenant_id=request.tenant_id, username=username).exists():
        return Response(error(ErrorCode.PARAM_INVALID, message="用户名已存在"), status=400)

    check_quota(Tenant.objects.get(id=request.tenant_id), "max_users")

    password = data.get("password") or secrets.token_hex(8)

    user = User.objects.create(
        tenant_id=request.tenant_id,
        user_type=data["user_type"],
        username=username,
        nickname=data.get("nickname"),
        email=data.get("email"),
        phone=data.get("phone"),
        department=data.get("department"),
        is_staff=data.get("is_staff", False),
    )
    user.set_password(password)
    user.save(update_fields=["password"])
    result = _user_serialize(user)
    result["_generated_username"] = username
    result["_generated_password"] = password
    return Response(success(result), status=201)


@api_view(["GET", "PUT", "DELETE"])
def user_detail_view(request, user_id):
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    if request.method == "GET":
        return Response(success(_user_serialize(user)))

    if request.method == "DELETE":
        username = user.username
        user.delete()
        AuditLog.objects.create(
            tenant_id=request.tenant_id,
            actor_id=request.user_id,
            actor_name=request.user.username,
            action="admin.user.delete",
            resource_type="user",
            resource_id=user_id,
            detail={"username": username},
        )
        return Response(success())

    ser = AdminUpdateUserSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    for field, value in ser.validated_data.items():
        if value is not None:
            setattr(user, field, value)
    user.save(update_fields=ser.validated_data.keys())
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.update",
        resource_type="user",
        resource_id=user_id,
        detail=ser.validated_data,
    )
    return Response(success(_user_serialize(user)))


@api_view(["GET", "PUT"])
def user_roles_view(request, user_id):
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    if request.method == "GET":
        roles = user.roles.all()
        return Response(success({
            "role_ids": [r.id for r in roles],
            "roles": [{"id": r.id, "name": r.name, "code": r.code} for r in roles],
        }))

    if request.method == "PUT":
        role_ids = request.data.get("role_ids", [])
        if not isinstance(role_ids, list):
            return Response(error(ErrorCode.PARAM_INVALID, message="role_ids必须是数组"), status=400)

        if role_ids:
            valid_roles = Role.objects.filter(id__in=role_ids, tenant_id=request.tenant_id)
            user.roles.set(valid_roles)
        else:
            user.roles.clear()

        AuditLog.objects.create(
            tenant_id=request.tenant_id,
            actor_id=request.user_id,
            actor_name=request.user.username,
            action="admin.user.update",
            resource_type="user",
            resource_id=user_id,
            detail={"role_ids": role_ids},
        )
        return Response(success({
            "role_ids": [r.id for r in user.roles.all()],
            "roles": [{"id": r.id, "name": r.name, "code": r.code} for r in user.roles.all()],
        }))


@api_view(["GET", "PUT"])
def user_profile_view(request, user_id):
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    profile, created = UserProfile.objects.get_or_create(user=user)

    if request.method == "GET":
        return Response(success({
            "id": profile.id,
            "avatar": profile.avatar,
            "real_name": profile.real_name,
            "gender": profile.gender,
            "birthday": profile.birthday.isoformat() if profile.birthday else None,
            "id_card": profile.id_card,
            "nationality": profile.nationality,
            "address": profile.address,
            "zip_code": profile.zip_code,
            "emergency_contact": profile.emergency_contact,
            "emergency_phone": profile.emergency_phone,
            "job_title": profile.job_title,
            "company": profile.company,
            "employee_id": profile.employee_id,
            "hire_date": profile.hire_date.isoformat() if profile.hire_date else None,
            "work_email": profile.work_email,
            "work_phone": profile.work_phone,
            "wechat": profile.wechat,
            "qq": profile.qq,
            "weibo": profile.weibo,
            "bio": profile.bio,
            "interests": profile.interests,
            "tags": profile.tags,
            "extra_data": profile.extra_data,
            "created_at": profile.created_at.isoformat() if profile.created_at else None,
            "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
        }))

    if request.method == "PUT":
        data = request.data
        fields = [
            "avatar", "real_name", "gender", "birthday", "id_card", "nationality",
            "address", "zip_code", "emergency_contact", "emergency_phone",
            "job_title", "company", "employee_id", "hire_date", "work_email", "work_phone",
            "wechat", "qq", "weibo", "bio", "interests", "tags", "extra_data",
        ]
        update_fields = []
        for field in fields:
            if field in data:
                value = data[field]
                if field in ("birthday", "hire_date") and value:
                    from django.utils.dateparse import parse_date
                    value = parse_date(value)
                setattr(profile, field, value)
                update_fields.append(field)
        
        if update_fields:
            profile.save(update_fields=update_fields)
            AuditLog.objects.create(
                tenant_id=request.tenant_id,
                actor_id=request.user_id,
                actor_name=request.user.username,
                action="admin.user.profile.update",
                resource_type="user",
                resource_id=user_id,
                detail={k: v for k, v in data.items() if k in update_fields},
            )
        
        return Response(success({"profile_id": profile.id}))


@api_view(["PATCH", "POST"])
def user_status_view(request, user_id):
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    ser = AdminUserStatusSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    old_status = user.status
    user.status = ser.validated_data["status"]
    user.save(update_fields=["status"])
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.status",
        resource_type="user",
        resource_id=user_id,
        detail={"old_status": old_status, "new_status": user.status},
    )
    return Response(success(_user_serialize(user)))


def _generate_random_password(length=12):
    """生成随机密码：保证含大写、小写、数字、符号各至少1个。"""
    import secrets as py_secrets
    import string

    symbols = "!@#$%^&*"
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, symbols]
    chars = [py_secrets.choice(pool) for pool in pools]
    all_chars = string.ascii_letters + string.digits + symbols
    chars += [py_secrets.choice(all_chars) for _ in range(length - len(chars))]
    py_secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


@api_view(["POST"])
def user_reset_password_view(request, user_id):
    """管理员重置用户密码：服务端生成随机密码，置强制改密标志。

    随机密码仅在本次响应中返回一次，用户下次登录必须修改密码。
    """
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    new_password = _generate_random_password()
    user.set_password(new_password)
    user.must_change_password = True
    user.save(update_fields=["password", "must_change_password"])
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.reset_password",
        resource_type="user",
        resource_id=user_id,
        detail={"must_change_password": True},
    )
    return Response(success({
        "password": new_password,
        "must_change_password": True,
    }))


# ======================== 应用管理 ========================


@api_view(["GET", "POST"])
def apps_view(request):
    if request.method == "GET":
        search = request.GET.get("search", "").strip()
        status_filter = request.GET.get("status", "")
        page = int(request.GET.get("page", 1))
        page_size = int(request.GET.get("page_size", 20))

        qs = _admin_app_queryset(Application.objects.filter(tenant_id=request.tenant_id))
        if search:
            qs = qs.filter(name__icontains=search)
        if status_filter in ("true", "false"):
            qs = qs.filter(status=(status_filter == "true"))

        total = qs.count()
        apps = list(
            qs.prefetch_related("group_bindings__group").order_by("-created_at")[
                (page - 1) * page_size:page * page_size
            ]
        )
        secret_meta = _app_secret_metadata([a.id for a in apps])
        return Response(success({
            "apps": [_app_serialize(a, secret_meta.get(a.id)) for a in apps],
            "total": total,
            "page": page,
            "page_size": page_size,
        }))

    ser = AdminCreateAppSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    app_key = hashlib.sha256(secrets.token_bytes(32)).hexdigest()[:32]
    app_secret = secrets.token_hex(32)

    url_err = _check_registration_urls(data.get("cors_origins"), data)
    if url_err:
        return Response(error(ErrorCode.PARAM_INVALID, message=url_err), status=400)
    pwd_err = _check_password_change_page(
        data.get("password_change_mode") or "builtin",
        data.get("password_change_page_url"),
        data.get("cors_origins"),
    )
    if pwd_err:
        return Response(error(ErrorCode.PARAM_INVALID, message=pwd_err), status=400)

    check_quota(Tenant.objects.get(id=request.tenant_id), "max_apps")

    app = Application.objects.create(
        tenant_id=request.tenant_id,
        name=data["name"],
        app_key=app_key,
        app_secret=app_secret,
        callback_urls=data.get("callback_urls") or [],
        cors_origins=data.get("cors_origins") or [],
        default_access_user_types=data.get("default_access_user_types"),
        registration_page_url=data.get("registration_page_url") or "",
        registration_success_url=data.get("registration_success_url") or "",
        webhook_url=data.get("webhook_url") or "",
        password_change_mode=data.get("password_change_mode") or "builtin",
        password_change_page_url=data.get("password_change_page_url") or "",
    )
    result = _app_serialize(app)
    result["app_secret"] = app_secret

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.app.create",
        resource_type="application",
        resource_id=app.id,
        detail={"name": data["name"]},
    )
    return apply_no_store(Response(success(result), status=201))


@api_view(["GET", "PUT"])
def app_detail_view(request, app_id):
    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    if request.method == "GET":
        return Response(success(_app_serialize(app)))

    ser = AdminUpdateAppSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    role_ids = data.pop("role_ids", None)

    # 三个注册页地址：以合并后的跨域/页面对接域白名单校验（本次未传 cors_origins 则用现有值）
    merged_cors_origins = data.get("cors_origins") if "cors_origins" in data else app.cors_origins
    url_err = _check_registration_urls(merged_cors_origins, data)
    if url_err:
        return Response(error(ErrorCode.PARAM_INVALID, message=url_err), status=400)
    merged_pwd_mode = data.get("password_change_mode", app.password_change_mode)
    merged_pwd_url = data["password_change_page_url"] if "password_change_page_url" in data else app.password_change_page_url
    pwd_err = _check_password_change_page(merged_pwd_mode, merged_pwd_url, merged_cors_origins)
    if pwd_err:
        return Response(error(ErrorCode.PARAM_INVALID, message=pwd_err), status=400)

    # 未落库用户策略与默认用户类型合并校验
    merged_policy = data["unpersisted_user_policy"] if data.get("unpersisted_user_policy") is not None \
        else app.unpersisted_user_policy
    merged_access_types = data["default_access_user_types"] if data.get("default_access_user_types") is not None \
        else (app.default_access_user_types or [])
    if merged_policy == "pass_without_persist" and "external" not in (merged_access_types or []):
        return Response(
            error(ErrorCode.PARAM_INVALID, message="开启登录放行不落库前请先开放外部用户"),
            status=400,
        )

    # 企业微信自动落库用户组：必须为当前租户启用中的用户组，去重后保存
    if data.get("wechat_work_auto_group_ids") is not None:
        from apps.users.models import UserGroup
        group_ids = list(dict.fromkeys(data["wechat_work_auto_group_ids"]))
        valid_ids = set(
            UserGroup.objects.filter(
                tenant_id=request.tenant_id, id__in=group_ids, status=True,
            ).values_list("id", flat=True)
        )
        invalid_ids = [gid for gid in group_ids if gid not in valid_ids]
        if invalid_ids:
            return Response(
                error(
                    ErrorCode.PARAM_INVALID,
                    message=f"企业微信自动落库用户组不存在、已禁用或不属于当前租户：{invalid_ids}",
                ),
                status=400,
            )
        data["wechat_work_auto_group_ids"] = group_ids

    # 同一租户内同一企业微信 (CorpID, AgentId) 组合只能配置在一个应用下
    merged_corpid = data["wechat_work_corpid"] if "wechat_work_corpid" in data else app.wechat_work_corpid
    merged_corpid = (merged_corpid or "").strip() or None
    merged_agentid = data["wechat_work_agentid"] if "wechat_work_agentid" in data else app.wechat_work_agentid
    merged_agentid = (merged_agentid or "").strip() or None
    if merged_corpid and Application.objects.filter(
        tenant_id=request.tenant_id,
        wechat_work_corpid=merged_corpid,
        wechat_work_agentid=merged_agentid,
    ).exclude(id=app.id).exists():
        return Response(
            error(
                ErrorCode.PARAM_INVALID,
                message="该企业微信 CorpID 与 AgentId 组合已被当前租户的其他应用配置",
            ),
            status=400,
        )

    update_fields = []
    for field, value in data.items():
        if value is None:
            continue
        if field in ("wechat_mp_app_secret", "wechat_web_app_secret", "wechat_work_secret") and value in ("", "***"):
            continue
        setattr(app, field, value)
        update_fields.append(field)

    if update_fields:
        try:
            app.save(update_fields=update_fields)
        except IntegrityError:
            return Response(
                error(
                    ErrorCode.PARAM_INVALID,
                    message="该企业微信 CorpID 与 AgentId 组合已被当前租户的其他应用配置",
                ),
                status=400,
            )

    if role_ids is not None:
        from apps.rbac.models import AppRoleBinding
        # 角色必须属于当前租户，避免跨租户绑定带来权限提升
        valid_ids = set(Role.objects.filter(id__in=role_ids, tenant_id=request.tenant_id).values_list("id", flat=True))
        invalid_ids = [rid for rid in role_ids if rid not in valid_ids]
        if invalid_ids:
            return Response(
                error(ErrorCode.PARAM_INVALID, message="以下角色不存在或不属于当前租户：%s" % invalid_ids),
                status=400,
            )
        AppRoleBinding.objects.filter(app=app).delete()
        for rid in role_ids:
            AppRoleBinding.objects.create(app=app, role_id=rid)

    audit_detail = dict(ser.validated_data)
    for secret_field in ("wechat_mp_app_secret", "wechat_web_app_secret", "wechat_work_secret"):
        if secret_field in audit_detail:
            audit_detail[secret_field] = "***"
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.app.update",
        resource_type="application",
        resource_id=app_id,
        detail=audit_detail,
    )
    return Response(success(_app_serialize(app)))


@api_view(["PATCH", "POST"])
def app_status_view(request, app_id):
    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    ser = AdminAppStatusSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    app.status = ser.validated_data["status"]
    app.save(update_fields=["status"])
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.app.status",
        resource_type="application",
        resource_id=app_id,
        detail={"new_status": app.status},
    )
    return Response(success(_app_serialize(app)))


@api_view(["GET"])
def app_secret_view(request, app_id):
    """查看应用密钥（只读，不重新生成）；旧密钥无法解密时提示重新生成"""
    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    decrypt_failed = False
    try:
        secret_value = app.app_secret
    except SecretDecryptionError:
        secret_value = ""
        decrypt_failed = True
    return apply_no_store(Response(success({
        "app_id": app.id,
        "app_secret": secret_value,
        "decrypt_failed": decrypt_failed,
    })))


@api_view(["POST"])
def app_regenerate_secret_view(request, app_id):
    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    app_secret = secrets.token_hex(32)
    app.app_secret = app_secret
    app.save(update_fields=["app_secret"])
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.app.regenerate_secret",
        resource_type="application",
        resource_id=app_id,
    )
    return apply_no_store(Response(success({"app_id": app.id, "app_secret": app_secret})))


# ======================== 用户组与准入 ========================

MAX_APP_GROUPS = 20


def _user_group_serialize(group, member_count=None, app_count=None):
    return {
        "id": group.id,
        "uuid": str(group.uuid),
        "name": group.name,
        "code": group.code,
        "description": group.description,
        "status": group.status,
        "member_count": (
            member_count if member_count is not None
            else group.members.count()
        ),
        "app_count": (
            app_count if app_count is not None
            else group.app_bindings.count()
        ),
        "created_at": group.created_at.isoformat() if group.created_at else None,
        "updated_at": group.updated_at.isoformat() if group.updated_at else None,
    }


@api_view(["GET", "POST"])
def user_groups_view(request):
    from apps.users.models import UserGroup

    if request.method == "GET":
        keyword = (request.GET.get("keyword") or request.GET.get("search") or "").strip()
        status_filter = request.GET.get("status", "")
        page = max(int(request.GET.get("page", 1) or 1), 1)
        page_size = min(max(int(request.GET.get("page_size", 20) or 20), 1), 100)

        qs = UserGroup.objects.filter(tenant_id=request.tenant_id)
        if keyword:
            qs = qs.filter(Q(name__icontains=keyword) | Q(code__icontains=keyword))
        if status_filter in ("true", "false"):
            qs = qs.filter(status=(status_filter == "true"))

        total = qs.count()
        groups = qs.annotate(
            member_count=Count("members", distinct=True),
            app_count=Count("app_bindings", distinct=True),
        ).order_by("-created_at")[(page - 1) * page_size:page * page_size]
        return Response(success({
            "items": [
                _user_group_serialize(g, g.member_count, g.app_count) for g in groups
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }))

    ser = AdminUserGroupSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    name = data["name"].strip()
    if not name:
        return Response(error(ErrorCode.PARAM_INVALID, message="组名称不能为空"), status=400)
    if UserGroup.objects.filter(tenant_id=request.tenant_id, name=name).exists():
        return Response(error(ErrorCode.PARAM_INVALID, message="同一租户下组名称已存在"), status=400)

    group = UserGroup.objects.create(
        tenant_id=request.tenant_id,
        name=name,
        code=(data.get("code") or "").strip(),
        description=(data.get("description") or "").strip(),
        status=data.get("status", True),
    )
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user_group.create",
        resource_type="user_group",
        resource_id=group.id,
        detail={"name": group.name},
    )
    return Response(success(_user_group_serialize(group, 0, 0)), status=201)


@api_view(["GET", "PATCH", "DELETE"])
def user_group_detail_view(request, group_id):
    from apps.users.models import UserGroup

    group = UserGroup.objects.filter(id=group_id, tenant_id=request.tenant_id).first()
    if group is None:
        return Response(error(ErrorCode.USER_NOT_FOUND, message="用户组不存在"), status=404)

    if request.method == "GET":
        return Response(success(_user_group_serialize(group)))

    if request.method == "DELETE":
        detail = {
            "name": group.name,
            "member_count": group.members.count(),
            "bound_app_ids": list(group.app_bindings.values_list("app_id", flat=True)),
        }
        group.delete()
        AuditLog.objects.create(
            tenant_id=request.tenant_id,
            actor_id=request.user_id,
            actor_name=request.user.username,
            action="admin.user_group.delete",
            resource_type="user_group",
            resource_id=group_id,
            detail=detail,
        )
        return Response(success())

    ser = AdminUserGroupUpdateSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    changed = []
    if "name" in data:
        name = data["name"].strip()
        if not name:
            return Response(error(ErrorCode.PARAM_INVALID, message="组名称不能为空"), status=400)
        if UserGroup.objects.filter(
            tenant_id=request.tenant_id, name=name
        ).exclude(id=group.id).exists():
            return Response(error(ErrorCode.PARAM_INVALID, message="同一租户下组名称已存在"), status=400)
        group.name = name
        changed.append("name")
    if "code" in data:
        group.code = (data.get("code") or "").strip()
        changed.append("code")
    if "description" in data:
        group.description = (data.get("description") or "").strip()
        changed.append("description")
    if "status" in data:
        group.status = data["status"]
        changed.append("status")

    if not changed:
        return Response(error(ErrorCode.PARAM_MISSING, message="缺少需要修改的配置项"), status=400)

    group.save(update_fields=changed + ["updated_at"])
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user_group.update",
        resource_type="user_group",
        resource_id=group.id,
        detail={"changed": changed},
    )
    return Response(success(_user_group_serialize(group)))


@api_view(["GET", "PUT"])
def user_group_members_view(request, group_id):
    from apps.users.models import UserGroup, UserGroupMember

    group = UserGroup.objects.filter(id=group_id, tenant_id=request.tenant_id).first()
    if group is None:
        return Response(error(ErrorCode.USER_NOT_FOUND, message="用户组不存在"), status=404)

    if request.method == "GET":
        keyword = (request.GET.get("keyword") or "").strip()
        page = max(int(request.GET.get("page", 1) or 1), 1)
        page_size = min(max(int(request.GET.get("page_size", 20) or 20), 1), 100)

        bindings = UserGroupMember.objects.filter(group=group).select_related("user")
        if keyword:
            bindings = bindings.filter(
                Q(user__username__icontains=keyword)
                | Q(user__nickname__icontains=keyword)
                | Q(user__phone__icontains=keyword)
            )
        total = bindings.count()
        items = bindings.order_by("-created_at")[(page - 1) * page_size:page * page_size]
        return Response(success({
            "items": [
                {
                    "user_id": b.user_id,
                    "username": b.user.username,
                    "nickname": b.user.nickname,
                    "user_type": b.user.user_type,
                    "phone": b.user.phone,
                    "status": b.user.status,
                    "joined_at": b.created_at.isoformat() if b.created_at else None,
                }
                for b in items
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }))

    ser = AdminUserGroupMembersSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    user_ids = list(dict.fromkeys(ser.validated_data["user_ids"]))
    valid_users = User.objects.filter(id__in=user_ids, tenant_id=request.tenant_id)
    valid_ids = set(valid_users.values_list("id", flat=True))
    invalid_ids = [uid for uid in user_ids if uid not in valid_ids]
    if invalid_ids:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="以下用户不存在或不属于当前租户：%s" % invalid_ids),
            status=400,
        )

    old_ids = set(group.members.values_list("user_id", flat=True))
    new_ids = set(user_ids)
    added = sorted(new_ids - old_ids)
    removed = sorted(old_ids - new_ids)

    UserGroupMember.objects.filter(group=group).exclude(user_id__in=new_ids).delete()
    for uid in added:
        UserGroupMember.objects.create(group=group, user_id=uid)

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user_group.members_update",
        resource_type="user_group",
        resource_id=group.id,
        detail={"added": added, "removed": removed},
    )
    return Response(success({
        "group_id": group.id,
        "member_count": len(new_ids),
        "added": added,
        "removed": removed,
    }))


@api_view(["GET", "PUT"])
def app_groups_view(request, app_id):
    from apps.users.access import is_open_app
    from apps.users.models import AppGroupBinding, UserGroup

    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    if request.method == "GET":
        group_ids = list(app.group_bindings.values_list("group_id", flat=True))
        return Response(success({
            "app_id": app.id,
            "group_ids": group_ids,
            "group_mode": ("external" not in (app.default_access_user_types or [])) and bool(group_ids),
            "open_app": is_open_app(app),
        }))

    ser = AdminAppGroupsSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    group_ids = list(dict.fromkeys(ser.validated_data["group_ids"]))
    if len(group_ids) > MAX_APP_GROUPS:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="单个应用最多绑定 %d 个用户组" % MAX_APP_GROUPS),
            status=400,
        )

    valid_ids = set(
        UserGroup.objects.filter(
            id__in=group_ids, tenant_id=request.tenant_id
        ).values_list("id", flat=True)
    )
    invalid_ids = [gid for gid in group_ids if gid not in valid_ids]
    if invalid_ids:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="以下用户组不存在或不属于当前租户：%s" % invalid_ids),
            status=400,
        )

    old_ids = set(app.group_bindings.values_list("group_id", flat=True))
    new_ids = set(group_ids)
    added = sorted(new_ids - old_ids)
    removed = sorted(old_ids - new_ids)

    AppGroupBinding.objects.filter(app=app).exclude(group_id__in=new_ids).delete()
    for gid in added:
        AppGroupBinding.objects.create(app=app, group_id=gid)

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.app.groups_update",
        resource_type="application",
        resource_id=app.id,
        detail={"added": added, "removed": removed},
    )
    final_group_ids = list(app.group_bindings.values_list("group_id", flat=True))
    return Response(success({
        "app_id": app.id,
        "group_ids": final_group_ids,
        "group_mode": ("external" not in (app.default_access_user_types or [])) and bool(final_group_ids),
        "open_app": is_open_app(app),
    }))


@api_view(["GET"])
def app_access_diagnosis_view(request, app_id):
    """准入诊断：回答某用户能否访问该应用、原因与命中的组。"""
    from apps.users.access import evaluate_app_access, is_group_mode
    from apps.users.models import UserGroupMember

    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    user_id = request.GET.get("user_id")
    if not user_id:
        return Response(error(ErrorCode.PARAM_MISSING, message="缺少 user_id"), status=400)
    user = User.objects.filter(id=user_id, tenant_id=request.tenant_id).first()
    if user is None:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    allowed, reason, matched_group_id = evaluate_app_access(user, app)
    matched_group_data = None
    if matched_group_id:
        from apps.users.models import UserGroup
        group = UserGroup.objects.filter(id=matched_group_id).first()
        if group is not None:
            matched_group_data = {"id": group.id, "name": group.name}

    return Response(success({
        "app_id": app.id,
        "user_id": user.id,
        "username": user.username,
        "user_type": user.user_type,
        "allowed": allowed,
        "reason": reason,
        "group_mode": is_group_mode(app),
        "matched_group": matched_group_data,
        "user_group_ids": list(
            UserGroupMember.objects.filter(
                user=user, group__tenant_id=user.tenant_id
            ).values_list("group_id", flat=True)
        ),
    }))


# ======================== 角色权限 ========================


@api_view(["GET"])
def permissions_view(request):
    perms = ApiPermission.objects.all().order_by("category", "code")
    return Response(success({
        "permissions": [
            {
                "id": p.id, "code": p.code, "name": p.name,
                "method": p.method, "path": p.path, "category": p.category,
                "description": p.description or "",
            }
            for p in perms
        ],
    }))


@api_view(["GET", "PUT"])
def tenant_sms_config_view(request):
    tenant = Tenant.objects.filter(id=request.tenant_id).first()
    if tenant is None:
        # 纯超管无租户上下文：GET 返回空配置（页面展示"未配置"），PUT 拒绝
        if request.method == "GET":
            return Response(success({
                "sms_provider": "",
                "sms_access_key_id": "",
                "sms_access_key_secret": "",
                "sms_sign_name": "",
                "sms_template_code": "",
            }))
        return Response(error(ErrorCode.PARAM_INVALID, message="租户不存在"), status=404)

    if request.method == "GET":
        return Response(success({
            "sms_provider": tenant.sms_provider or "",
            "sms_access_key_id": tenant.sms_access_key_id or "",
            "sms_access_key_secret": "***" if tenant.sms_access_key_secret else "",
            "sms_sign_name": tenant.sms_sign_name or "",
            "sms_template_code": tenant.sms_template_code or "",
        }))

    ser = AdminTenantSmsConfigSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    for field in ["sms_provider", "sms_access_key_id", "sms_sign_name", "sms_template_code"]:
        if field in data:
            setattr(tenant, field, data[field] or None)

    if "sms_access_key_secret" in data and data["sms_access_key_secret"] and data["sms_access_key_secret"] != "***":
        tenant.sms_access_key_secret = data["sms_access_key_secret"]

    tenant.save(update_fields=[
        "sms_provider", "sms_access_key_id", "sms_access_key_secret",
        "sms_sign_name", "sms_template_code",
    ])

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.tenant.sms_config.update",
        resource_type="tenant",
        resource_id=tenant.id,
        detail={"sms_provider": tenant.sms_provider},
    )
    return Response(success({"sms_provider": tenant.sms_provider or ""}))


@api_view(["POST"])
def tenant_sms_config_test_view(request):
    try:
        tenant = Tenant.objects.get(id=request.tenant_id)
    except Tenant.DoesNotExist:
        return Response(error(ErrorCode.PARAM_INVALID, message="租户不存在"), status=404)

    phone = request.data.get("phone", "").strip()
    if not phone:
        return Response(error(ErrorCode.PARAM_INVALID, message="手机号不能为空"), status=400)

    from services.sms_service import generate_code, send_sms
    code = generate_code()
    ok, msg = send_sms(phone, code, tenant=tenant)

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.tenant.sms_config.test",
        resource_type="tenant",
        resource_id=tenant.id,
        detail={"phone": phone, "success": ok, "message": msg},
    )

    if ok:
        return Response(success({"phone": phone, "message": msg}))
    else:
        return Response(error(ErrorCode.SMS_SEND_FAILED, message=msg), status=500)


@api_view(["GET", "POST"])
def roles_view(request):
    if request.method == "GET":
        roles = Role.objects.filter(tenant_id=request.tenant_id).order_by("-created_at")
        return Response(success({"roles": [_role_serialize(r) for r in roles]}))

    ser = AdminCreateRoleSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    if Role.objects.filter(tenant_id=request.tenant_id, code=data["code"]).exists():
        return Response(error(ErrorCode.PARAM_INVALID, message="角色编码已存在"), status=400)

    role = Role.objects.create(
        tenant_id=request.tenant_id,
        name=data["name"],
        code=data["code"],
    )
    for pid in data.get("permission_ids", []):
        RolePermission.objects.get_or_create(role=role, permission_id=pid)

    pid_list = data.get("permission_ids", [])
    perm_names = list(ApiPermission.objects.filter(id__in=pid_list).values_list("name", flat=True))
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.role.create",
        resource_type="role",
        resource_id=role.id,
        detail={"name": data["name"], "code": data["code"], "permissions": perm_names},
    )
    return Response(success(_role_serialize(role)), status=201)


@api_view(["GET", "PUT"])
def role_detail_view(request, role_id):
    try:
        role = Role.objects.get(id=role_id, tenant_id=request.tenant_id)
    except Role.DoesNotExist:
        return Response(error(ErrorCode.PERMISSION_DENIED), status=404)

    if request.method == "GET":
        return Response(success(_role_serialize(role)))

    ser = AdminUpdateRoleSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    if "name" in ser.validated_data and ser.validated_data["name"]:
        role.name = ser.validated_data["name"]

    update_detail = {"name": ser.validated_data.get("name", role.name)}
    if "permission_ids" in ser.validated_data:
        role.permissions.clear()
        for pid in ser.validated_data["permission_ids"]:
            RolePermission.objects.get_or_create(role=role, permission_id=pid)
        pid_list = ser.validated_data["permission_ids"]
        perm_names = list(ApiPermission.objects.filter(id__in=pid_list).values_list("name", flat=True))
        update_detail["permissions"] = perm_names

    role.save(update_fields=["name"])
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.role.update",
        resource_type="role",
        resource_id=role_id,
        detail=update_detail,
    )
    return Response(success(_role_serialize(role)))


# ======================== 审计日志 ========================


SENSITIVE_DETAIL_KEYS = (
    "access_token", "refresh_token", "token", "password", "app_secret", "secret",
)


def _mask_sensitive_detail(value):
    """日志详情展示前脱敏：避免 access_token / password 等敏感值出现在列表与导出中"""
    if isinstance(value, dict):
        return {
            key: ("***" if key.lower() in SENSITIVE_DETAIL_KEYS else _mask_sensitive_detail(val))
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_mask_sensitive_detail(item) for item in value]
    return value


def _actor_info_map(logs):
    """按 actor_id 批量查询操作人账号与昵称，便于日志列表对照展示"""
    actor_ids = {log.actor_id for log in logs if log.actor_id}
    if not actor_ids:
        return {}
    return {
        user["id"]: user
        for user in User.objects.filter(id__in=actor_ids).values(
            "id", "username", "nickname"
        )
    }


def _serialize_audit_logs(logs, include_tenant=False):
    logs = list(logs)
    actor_map = _actor_info_map(logs)
    items = []
    for log in logs:
        actor = actor_map.get(log.actor_id, {})
        item = {
            "id": log.id,
            "actor_id": log.actor_id,
            "actor_name": log.actor_name,
            "actor_username": actor.get("username"),
            "actor_nickname": actor.get("nickname"),
            "action": log.action,
            "resource_type": log.resource_type,
            "resource_id": log.resource_id,
            "detail": _mask_sensitive_detail(log.detail),
            "ip_address": log.ip_address,
            "user_agent": log.user_agent,
            "created_at": log.created_at.isoformat() if log.created_at else None,
        }
        if include_tenant:
            item["tenant_id"] = log.tenant_id
            item["tenant_name"] = log.tenant.name if log.tenant else None
        items.append(item)
    return items


@api_view(["GET"])
def audit_logs_view(request):
    page = int(request.GET.get("page", 1))
    page_size = int(request.GET.get("page_size", 20))
    action = request.GET.get("action", "").strip()
    actor = request.GET.get("actor", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()

    qs = AuditLog.objects.filter(tenant_id=request.tenant_id)
    if action:
        qs = qs.filter(action__icontains=action)
    if actor:
        qs = qs.filter(actor_name__icontains=actor)
    if date_from:
        qs = qs.filter(created_at__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__lte=date_to + " 23:59:59")

    total = qs.count()
    logs = qs.order_by("-created_at")[(page - 1) * page_size : page * page_size]
    return Response(success({
        "logs": _serialize_audit_logs(logs),
        "total": total,
        "page": page,
        "page_size": page_size,
    }))


def superadmin_audit_log(request, action, resource_type=None, resource_id=None, detail=None):
    """
    记录超级管理员操作日志
    """
    ip_address = request.META.get('REMOTE_ADDR', '')
    user_agent = request.META.get('HTTP_USER_AGENT', '')
    AuditLog.objects.create(
        tenant=None,
        actor_name=getattr(request, 'superadmin_username', 'unknown'),
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        detail=detail,
        ip_address=ip_address,
        user_agent=user_agent,
    )


@api_view(["GET"])
def superadmin_global_stats(request):
    """
    全局统计数据（超级管理员）
    """
    from django.db.models import Count, Sum
    from apps.applications.models import Application, AppApiCallStat

    total_tenants = Tenant.objects.count()
    active_tenants = Tenant.objects.filter(status=True).count()
    total_users = User.objects.count()
    active_users = User.objects.filter(status=1).count()
    total_apps = Application.objects.count()
    active_apps = Application.objects.filter(status=True).count()
    total_roles = Role.objects.count()

    tenant_stats = Tenant.objects.annotate(
        user_count=Count('user', distinct=True),
        app_count=Count('application', distinct=True),
    ).values('id', 'uuid', 'name', 'slug', 'status', 'user_count', 'app_count', 'created_at')

    today = tz.now().date()
    seven_days_ago = today - timedelta(days=6)
    app_call_stats = (
        AppApiCallStat.objects.filter(call_date__gte=seven_days_ago)
        .values("app_id", "app__name", "app__tenant__name")
        .annotate(total_calls=Sum("call_count"))
        .order_by("-total_calls")[:10]
    )
    app_stats = [
        {
            "app_id": s["app_id"],
            "app_name": s["app__name"],
            "tenant_name": s["app__tenant__name"],
            "call_count_7d": s["total_calls"],
        }
        for s in app_call_stats
    ]

    return Response(success({
        "total_tenants": total_tenants,
        "active_tenants": active_tenants,
        "total_users": total_users,
        "active_users": active_users,
        "total_apps": total_apps,
        "active_apps": active_apps,
        "total_roles": total_roles,
        "tenant_stats": [
            {
                "id": t["id"],
                "uuid": str(t["uuid"]) if t["uuid"] else None,
                "name": t["name"], "slug": t["slug"],
                "status": t["status"], "user_count": t["user_count"],
                "app_count": t["app_count"],
                "created_at": t["created_at"].isoformat() if t["created_at"] else None,
            }
            for t in tenant_stats
        ],
        "app_stats": app_stats,
    }))


def _superadmin_tenant_admin_username(tenant) -> str:
    """租户管理员用户名（取该租户最早创建的管理员账号）"""
    admin = (
        User.objects.filter(tenant=tenant, is_staff=True)
        .order_by("id")
        .only("username")
        .first()
    )
    return admin.username if admin else ""


def _superadmin_tenant_quota_usage(tenant) -> dict:
    """租户配额用量概览（供超管租户列表/详情展示）"""
    overview = get_tenant_quota_overview(tenant)
    return {
        "apps": overview["apps"],
        "users": overview["users"],
        "daily_api_calls": overview["daily_api_calls"],
        "daily_sms": overview["daily_sms"],
    }


@api_view(["GET", "POST"])
def superadmin_tenants_view(request):
    """
    租户列表和创建（超级管理员）
    """
    if request.method == "GET":
        search = request.GET.get("search", "").strip()
        status_filter = request.GET.get("status", "")
        page = int(request.GET.get("page", 1))
        page_size = int(request.GET.get("page_size", 20))

        qs = Tenant.objects.all()
        if search:
            qs = qs.filter(name__icontains=search) | qs.filter(slug__icontains=search)
        if status_filter in ["true", "false"]:
            qs = qs.filter(status=(status_filter == "true"))

        total = qs.count()
        tenants = qs.order_by("-created_at")[(page - 1) * page_size : page * page_size]

        tenant_items = []
        for t in tenants:
            quota_usage = _superadmin_tenant_quota_usage(t)
            tenant_items.append({
                "id": t.id, "uuid": str(t.uuid), "name": t.name,
                "slug": t.slug, "status": t.status,
                "source": t.source,
                "contact_email": t.contact_email,
                "contact_phone": t.contact_phone,
                "admin_username": _superadmin_tenant_admin_username(t),
                "user_count": quota_usage["users"]["used"],
                "app_count": quota_usage["apps"]["used"],
                "quota_usage": quota_usage,
                "suspend_reason": t.suspend_reason,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            })

        return Response(success({
            "tenants": tenant_items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }))

    ser = SuperAdminCreateTenantSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    if Tenant.objects.filter(slug=data["slug"]).exists():
        return Response(error(ErrorCode.PARAM_INVALID, message="租户标识已存在"), status=400)

    tenant = Tenant.objects.create(**data)
    superadmin_audit_log(request, "superadmin.tenant.create", "tenant", tenant.id, data)

    return Response(success({
        "id": tenant.id,
        "uuid": str(tenant.uuid),
        "name": tenant.name,
        "slug": tenant.slug,
        "status": tenant.status,
        "created_at": tenant.created_at.isoformat() if tenant.created_at else None,
    }), status=201)


@api_view(["GET", "PUT", "DELETE", "POST"])
def superadmin_tenant_detail_view(request, tenant_id):
    """
    租户详情、更新、删除（超级管理员）
    """
    try:
        tenant = Tenant.objects.get(id=tenant_id)
    except Tenant.DoesNotExist:
        return Response(error(ErrorCode.PARAM_INVALID, message="租户不存在"), status=404)

    if request.method == "GET":
        quota_usage = _superadmin_tenant_quota_usage(tenant)
        return Response(success({
            "id": tenant.id,
            "uuid": str(tenant.uuid),
            "name": tenant.name,
            "slug": tenant.slug,
            "status": tenant.status,
            "source": tenant.source,
            "contact_email": tenant.contact_email,
            "contact_phone": tenant.contact_phone,
            "admin_username": _superadmin_tenant_admin_username(tenant),
            "user_count": quota_usage["users"]["used"],
            "app_count": quota_usage["apps"]["used"],
            "quota_usage": quota_usage,
            "quota_overrides": tenant.quota_overrides,
            "suspend_reason": tenant.suspend_reason,
            "terms_version": tenant.terms_version,
            "registered_ip": tenant.registered_ip,
            "created_at": tenant.created_at.isoformat() if tenant.created_at else None,
            "updated_at": tenant.updated_at.isoformat() if tenant.updated_at else None,
        }))

    if request.method == "DELETE":
        tenant.delete()
        superadmin_audit_log(request, "superadmin.tenant.delete", "tenant", tenant_id)
        return Response(success())

    ser = SuperAdminUpdateTenantSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    for field, value in ser.validated_data.items():
        if value is not None:
            setattr(tenant, field, value)
    tenant.save(update_fields=ser.validated_data.keys())
    superadmin_audit_log(request, "superadmin.tenant.update", "tenant", tenant_id, ser.validated_data)

    return Response(success({
        "id": tenant.id,
        "uuid": str(tenant.uuid),
        "name": tenant.name,
        "slug": tenant.slug,
        "status": tenant.status,
        "updated_at": tenant.updated_at.isoformat() if tenant.updated_at else None,
    }))


@api_view(["POST"])
def superadmin_tenant_suspend_view(request, tenant_id):
    """
    暂停租户（超级管理员）：停用租户并撤销该租户全部活跃会话
    """
    if not getattr(request, "is_superadmin", False):
        return Response(error(ErrorCode.PERMISSION_DENIED), status=403)
    try:
        tenant = Tenant.objects.get(id=tenant_id)
    except Tenant.DoesNotExist:
        return Response(error(ErrorCode.PARAM_INVALID, message="租户不存在"), status=404)

    reason = str(request.data.get("reason") or "").strip()[:255]
    tenant.status = False
    tenant.suspend_reason = reason
    tenant.save(update_fields=["status", "suspend_reason", "updated_at"])

    try:
        revoked_sessions = revoke_tenant_sessions(tenant.id)
    except CacheUnavailableError:
        return Response(error(ErrorCode.INTERNAL_ERROR), status=503)

    superadmin_audit_log(request, "superadmin.tenant.suspend", "tenant", tenant_id, {
        "tenant_name": tenant.name,
        "reason": reason,
        "revoked_sessions": revoked_sessions,
    })

    return Response(success({
        "id": tenant.id,
        "name": tenant.name,
        "status": tenant.status,
        "suspend_reason": tenant.suspend_reason,
        "revoked_sessions": revoked_sessions,
    }))


@api_view(["POST"])
def superadmin_tenant_resume_view(request, tenant_id):
    """
    恢复租户（超级管理员）：重新启用租户并清空停用原因
    """
    if not getattr(request, "is_superadmin", False):
        return Response(error(ErrorCode.PERMISSION_DENIED), status=403)
    try:
        tenant = Tenant.objects.get(id=tenant_id)
    except Tenant.DoesNotExist:
        return Response(error(ErrorCode.PARAM_INVALID, message="租户不存在"), status=404)

    tenant.status = True
    tenant.suspend_reason = ""
    tenant.save(update_fields=["status", "suspend_reason", "updated_at"])

    superadmin_audit_log(request, "superadmin.tenant.resume", "tenant", tenant_id, {
        "tenant_name": tenant.name,
    })

    return Response(success({
        "id": tenant.id,
        "name": tenant.name,
        "status": tenant.status,
        "suspend_reason": tenant.suspend_reason,
    }))


@api_view(["GET"])
def superadmin_audit_logs_view(request):
    """
    全局审计日志（超级管理员）
    """
    page = int(request.GET.get("page", 1))
    page_size = int(request.GET.get("page_size", 20))
    action = request.GET.get("action", "").strip()
    actor = request.GET.get("actor", "").strip()
    tenant_id = request.GET.get("tenant_id", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()

    qs = AuditLog.objects.all()
    if action:
        qs = qs.filter(action__icontains=action)
    if actor:
        qs = qs.filter(actor_name__icontains=actor)
    if tenant_id:
        qs = qs.filter(tenant_id=tenant_id)
    if date_from:
        qs = qs.filter(created_at__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__lte=date_to + " 23:59:59")

    total = qs.count()
    logs = qs.order_by("-created_at")[(page - 1) * page_size : page * page_size]

    return Response(success({
        "logs": _serialize_audit_logs(logs, include_tenant=True),
        "total": total,
        "page": page,
        "page_size": page_size,
    }))


# ======================== 全局配置展示（只读） ========================


def _safe_setting(key, default="未配置"):
    return os.getenv(key, getattr(settings, key, default))


@api_view(["GET"])
def superadmin_platform_config(request):
    config_groups = [
        {
            "group": "邮件服务",
            "items": [
                {"key": "EMAIL_HOST", "value": _safe_setting("EMAIL_HOST"), "sensitive": False},
                {"key": "EMAIL_PORT", "value": _safe_setting("EMAIL_PORT", "25"), "sensitive": False},
                {"key": "EMAIL_HOST_USER", "value": _safe_setting("EMAIL_HOST_USER"), "sensitive": False},
                {"key": "EMAIL_HOST_PASSWORD", "value": "***", "sensitive": True},
                {"key": "EMAIL_USE_TLS", "value": _safe_setting("EMAIL_USE_TLS", "False"), "sensitive": False},
                {"key": "EMAIL_FROM_NAME", "value": _safe_setting("EMAIL_FROM_NAME"), "sensitive": False},
            ],
        },
        {
            "group": "短信服务",
            "items": [
                {"key": "SMS_PROVIDER", "value": os.getenv("SMS_PROVIDER", "未配置"), "sensitive": False},
                {"key": "SMS_ACCESS_KEY_ID", "value": os.getenv("SMS_ACCESS_KEY_ID", "未配置"), "sensitive": False},
                {"key": "SMS_ACCESS_KEY_SECRET", "value": "***", "sensitive": True},
                {"key": "SMS_SIGN_NAME", "value": os.getenv("SMS_SIGN_NAME", "未配置"), "sensitive": False},
                {"key": "SMS_TEMPLATE_CODE", "value": os.getenv("SMS_TEMPLATE_CODE", "未配置"), "sensitive": False},
            ],
        },
        {
            "group": "安全策略",
            "items": [
                {"key": "PASSWORD_MIN_LENGTH", "value": os.getenv("PASSWORD_MIN_LENGTH", "8"), "sensitive": False},
                {"key": "PASSWORD_MUST_HAVE_DIGIT", "value": os.getenv("PASSWORD_MUST_HAVE_DIGIT", "False"), "sensitive": False},
                {"key": "PASSWORD_MUST_HAVE_UPPER", "value": os.getenv("PASSWORD_MUST_HAVE_UPPER", "False"), "sensitive": False},
                {"key": "ACCOUNT_LOCKOUT_THRESHOLD", "value": os.getenv("ACCOUNT_LOCKOUT_THRESHOLD", "5"), "sensitive": False},
                {"key": "ACCOUNT_LOCKOUT_MINUTES", "value": os.getenv("ACCOUNT_LOCKOUT_MINUTES", "30"), "sensitive": False},
            ],
        },
        {
            "group": "Token 策略",
            "items": [
                {"key": "JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "value": _safe_setting("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "120"), "sensitive": False},
                {"key": "JWT_REFRESH_TOKEN_EXPIRE_DAYS", "value": _safe_setting("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "30"), "sensitive": False},
            ],
        },
        {
            "group": "限流配置",
            "items": [
                {"key": "RATE_LIMIT_IP_DEFAULT", "value": os.getenv("RATE_LIMIT_IP_DEFAULT", "60"), "sensitive": False},
                {"key": "RATE_LIMIT_APP_DEFAULT", "value": os.getenv("RATE_LIMIT_APP_DEFAULT", "1000"), "sensitive": False},
            ],
        },
        {
            "group": "SaaS 开放注册",
            "items": [
                {"key": "SAAS_SIGNUP_ENABLED", "value": str(_safe_setting("SAAS_SIGNUP_ENABLED", "False")), "sensitive": False},
                {"key": "SAAS_SIGNUP_CHANNELS", "value": str(_safe_setting("SAAS_SIGNUP_CHANNELS", "email")), "sensitive": False},
                {"key": "SAAS_SIGNUP_PHONE_REQUIRED", "value": "是" if is_platform_sms_configured() else "否", "sensitive": False},
                {"key": "SAAS_SIGNUP_CAPTCHA_ENABLED", "value": str(_safe_setting("SAAS_SIGNUP_CAPTCHA_ENABLED", "False")), "sensitive": False},
                {"key": "SAAS_SIGNUP_CODE_TTL", "value": str(_safe_setting("SAAS_SIGNUP_CODE_TTL", "600")), "sensitive": False},
                {"key": "SAAS_SIGNUP_CODE_COOLDOWN", "value": str(_safe_setting("SAAS_SIGNUP_CODE_COOLDOWN", "60")), "sensitive": False},
                {"key": "SAAS_SIGNUP_CODE_DAILY_LIMIT", "value": str(_safe_setting("SAAS_SIGNUP_CODE_DAILY_LIMIT", "10")), "sensitive": False},
                {"key": "SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT", "value": str(_safe_setting("SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT", "10")), "sensitive": False},
                {"key": "SAAS_SIGNUP_DAILY_SMS_TOTAL", "value": str(_safe_setting("SAAS_SIGNUP_DAILY_SMS_TOTAL", "1000")), "sensitive": False},
                {"key": "SAAS_SIGNUP_IP_DAILY_LIMIT", "value": str(_safe_setting("SAAS_SIGNUP_IP_DAILY_LIMIT", "5")), "sensitive": False},
                {"key": "SAAS_FREE_MAX_APPS", "value": str(_safe_setting("SAAS_FREE_MAX_APPS", "3")), "sensitive": False},
                {"key": "SAAS_FREE_MAX_USERS", "value": str(_safe_setting("SAAS_FREE_MAX_USERS", "100")), "sensitive": False},
                {"key": "SAAS_FREE_DAILY_API_CALLS", "value": str(_safe_setting("SAAS_FREE_DAILY_API_CALLS", "100000")), "sensitive": False},
                {"key": "SAAS_FREE_DAILY_SMS", "value": str(_safe_setting("SAAS_FREE_DAILY_SMS", "20")), "sensitive": False},
                {"key": "PLATFORM_TERMS_VERSION", "value": str(_safe_setting("PLATFORM_TERMS_VERSION", "v1.0")), "sensitive": False},
                {"key": "邮件服务状态", "value": "已配置" if is_email_configured() else "未配置", "sensitive": False},
                {"key": "平台短信状态", "value": "已配置" if is_platform_sms_configured() else "未配置", "sensitive": False},
            ],
        },
    ]
    return Response(success({"configs": config_groups}))


# ======================== 超级管理员模拟租户 ========================


@api_view(["POST"])
def superadmin_impersonate(request, tenant_id):
    try:
        tenant = Tenant.objects.get(id=tenant_id)
    except Tenant.DoesNotExist:
        return Response(error(ErrorCode.PARAM_INVALID, message="租户不存在"), status=404)

    if not getattr(request, "is_superadmin", False):
        return Response(error(ErrorCode.PERMISSION_DENIED), status=403)

    sid = new_session_id()
    claims = {
        "username": request.superadmin_username,
        "is_superadmin": True,
        "tenant_id": tenant.id,
        "impersonated": True,
        "impersonated_tenant_name": tenant.name,
        "provider": "impersonate",
        "login_mode": "superadmin",
        "sid": sid,
    }
    access_token = create_access_token(claims)
    refresh_token = generate_refresh_token(claims)
    register_tenant_session(tenant.id, sid)

    superadmin_audit_log(request, "superadmin.impersonate", "tenant", tenant_id,
                          {"tenant_name": tenant.name})

    return apply_no_store(Response(success({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "impersonated": True,
        "tenant_id": tenant.id,
        "tenant_name": tenant.name,
    })))


@api_view(["POST"])
def superadmin_impersonate_exit(request):
    if not getattr(request, "is_superadmin", False):
        return Response(error(ErrorCode.PERMISSION_DENIED), status=403)

    claims = {
        "username": request.superadmin_username,
        "is_superadmin": True,
        "tenant_id": None,
        "provider": "impersonate",
        "login_mode": "superadmin",
        "sid": new_session_id(),
    }
    access_token = create_access_token(claims)
    refresh_token = generate_refresh_token(claims)

    return apply_no_store(Response(success({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "impersonated": False,
    })))


# ======================== 组织架构管理（部门） ========================


def _department_serialize(d):
    return {
        "id": d.id, "uuid": str(d.uuid), "tenant_id": d.tenant_id,
        "name": d.name, "code": d.code,
        "parent_id": d.parent_id, "sort_order": d.sort_order,
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


@api_view(["GET", "POST"])
def departments_view(request):
    if request.method == "GET":
        depts = Department.objects.filter(tenant_id=request.tenant_id).order_by("sort_order", "name")
        return Response(success({
            "departments": [_department_serialize(d) for d in depts],
        }))

    ser = AdminDepartmentSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    if Department.objects.filter(tenant_id=request.tenant_id, name=data["name"]).exists():
        return Response(error(ErrorCode.PARAM_INVALID, message="部门名称已存在"), status=400)

    parent = None
    if data.get("parent_id"):
        try:
            parent = Department.objects.get(id=data["parent_id"], tenant_id=request.tenant_id)
        except Department.DoesNotExist:
            return Response(error(ErrorCode.PARAM_INVALID, message="上级部门不存在"), status=400)

    dept = Department.objects.create(
        tenant_id=request.tenant_id,
        name=data["name"],
        code=data.get("code") or None,
        parent=parent,
        sort_order=data.get("sort_order", 0),
    )
    return Response(success(_department_serialize(dept)), status=201)


@api_view(["GET", "PUT", "DELETE"])
def department_detail_view(request, dept_id):
    try:
        dept = Department.objects.get(id=dept_id, tenant_id=request.tenant_id)
    except Department.DoesNotExist:
        return Response(error(ErrorCode.PARAM_INVALID, message="部门不存在"), status=404)

    if request.method == "GET":
        return Response(success(_department_serialize(dept)))

    if request.method == "DELETE":
        if dept.children.exists():
            return Response(error(ErrorCode.PARAM_INVALID, message="该部门下有子部门，无法删除"), status=400)
        User.objects.filter(dept=dept).update(dept=None)
        dept.delete()
        return Response(success())

    ser = AdminDepartmentUpdateSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    if "name" in data and data["name"]:
        dept.name = data["name"]
    if "code" in data:
        dept.code = data["code"] or None
    if "sort_order" in data:
        dept.sort_order = data["sort_order"]
    if "parent_id" in data:
        if data["parent_id"] == dept.id:
            return Response(error(ErrorCode.PARAM_INVALID, message="部门不能将自身设为上级"), status=400)
        if data["parent_id"] is not None:
            try:
                parent = Department.objects.get(id=data["parent_id"], tenant_id=request.tenant_id)
                dept.parent = parent
            except Department.DoesNotExist:
                return Response(error(ErrorCode.PARAM_INVALID, message="上级部门不存在"), status=400)
        else:
            dept.parent = None
    dept.save()
    return Response(success(_department_serialize(dept)))


# ======================== 用户批量操作 ========================


@api_view(["POST"])
def user_batch_status_view(request):
    ser = AdminBatchUserStatusSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    user_ids = data["user_ids"]
    new_status = data["status"]

    updated = User.objects.filter(id__in=user_ids, tenant_id=request.tenant_id).update(status=new_status)

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.batch_status",
        resource_type="user",
        detail={"user_ids": user_ids, "new_status": new_status, "count": updated},
    )

    return Response(success({"updated_count": updated}))


@api_view(["POST"])
def user_batch_user_type_view(request):
    ser = AdminBatchUserTypeSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    user_ids = data["user_ids"]
    new_user_type = data["user_type"]

    updated = User.objects.filter(id__in=user_ids, tenant_id=request.tenant_id).update(user_type=new_user_type)

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.batch_user_type",
        resource_type="user",
        detail={"user_ids": user_ids, "new_user_type": new_user_type, "count": updated},
    )

    return Response(success({"updated_count": updated}))


@api_view(["POST"])
def user_batch_delete_view(request):
    ser = AdminBatchUserDeleteSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    user_ids = ser.validated_data["user_ids"]
    users = User.objects.filter(id__in=user_ids, tenant_id=request.tenant_id)
    count = users.count()
    users.delete()

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.batch_delete",
        resource_type="user",
        detail={"user_ids": user_ids, "count": count},
    )

    return Response(success({"deleted_count": count}))


# ======================== 用户导入/导出 ========================


@api_view(["GET"])
def users_export_view(request):
    users = User.objects.filter(tenant_id=request.tenant_id).order_by("-created_at")

    response = HttpResponse(content_type="text/csv; charset=utf-8-sig")
    response["Content-Disposition"] = f"attachment; filename=users_{request.tenant_id}.csv"

    writer = csv.writer(response)
    writer.writerow(["用户名", "用户类型", "昵称", "邮箱", "手机号", "部门", "状态", "创建时间"])

    status_map = {1: "正常", 0: "禁用"}
    for u in users:
        writer.writerow([
            u.username, u.get_user_type_display(), u.nickname or "",
            u.email or "", u.phone or "", u.department or "",
            status_map.get(u.status, "未知"),
            u.created_at.strftime("%Y-%m-%d %H:%M:%S") if u.created_at else "",
        ])

    return response


@api_view(["POST"])
def users_import_view(request):
    ser = AdminUserImportSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    csv_content = ser.validated_data["csv_content"]
    rows = list(csv.DictReader(io.StringIO(csv_content)))

    # 整批预校验：导入后用户总数超过配额上限则整批拒绝，避免部分导入
    tenant = Tenant.objects.get(id=request.tenant_id)
    max_users = get_tenant_quota(tenant)["max_users"]
    current_users = User.objects.filter(tenant_id=request.tenant_id).count()
    existing_usernames = set(
        User.objects.filter(tenant_id=request.tenant_id).values_list("username", flat=True)
    )
    candidate_usernames = set()
    for row in rows:
        username = (row.get("用户名") or "").strip()
        if not username or username in existing_usernames:
            continue
        candidate_usernames.add(username)
    if current_users + len(candidate_usernames) > max_users:
        raise BusinessError(
            ErrorCode.QUOTA_EXCEEDED,
            message=f"导入后用户数将超过免费版配额上限（{max_users}）",
            data={"quota_key": "max_users", "limit": max_users, "current": current_users},
        )

    reader = iter(rows)
    created = 0
    errors = []
    for row_num, row in enumerate(reader, start=2):
        username = row.get("用户名", "").strip()
        if not username:
            errors.append({"row": row_num, "message": "用户名为空"})
            continue
        if User.objects.filter(tenant_id=request.tenant_id, username=username).exists():
            errors.append({"row": row_num, "message": f"用户名 '{username}' 已存在"})
            continue

        password = row.get("密码", "12345678")
        user = User.objects.create(
            tenant_id=request.tenant_id,
            username=username,
            user_type=row.get("用户类型", "internal"),
            nickname=row.get("昵称", "") or None,
            email=row.get("邮箱", "") or None,
            phone=row.get("手机号", "") or None,
            department=row.get("部门", "") or None,
        )
        user.set_password(password)
        user.save(update_fields=["password"])
        created += 1

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.import",
        resource_type="user",
        detail={"created": created, "errors": errors},
    )

    return Response(success({
        "created": created,
        "errors": errors,
    }))


# ======================== 应用角色授权 ========================


@api_view(["GET", "PUT"])
def app_roles_view(request, app_id):
    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    if request.method == "GET":
        bindings = AppRoleBinding.objects.filter(app=app).select_related("role")
        bound_roles = [
            {"id": b.role_id, "name": b.role.name, "code": b.role.code}
            for b in bindings
        ]
        return Response(success({
            "app_id": app.id,
            "role_ids": [r["id"] for r in bound_roles],
            "roles": bound_roles,
        }))

    ser = AdminAppRoleSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    role_ids = ser.validated_data["role_ids"]
    # 角色必须属于当前租户，避免跨租户绑定带来权限提升
    valid_ids = set(Role.objects.filter(id__in=role_ids, tenant_id=request.tenant_id).values_list("id", flat=True))
    invalid_ids = [rid for rid in role_ids if rid not in valid_ids]
    if invalid_ids:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="以下角色不存在或不属于当前租户：%s" % invalid_ids),
            status=400,
        )
    AppRoleBinding.objects.filter(app=app).delete()
    for rid in role_ids:
        AppRoleBinding.objects.create(app=app, role_id=rid)

    role_names = list(Role.objects.filter(id__in=role_ids, tenant_id=request.tenant_id).values_list("name", flat=True))
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.app.roles",
        resource_type="application",
        resource_id=app_id,
        detail={"role_ids": role_ids, "roles": role_names},
    )

    return Response(success({
        "app_id": app.id,
        "role_ids": role_ids,
    }))


# ======================== 应用权限查看（只读） ========================


@api_view(["GET"])
def app_permissions_view(request, app_id):
    """查看应用的所有权限（通过角色间接获得，只读）"""
    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    permissions = ApiPermission.objects.filter(
        role__approlebinding__app=app
    ).distinct().values("id", "code", "name", "method", "path", "category", "description")

    perm_list = [
        {
            "id": p["id"],
            "code": p["code"],
            "name": p["name"],
            "method": p["method"],
            "path": p["path"],
            "category": p["category"],
            "description": p["description"] or "",
        }
        for p in permissions
    ]

    return Response(success({
        "app_id": app.id,
        "permissions": perm_list,
    }))


# ======================== 应用API调用统计 ========================

@api_view(["GET"])
def app_api_stats_view(request, app_id):
    from apps.applications.models import AppApiCallStat

    app = _get_admin_app(app_id, request.tenant_id)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=404)

    days = request.GET.get("days", "7")
    try:
        days = max(1, min(365, int(days)))
    except ValueError:
        days = 7

    start_date = datetime.now(tz.get_current_timezone()).date() - timedelta(days=days - 1)

    stats = (
        AppApiCallStat.objects
        .filter(app=app, call_date__gte=start_date)
        .values("api_path", "call_date")
        .annotate(call_count=Count("call_count"))
        .order_by("-call_date")
    )

    daily_totals = {}
    path_totals = {}
    for s in stats:
        d = s["call_date"].isoformat() if hasattr(s["call_date"], "isoformat") else str(s["call_date"])
        daily_totals[d] = daily_totals.get(d, 0) + s["call_count"]
        path_totals[s["api_path"]] = path_totals.get(s["api_path"], 0) + s["call_count"]

    return Response(success({
        "app_id": app.id,
        "app_name": app.name,
        "period_days": days,
        "daily_totals": [{"date": d, "count": c} for d, c in sorted(daily_totals.items())],
        "path_totals": [{"api_path": p, "count": c} for p, c in sorted(path_totals.items(), key=lambda x: -x[1])],
    }))


@api_view(["GET"])
def superadmin_api_stats_view(request):
    from apps.applications.models import AppApiCallStat

    days = request.GET.get("days", "30")
    try:
        days = max(1, min(365, int(days)))
    except ValueError:
        days = 30

    start_date = datetime.now(tz.get_current_timezone()).date() - timedelta(days=days - 1)

    stats = (
        AppApiCallStat.objects
        .filter(call_date__gte=start_date)
        .values("app_id", "app__name", "api_path")
        .annotate(total_calls=Count("call_count"))
        .order_by("-total_calls")
    )

    daily_totals = (
        AppApiCallStat.objects
        .filter(call_date__gte=start_date)
        .values("call_date")
        .annotate(total_calls=Count("call_count"))
        .order_by("call_date")
    )

    return Response(success({
        "period_days": days,
        "daily_totals": [{"date": s["call_date"].isoformat() if hasattr(s["call_date"], "isoformat") else str(s["call_date"]), "count": s["total_calls"]} for s in daily_totals],
        "app_rankings": [{"app_id": s["app_id"], "app_name": s["app__name"], "api_path": s["api_path"], "total_calls": s["total_calls"]} for s in stats[:50]],
    }))



# ======================== 超管统计报表 API ========================


@api_view(["POST"])
def superadmin_report_tenants(request):
    """
    超级管理员租户统计报表（支持搜索、分页、排序、日期范围）
    """
    from django.db.models import Count, Q, Sum, Subquery, OuterRef, Value
    from django.db.models.functions import Coalesce
    from apps.applications.models import AppApiCallStat, TenantApiCallStat

    data = request.data or {}
    search = data.get("search", "").strip()
    page = int(data.get("page", 1))
    page_size = min(int(data.get("page_size", 20)), 100)
    date_from = data.get("date_from", "").strip()
    date_to = data.get("date_to", "").strip()
    sort_by = data.get("sort_by", "created_at")
    sort_order = data.get("sort_order", "desc")

    api_date_filter = Q()
    if date_from:
        api_date_filter &= Q(call_date__gte=date_from)
    if date_to:
        api_date_filter &= Q(call_date__lte=date_to)

    app_call_qs = AppApiCallStat.objects.filter(api_date_filter, tenant_id=OuterRef("id"))
    app_call_sub = app_call_qs.values("tenant_id").annotate(total=Sum("call_count")).values("total")

    tenant_call_qs = TenantApiCallStat.objects.filter(api_date_filter, tenant_id=OuterRef("id"))
    tenant_call_sub = tenant_call_qs.values("tenant_id").annotate(total=Sum("call_count")).values("total")

    qs = Tenant.objects.annotate(
        user_count=Count("user", distinct=True),
        active_users_30d=Count(
            "user",
            filter=Q(user__last_login__date__gte=datetime.now(tz.get_current_timezone()).date() - timedelta(days=30)),
            distinct=True,
        ),
        app_count=Count("application", distinct=True),
        app_api_calls=Coalesce(Subquery(app_call_sub), Value(0)),
        tenant_api_calls=Coalesce(Subquery(tenant_call_sub), Value(0)),
    )

    if search:
        qs = qs.filter(Q(name__icontains=search) | Q(slug__icontains=search))
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)

    sortable_fields = {"user_count", "active_users_30d", "app_count", "name", "slug", "status", "created_at", "app_api_calls", "tenant_api_calls"}
    total = qs.count()
    if sort_by in sortable_fields:
        order_prefix = "-" if sort_order == "desc" else ""
        qs = qs.order_by(f"{order_prefix}{sort_by}")
    else:
        qs = qs.order_by("-created_at")

    items = qs.values(
        "id", "name", "slug", "status",
        "user_count", "active_users_30d", "app_count",
        "app_api_calls", "tenant_api_calls", "created_at",
    )
    offset = (page - 1) * page_size
    page_items = list(items[offset:offset + page_size])

    return Response(success({
        "items": [
            {
                "id": t["id"], "name": t["name"], "slug": t["slug"],
                "status": t["status"],
                "user_count": t["user_count"],
                "active_users_30d": t["active_users_30d"],
                "app_count": t["app_count"],
                "total_api_calls": t["app_api_calls"] + t["tenant_api_calls"],
                "created_at": t["created_at"].isoformat() if t["created_at"] else None,
            }
            for t in page_items
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }))


@api_view(["POST"])
def superadmin_report_apps(request):
    """
    超级管理员应用统计报表（支持搜索、分页、排序、日期范围、租户筛选）
    """
    from django.db.models import Sum, Q
    from apps.applications.models import Application, AppApiCallStat

    data = request.data or {}
    search = data.get("search", "").strip()
    tenant_id = data.get("tenant_id")
    page = int(data.get("page", 1))
    page_size = min(int(data.get("page_size", 20)), 100)
    date_from = data.get("date_from", "").strip()
    date_to = data.get("date_to", "").strip()
    sort_by = data.get("sort_by", "created_at")
    sort_order = data.get("sort_order", "desc")

    call_date_filter = Q()
    if date_from:
        call_date_filter &= Q(call_date__gte=date_from)
    if date_to:
        call_date_filter &= Q(call_date__lte=date_to)
    if not date_from and not date_to:
        thirty_days_ago = datetime.now(tz.get_current_timezone()).date() - timedelta(days=30)
        call_date_filter &= Q(call_date__gte=thirty_days_ago)

    call_stats_qs = (
        AppApiCallStat.objects.filter(call_date_filter)
        .values("app_id")
        .annotate(total_calls=Sum("call_count"))
    )
    call_stats_map = {s["app_id"]: s["total_calls"] for s in call_stats_qs}

    qs = _admin_app_queryset(Application.objects.select_related("tenant").all())
    if search:
        qs = qs.filter(Q(name__icontains=search) | Q(app_key__icontains=search))
    if tenant_id:
        try:
            qs = qs.filter(tenant_id=int(tenant_id))
        except (ValueError, TypeError):
            pass
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)

    total = qs.count()
    # call_count 非模型字段（来自调用统计内存聚合），仅走下方内存排序，不进 ORM order_by
    sortable_fields = {"name", "app_key", "status", "created_at", "tenant_id"}
    if sort_by in sortable_fields:
        order_prefix = "-" if sort_order == "desc" else ""
        qs = qs.order_by(f"{order_prefix}{sort_by}")
    else:
        qs = qs.order_by("-created_at")

    items = []
    offset = (page - 1) * page_size
    for app in qs[offset:offset + page_size]:
        call_count = call_stats_map.get(app.id, 0)
        items.append({
            "id": app.id,
            "name": app.name,
            "app_key": app.app_key[:8] + "****" if app.app_key else "",
            "tenant_id": app.tenant_id,
            "tenant_name": app.tenant.name if app.tenant else "",
            "status": app.status,
            "call_count": call_count,
            "created_at": app.created_at.isoformat() if app.created_at else None,
        })

    if sort_by == "call_count":
        reverse = sort_order == "desc"
        items.sort(key=lambda x: x["call_count"], reverse=reverse)

    return Response(success({
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }))


@api_view(["POST"])
def superadmin_report_endpoint_stats(request):
    """
    接口维度统计报表 - 按租户或应用返回各接口调用量
    支持按租户ID、应用ID筛选，也支持全局统计
    """
    from django.db.models import Sum, Q
    from apps.applications.models import AppApiCallStat, TenantApiCallStat

    data = request.data or {}
    tenant_id = data.get("tenant_id")
    app_id = data.get("app_id")
    page = int(data.get("page", 1))
    page_size = min(int(data.get("page_size", 50)), 200)
    date_from = data.get("date_from", "").strip()
    date_to = data.get("date_to", "").strip()
    stat_type = data.get("stat_type", "all")

    api_date_filter = Q()
    if date_from:
        api_date_filter &= Q(call_date__gte=date_from)
    if date_to:
        api_date_filter &= Q(call_date__lte=date_to)

    endpoint_stats = []

    if stat_type in ("all", "app"):
        app_qs = AppApiCallStat.objects.filter(api_date_filter)
        if tenant_id:
            try:
                app_qs = app_qs.filter(tenant_id=int(tenant_id))
            except (ValueError, TypeError):
                pass
        if app_id:
            try:
                app_qs = app_qs.filter(app_id=int(app_id))
            except (ValueError, TypeError):
                pass
        app_stats = (
            app_qs.values("api_path", "app__name", "app_id", "tenant_id")
            .annotate(call_count=Sum("call_count"))
            .order_by("-call_count")
        )
        for s in app_stats:
            endpoint_stats.append({
                "api_path": s["api_path"],
                "call_count": s["call_count"],
                "source": "app",
                "app_name": s["app__name"],
                "app_id": s["app_id"],
                "tenant_id": s["tenant_id"],
            })

    if stat_type in ("all", "tenant"):
        tenant_qs = TenantApiCallStat.objects.filter(api_date_filter)
        if tenant_id:
            try:
                tenant_qs = tenant_qs.filter(tenant_id=int(tenant_id))
            except (ValueError, TypeError):
                pass
        tenant_stats = (
            tenant_qs.values("api_path", "tenant_id")
            .annotate(call_count=Sum("call_count"))
            .order_by("-call_count")
        )
        for s in tenant_stats:
            tenant_name = ""
            try:
                from apps.accounts.models import Tenant
                t = Tenant.objects.filter(id=s["tenant_id"]).values_list("name", flat=True).first()
                if t:
                    tenant_name = t
            except Exception:
                pass
            endpoint_stats.append({
                "api_path": s["api_path"],
                "call_count": s["call_count"],
                "source": "tenant",
                "app_name": "",
                "app_id": None,
                "tenant_id": s["tenant_id"],
                "tenant_name": tenant_name,
            })

    if not endpoint_stats:
        return Response(success({
            "items": [],
            "total": 0,
            "page": 1,
            "page_size": page_size,
        }))

    if stat_type == "all":
        merged = {}
        for s in endpoint_stats:
            key = s["api_path"]
            if key in merged:
                merged[key]["call_count"] += s["call_count"]
            else:
                merged[key] = dict(s)
        endpoint_stats = list(merged.values())

    endpoint_stats.sort(key=lambda x: x["call_count"], reverse=True)
    total = len(endpoint_stats)
    offset = (page - 1) * page_size
    page_items = endpoint_stats[offset:offset + page_size]

    return Response(success({
        "items": page_items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }))


@api_view(["GET"])
def superadmin_tenant_growth_view(request):
    days = _parse_days(request, 30)
    start = datetime.now(tz.get_current_timezone()).date() - timedelta(days=days - 1)
    from django.db.models.functions import TruncDate
    data = (
        Tenant.objects.filter(created_at__date__gte=start)
        .annotate(date=TruncDate("created_at"))
        .values("date")
        .annotate(new_tenants=Count("id"))
        .order_by("date")
    )
    return Response(success({
        "days": days,
        "trend": [{"date": d["date"].isoformat(), "new_tenants": d["new_tenants"]} for d in data],
        "current_total": Tenant.objects.count(),
    }))


@api_view(["GET"])
def superadmin_tenant_activity_ranking_view(request):
    from django.db.models import Count
    from apps.applications.models import Application
    thirty_days_ago = datetime.now(tz.get_current_timezone()).date() - timedelta(days=30)
    tenants = Tenant.objects.annotate(
        active_users=Count("user", filter=Q(user__last_login__date__gte=thirty_days_ago)),
        total_users=Count("user"),
        app_count=Count("application"),
    ).values("id", "name", "slug", "active_users", "total_users", "app_count").order_by("-active_users")[:10]
    return Response(success({
        "rankings": [
            {
                "tenant_id": t["id"], "tenant_name": t["name"],
                "active_users": t["active_users"], "total_users": t["total_users"],
                "app_count": t["app_count"],
            }
            for t in tenants
        ],
    }))


@api_view(["GET"])
def superadmin_global_user_growth_view(request):
    days = _parse_days(request, 30)
    start = datetime.now(tz.get_current_timezone()).date() - timedelta(days=days - 1)
    from django.db.models.functions import TruncDate
    data = (
        User.objects.filter(created_at__date__gte=start)
        .annotate(date=TruncDate("created_at"))
        .values("date")
        .annotate(new_users=Count("id"))
        .order_by("date")
    )
    return Response(success({
        "days": days,
        "trend": [{"date": d["date"].isoformat(), "new_users": d["new_users"]} for d in data],
        "current_total": User.objects.count(),
    }))


@api_view(["GET"])
def superadmin_global_login_trend_view(request):
    days = _parse_days(request, 7)
    data = _login_trend_data(None, days)
    return Response(success({
        "days": days,
        "trend": [{"date": d["date"].isoformat(), "total": d["count"], "success": d["count"], "fail": 0} for d in data],
    }))


@api_view(["GET"])
def superadmin_global_login_distribution_view(request):
    qs = AuditLog.objects.filter(**_login_action_filter())
    data = qs.values("action").annotate(count=Count("id")).order_by("-count")
    labels = {"auth.login": "密码登录", "admin.login": "管理员登录", "sms_login": "短信登录", "social_login": "社交登录", "superadmin.login": "超管登录"}
    total = sum(d["count"] for d in data) or 1
    items = {}
    for d in data:
        label = labels.get(d["action"], d["action"])
        items[label] = {"count": d["count"], "percentage": f"{(d['count'] / total * 100):.1f}%"}
    return Response(success({"items": items}))


@api_view(["GET"])
def superadmin_app_call_ranking_view(request):
    days = _parse_days(request, 30)
    start = datetime.now(tz.get_current_timezone()).date() - timedelta(days=days - 1)
    from apps.applications.models import AppApiCallStat
    data = (
        AppApiCallStat.objects
        .filter(call_date__gte=start)
        .values("app_id", "app__name", "api_path")
        .annotate(total_calls=Sum("call_count"))
        .order_by("-total_calls")[:10]
    )
    return Response(success({
        "period_days": days,
        "rankings": [
            {
                "app_id": s["app_id"], "app_name": s["app__name"],
                "api_path": s["api_path"],
                "total_calls": s["total_calls"],
            }
            for s in data
        ],
    }))


# ======================== 审计日志导出 ========================


@api_view(["GET"])
def audit_logs_export_view(request):
    action = request.GET.get("action", "").strip()
    actor = request.GET.get("actor", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    is_superadmin = getattr(request, "is_superadmin", False)

    if is_superadmin:
        qs = AuditLog.objects.all()
    else:
        qs = AuditLog.objects.filter(tenant_id=request.tenant_id)

    if action:
        qs = qs.filter(action__icontains=action)
    if actor:
        qs = qs.filter(actor_name__icontains=actor)
    if date_from:
        qs = qs.filter(created_at__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__lte=date_to + " 23:59:59")

    logs = list(qs.order_by("-created_at"))
    actor_map = _actor_info_map(logs)

    response = HttpResponse(content_type="text/csv; charset=utf-8-sig")
    tenant_slug = getattr(request, "tenant_id", "global") if not is_superadmin else "global"
    response["Content-Disposition"] = f"attachment; filename=audit_logs_{tenant_slug}.csv"

    writer = csv.writer(response)
    writer.writerow([
        "ID", "租户ID", "操作人", "操作人ID", "操作人账号", "操作人昵称",
        "操作类型", "资源类型", "资源ID", "详情", "IP地址", "创建时间",
    ])

    for log in logs:
        actor = actor_map.get(log.actor_id, {})
        writer.writerow([
            log.id, log.tenant_id or "", log.actor_name or "",
            log.actor_id or "", actor.get("username") or "", actor.get("nickname") or "",
            log.action, log.resource_type or "", log.resource_id or "",
            json.dumps(_mask_sensitive_detail(log.detail), ensure_ascii=False) if log.detail else "",
            log.ip_address or "",
            log.created_at.strftime("%Y-%m-%d %H:%M:%S") if log.created_at else "",
        ])

    return response


# ======================== 复制角色 ========================


@api_view(["POST"])
def role_copy_view(request, role_id):
    try:
        source_role = Role.objects.get(id=role_id, tenant_id=request.tenant_id)
    except Role.DoesNotExist:
        return Response(error(ErrorCode.PERMISSION_DENIED), status=404)

    ser = AdminCopyRoleSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    if Role.objects.filter(tenant_id=request.tenant_id, code=data["code"]).exists():
        return Response(error(ErrorCode.PARAM_INVALID, message="角色编码已存在"), status=400)

    new_role = Role.objects.create(
        tenant_id=request.tenant_id,
        name=data["name"],
        code=data["code"],
    )

    for rp in RolePermission.objects.filter(role=source_role):
        RolePermission.objects.create(role=new_role, permission_id=rp.permission_id)

    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.role.copy",
        resource_type="role",
        resource_id=new_role.id,
        detail={"source_role_id": role_id, "name": data["name"], "code": data["code"]},
    )

    return Response(success(_role_serialize(new_role)), status=201)


@api_view(["POST"])
def admin_password_change_entry(request):
    """管理后台发起改密：租户管理员用自身 Token 换取平台自带改密页跳转地址。"""
    if getattr(request, "is_superadmin", False) or not isinstance(getattr(request, "user", None), User):
        return Response(error(ErrorCode.PERMISSION_DENIED, message="超级管理员账号不支持在此修改密码"), status=403)

    from apps.accounts.password_change import create_password_change_entry
    data, err = create_password_change_entry(
        request, request.user, app=None, return_url=request.data.get("return_url")
    )
    if err:
        code, message, status = err
        return Response(error(code, message=message), status=status)

    response = Response(success(data))
    response["Cache-Control"] = "no-store"
    return response


# ======================== 管理端登录 ========================


@api_view(["POST"])
def admin_login_view(request):
    """
    管理端专用登录接口（不依赖开放API的 access_token）
    支持超级管理员和租户管理员登录
    """
    username = request.data.get("username", "").strip()
    password = request.data.get("password", "")

    if not username or not password:
        return Response(error(ErrorCode.PARAM_INVALID, message="用户名和密码不能为空"), status=400)

    ip_address = request.META.get('REMOTE_ADDR', '')
    user_agent = request.META.get('HTTP_USER_AGENT', '')

    # 超级管理员登录（从环境变量读取账号）
    from common.utils import is_superadmin_credentials
    superadmin = is_superadmin_credentials(username, password)
    if superadmin:
        claims = {
            "username": username,
            "is_superadmin": True,
            "tenant_id": None,
            "provider": "password",
            "login_mode": "superadmin",
            "sid": new_session_id(),
        }
        access_token = create_access_token(claims)
        refresh_token = generate_refresh_token(claims)
        try:
            AuditLog.objects.create(
                tenant=None,
                actor_name=username,
                action="superadmin.login",
                ip_address=ip_address,
                user_agent=user_agent,
            )
        except Exception:
            pass
        return apply_no_store(Response(success({
            "access_token": access_token,
            "refresh_token": refresh_token,
            "username": username,
            "is_superadmin": True,
            "is_superuser": True,
            "is_staff": True,
        })))

    # 租户管理员登录（username 仅租户内唯一，跨租户可能同名）
    # 1) 先用密码收窄候选；2) 命中多个租户时返回候选租户，前端选择后带 tenant_id 重试
    tenant_id = request.data.get("tenant_id")
    users = list(User.objects.filter(username=username).select_related("tenant"))
    if tenant_id not in (None, ""):
        users = [u for u in users if str(u.tenant_id) == str(tenant_id)]
    if not users:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    if len(users) == 1:
        user = users[0]
        if user.status == 0:
            return Response(error(ErrorCode.PARAM_INVALID, message="用户已禁用"), status=400)
        if not user.check_password(password):
            return Response(error(ErrorCode.PASSWORD_ERROR), status=400)
    else:
        matched = [u for u in users if u.check_password(password)]
        if not matched:
            return Response(error(ErrorCode.PASSWORD_ERROR), status=400)
        enabled = [u for u in matched if u.status == 1]
        if not enabled:
            return Response(error(ErrorCode.PARAM_INVALID, message="用户已禁用"), status=400)
        if len(enabled) == 1:
            user = enabled[0]
        else:
            admin_users = [u for u in enabled if u.is_staff or u.is_superuser]
            if not admin_users:
                return Response(error(ErrorCode.PERMISSION_DENIED, message="非管理员无权登录管理后台"), status=403)
            if len(admin_users) == 1:
                user = admin_users[0]
            else:
                return Response(error(
                    ErrorCode.TENANT_SELECT_REQUIRED,
                    message="该用户名在多个租户中存在，请选择租户后登录",
                    data={"tenants": [
                        {"tenant_id": u.tenant_id, "tenant_name": u.tenant.name} for u in admin_users
                    ]},
                ), status=200)

    if not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)

    # 非管理员用户不允许登录管理后台
    if not user.is_staff and not user.is_superuser:
        return Response(error(ErrorCode.PERMISSION_DENIED, message="非管理员无权登录管理后台"), status=403)

    user.last_login_at = tz.now()
    user.save(update_fields=["last_login_at"])

    sid = new_session_id()
    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
        "provider": "password",
        "login_mode": "admin",
        "sid": sid,
    }
    access_token = create_access_token(claims)
    refresh_token = generate_refresh_token(claims)
    register_tenant_session(user.tenant_id, sid)

    try:
        AuditLog.objects.create(
            tenant_id=user.tenant_id,
            actor_id=user.id,
            actor_name=user.username,
            action="admin.login",
            ip_address=ip_address,
            user_agent=user_agent,
        )
    except Exception:
        pass

    from apps.tags.models import UserTagBinding
    tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]

    return apply_no_store(Response(success({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user_id": user.id,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
        "is_superuser": user.is_superuser,
        "is_staff": user.is_staff,
        "is_superadmin": False,
        "tenant_id": user.tenant_id,
        "tenant_name": user.tenant.name if user.tenant else None,
        "must_change_password": bool(user.must_change_password),
        "tags": tag_names,
    })))


# ======================== 用户登录测试 ========================


@api_view(["POST"])
def user_login_test_view(request):
    """
    管理员登录测试
    允许管理员输入账号密码进行登录测试
    """
    username = request.data.get("username")
    password = request.data.get("password")
    
    if not username or not password:
        return Response(error(ErrorCode.PARAM_INVALID, message="用户名和密码不能为空"), status=400)
    
    user = User.objects.filter(username=username, tenant_id=request.tenant_id).first()
    
    if not user:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)
    
    if not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)

    if user.status != 1:
        return Response(error(ErrorCode.PARAM_INVALID, message="用户已禁用"), status=400)
    
    from django.contrib.auth.hashers import check_password
    if not check_password(password, user.password):
        return Response(error(ErrorCode.PASSWORD_ERROR), status=400)
    
    sid = new_session_id()
    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
        "provider": "password",
        "login_mode": "login_test",
        "sid": sid,
    }
    access_token = create_access_token(claims)
    refresh_token = generate_refresh_token(claims)
    register_tenant_session(user.tenant_id, sid)
    
    from apps.tags.models import UserTagBinding
    tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
    
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.login_test",
        resource_type="user",
        resource_id=user.id,
        detail={"username": user.username, "test_type": "password_login"},
    )
    
    return apply_no_store(Response(success({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user_id": user.id,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
        "is_superuser": user.is_superuser,
        "is_staff": user.is_staff,
        "tags": tag_names,
    })))


# ======================== 用户标签设置 ========================


@api_view(["GET", "PUT"])
def user_tags_set_view(request, user_id):
    """
    获取或设置用户标签
    GET: 获取用户当前的标签列表
    PUT: 设置用户标签（替换模式：先删除所有现有标签，再添加新标签）
    """
    from apps.tags.models import UserTag, UserTagBinding
    
    if request.method == "GET":
        # 获取用户当前的标签
        bindings = UserTagBinding.objects.filter(user_id=user_id, tag__tenant_id=request.tenant_id).select_related("tag")
        tags = [{
            "id": b.tag.id,
            "name": b.tag.name,
            "color": b.tag.color,
            "description": b.tag.description,
        } for b in bindings]
        return Response(success({"tags": tags}))
    
    # PUT: 设置用户标签
    tag_ids = request.data.get("tag_ids", [])
    
    if not isinstance(tag_ids, list):
        return Response(error(ErrorCode.PARAM_INVALID, message="tag_ids必须是数组"), status=400)
    
    # 验证标签是否属于当前租户
    valid_tags = UserTag.objects.filter(tenant_id=request.tenant_id, id__in=tag_ids)
    valid_tag_ids = set(valid_tags.values_list("id", flat=True))
    
    # 删除用户现有标签绑定
    UserTagBinding.objects.filter(user_id=user_id, tag__tenant_id=request.tenant_id).delete()
    
    # 创建新的标签绑定
    new_bindings = []
    for tag_id in tag_ids:
        if tag_id in valid_tag_ids:
            binding = UserTagBinding.objects.create(user_id=user_id, tag_id=tag_id)
            new_bindings.append(binding)
    
    AuditLog.objects.create(
        tenant_id=request.tenant_id,
        actor_id=request.user_id,
        actor_name=request.user.username,
        action="admin.user.tags.set",
        resource_type="user",
        resource_id=user_id,
        detail={"tag_ids": tag_ids, "count": len(new_bindings)},
    )
    
    return Response(success({
        "count": len(new_bindings),
        "tag_ids": [b.tag_id for b in new_bindings],
    }))


# ======================== workdesktop-ai 版本管理 ========================

WORKDESKTOP_VENDOR_DIR = os.path.join(
    os.path.dirname(__file__),
    "static", "admin_panel", "vendor", "workdesktop-ai",
)
WORKDESKTOP_VERSION_FILE = os.path.join(WORKDESKTOP_VENDOR_DIR, "VERSION")
WORKDESKTOP_UMD_FILENAME = "index.umd.js"
WORKDESKTOP_CSS_FILENAME = "style.css"
WORKDESKTOP_REGISTRY = "https://registry.npmjs.org/workdesktop-ai"
WORKDESKTOP_UNPKG_TEMPLATE = "https://unpkg.com/workdesktop-ai@{version}/dist/{filename}"
WORKDESKTOP_FETCH_TIMEOUT = 15
_PRERELEASE_MARKERS = ("beta", "alpha", "rc", "canary", "next", "dev", "pre", "-")


def _semver_key(version):
    """返回可降序排序的数值元组（取前 3 个数字段）"""
    nums = [int(x) for x in re.findall(r"\d+", version)[:3] or [0]]
    return tuple(nums)


def _fetch_workdesktop_versions():
    """从官方 npm registry 拉取 workdesktop-ai 全部稳定版本（降序），失败抛 RuntimeError"""
    try:
        with urllib.request.urlopen(WORKDESKTOP_REGISTRY, timeout=WORKDESKTOP_FETCH_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("获取 npm 版本列表失败: {}".format(exc))
    if not isinstance(payload, dict):
        raise RuntimeError("npm registry 返回数据格式异常")
    versions = list(payload.get("versions", {}).keys())
    stable = [v for v in versions if not any(m in v.lower() for m in _PRERELEASE_MARKERS)]
    stable.sort(key=_semver_key, reverse=True)
    return stable


@api_view(["GET"])
def workdesktop_version_view(request):
    """查看当前 workdesktop-ai 版本与官方最近 10 个版本"""
    if not getattr(request, "is_superadmin", False):
        return Response(error(ErrorCode.PERMISSION_DENIED), status=403)

    current = None
    try:
        with open(WORKDESKTOP_VERSION_FILE, "r", encoding="utf-8") as f:
            current = f.read().strip() or None
    except OSError:
        current = None

    try:
        versions = _fetch_workdesktop_versions()
    except RuntimeError as exc:
        return Response(error(ErrorCode.INTERNAL_ERROR, message=str(exc)))

    recent = versions[:10]
    latest = versions[0] if versions else None
    return Response(success({
        "current": current,
        "latest": latest,
        "versions": recent,
    }))


@api_view(["POST"])
def workdesktop_version_install_view(request):
    """从官方 npm 地址手动升级：安装或回退到指定版本"""
    if not getattr(request, "is_superadmin", False):
        return Response(error(ErrorCode.PERMISSION_DENIED), status=403)

    version = (request.data or {}).get("version")
    if not version or not re.match(r"^\d+\.\d+\.\d+$", version):
        return Response(error(ErrorCode.PARAM_INVALID, message="version 参数必须为 x.y.z 格式"))

    try:
        versions = _fetch_workdesktop_versions()
    except RuntimeError as exc:
        return Response(error(ErrorCode.INTERNAL_ERROR, message=str(exc)))
    if version not in versions:
        return Response(error(ErrorCode.PARAM_INVALID, message="版本不可用: {}".format(version)))

    # 统一先下载到内存并做内容校验，避免中途失败留下半个坏文件
    downloads = {}
    for filename in (WORKDESKTOP_UMD_FILENAME, WORKDESKTOP_CSS_FILENAME):
        url = WORKDESKTOP_UNPKG_TEMPLATE.format(version=version, filename=filename)
        try:
            with urllib.request.urlopen(url, timeout=WORKDESKTOP_FETCH_TIMEOUT) as resp:
                content = resp.read()
        except Exception as exc:
            return Response(error(ErrorCode.INTERNAL_ERROR, message="下载 {} 失败: {}".format(filename, exc)))
        if not content:
            return Response(error(ErrorCode.INTERNAL_ERROR, message="下载 {} 内容为空".format(filename)))
        if filename == WORKDESKTOP_UMD_FILENAME and b"WorkDesktop" not in content:
            return Response(error(ErrorCode.INTERNAL_ERROR, message="下载的 {} 不是有效的 workdesktop-ai UMD 文件".format(filename)))
        downloads[filename] = content

    try:
        with open(WORKDESKTOP_VERSION_FILE, "r", encoding="utf-8") as f:
            current_before = f.read().strip() or None
    except OSError:
        current_before = None

    # 全部校验通过后再落盘（原子替换）
    for filename, content in downloads.items():
        target = os.path.join(WORKDESKTOP_VENDOR_DIR, filename)
        tmp = target + ".tmp"
        with open(tmp, "wb") as f:
            f.write(content)
        os.replace(tmp, target)

    with open(WORKDESKTOP_VERSION_FILE, "w", encoding="utf-8") as f:
        f.write(version)

    AuditLog.objects.create(
        tenant=None,
        actor_name=request.superadmin_username or "system",
        action="admin.workdesktop.upgrade",
        resource_type="workdesktop-ai",
        detail={"from": current_before, "to": version},
    )

    return Response(success({"version": version}))


@api_view(["GET"])
def tenant_quota_view(request):
    """当前租户配额与实时用量概览"""
    tenant = Tenant.objects.get(id=request.tenant_id)
    return Response(success(get_tenant_quota_overview(tenant)))


@api_view(["GET"])
def onboarding_view(request):
    """新手引导进度：基于租户真实数据计算各步骤完成情况"""
    apps = list(
        Application.objects.filter(tenant_id=request.tenant_id).only(
            "callback_urls", "cors_origins"
        )
    )
    has_app = bool(apps)
    has_app_urls = any(bool(app.callback_urls) or bool(app.cors_origins) for app in apps)
    has_custom_role = (
        Role.objects.filter(tenant_id=request.tenant_id).exclude(code="admin").exists()
    )
    has_team_user = User.objects.filter(tenant_id=request.tenant_id).count() > 1

    steps = [
        {
            "key": "create_app",
            "title": "创建第一个应用",
            "completed": has_app,
            "action_url": "/admin-panel/applications",
        },
        {
            "key": "configure_app_urls",
            "title": "配置回调地址 / CORS 域名",
            "completed": has_app_urls,
            "action_url": "/admin-panel/applications",
        },
        {
            "key": "create_role",
            "title": "创建角色并绑定权限",
            "completed": has_custom_role,
            "action_url": "/admin-panel/roles",
        },
        {
            "key": "create_user",
            "title": "邀请或创建用户",
            "completed": has_team_user,
            "action_url": "/admin-panel/users",
        },
    ]
    completed_count = sum(1 for step in steps if step["completed"])
    return Response(success({
        "steps": steps,
        "completed_count": completed_count,
        "total": len(steps),
        "all_completed": completed_count == len(steps),
    }))


# ======================== 用户社交绑定管理 ========================


def _get_tenant_user(user_id, tenant_id):
    return User.objects.filter(id=user_id, tenant_id=tenant_id).first()


@api_view(["GET"])
def user_social_accounts_view(request, user_id):
    user = _get_tenant_user(user_id, request.tenant_id)
    if user is None:
        return Response(error(ErrorCode.USER_NOT_FOUND, message="用户不存在"), status=404)
    socials = SocialAccount.objects.filter(
        user_id=user.id, tenant_id=request.tenant_id
    ).order_by("id")
    data = [serialize_social_account(s) for s in socials]
    return apply_no_store(Response(success({
        "user_id": user.id,
        "count": len(data),
        "social_accounts": data,
    })))


@api_view(["DELETE"])
def user_social_account_detail_view(request, user_id, social_id):
    user = _get_tenant_user(user_id, request.tenant_id)
    if user is None:
        return Response(error(ErrorCode.USER_NOT_FOUND, message="用户不存在"), status=404)
    social = SocialAccount.objects.filter(
        id=social_id, user_id=user.id, tenant_id=request.tenant_id
    ).first()
    if social is None:
        return Response(error(ErrorCode.PARAM_INVALID, message="绑定关系不存在"), status=404)
    snapshot = serialize_social_account(social)
    with transaction.atomic():
        social.delete()
        AuditLog.objects.create(
            tenant_id=request.tenant_id,
            actor_id=request.user_id,
            actor_name=request.user.username,
            action="admin.wechat_work.unbind",
            resource_type="social_account",
            resource_id=snapshot["id"],
            detail={
                "result": "success",
                "target_user_id": user.id,
                "social_account_id": snapshot["id"],
                "provider": snapshot["provider"],
                "open_id": snapshot["open_id"],
                "identity_type": snapshot["identity_type"],
                "corpid": snapshot["corpid"],
            },
        )
    return apply_no_store(Response(success({
        "unbound": True,
        "user_id": user.id,
        "social_account_id": snapshot["id"],
    })))


@api_view(["POST"])
def user_merge_social_accounts_view(request, user_id):
    target = _get_tenant_user(user_id, request.tenant_id)
    if target is None:
        return Response(error(ErrorCode.USER_NOT_FOUND, message="目标用户不存在"), status=404)
    raw_source = request.data.get("source_user_id") if isinstance(request.data, dict) else None
    try:
        source_user_id = int(raw_source)
    except (TypeError, ValueError):
        return Response(
            error(ErrorCode.PARAM_INVALID, message="参数格式错误: source_user_id"), status=400
        )
    if source_user_id == target.id:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="不能将用户合并到自身"), status=400
        )
    source = _get_tenant_user(source_user_id, request.tenant_id)
    if source is None:
        return Response(error(ErrorCode.USER_NOT_FOUND, message="来源用户不存在"), status=404)
    source_socials = list(
        SocialAccount.objects.filter(
            user_id=source.id, tenant_id=request.tenant_id
        ).order_by("id")
    )
    moved_ids = [item.id for item in source_socials]
    target_corpids = {
        wechat_work_open_id_corpid(item.open_id)
        for item in SocialAccount.objects.filter(
            user_id=target.id, tenant_id=request.tenant_id, provider="wechat_work"
        )
    }
    source_corpids = set()
    for item in source_socials:
        if item.provider != "wechat_work":
            continue
        corpid = wechat_work_open_id_corpid(item.open_id)
        if corpid in target_corpids or corpid in source_corpids:
            return Response(
                error(
                    ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
                    message=(
                        "合并后目标用户在同一个企业微信企业（CorpID）下将存在多个绑定，"
                        "请先解绑后再合并"
                    ),
                ),
                status=409,
            )
        source_corpids.add(corpid)
    with transaction.atomic():
        if moved_ids:
            SocialAccount.objects.filter(id__in=moved_ids).update(user_id=target.id)
        source.status = 0
        source.save(update_fields=["status"])
        AuditLog.objects.create(
            tenant_id=request.tenant_id,
            actor_id=request.user_id,
            actor_name=request.user.username,
            action="admin.user.merge",
            resource_type="user",
            resource_id=target.id,
            detail={
                "result": "success",
                "target_user_id": target.id,
                "source_user_id": source.id,
                "moved_social_account_ids": moved_ids,
                "moved_count": len(moved_ids),
            },
        )
    return apply_no_store(Response(success({
        "merged": True,
        "target_user_id": target.id,
        "source_user_id": source.id,
        "moved_count": len(moved_ids),
        "moved_social_account_ids": moved_ids,
        "source_disabled": True,
        "social_accounts": [
            serialize_social_account(s)
            for s in SocialAccount.objects.filter(
                user_id=target.id, tenant_id=request.tenant_id
            ).order_by("id")
        ],
    })))
