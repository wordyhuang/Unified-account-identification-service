import logging
import secrets
import requests

from django.db.models import Q
from rest_framework.decorators import api_view
from rest_framework.response import Response
from common.response import success, error, apply_no_store
from common.errors import ErrorCode
from common.utils import decode_access_token, create_access_token
from common.token_security import (
    CacheUnavailableError,
    assert_not_revoked,
    is_valid_access_payload,
)
from common.redaction import redact_text
from apps.accounts.models import User, Department, UserProfile
from services.quota_service import check_quota
from apps.accounts.serializers import UserInfoSerializer
from apps.applications.models import Application
from apps.rbac.models import UserRole, RolePermission, Role
from .serializers import (
    VerifyTokenSerializer, AppTokenSerializer, CreateUserSerializer, UpdateUserSerializer,
    StatusUpdateSerializer, CheckPermissionSerializer,
    CreateDepartmentSerializer, UpdateDepartmentSerializer,
    WeChatPhoneSerializer, WeChatTokenSerializer,
    ProfileByTokenSerializer, UpdateProfileByTokenSerializer,
    UpdateUserProfileAppSerializer,
)

logger = logging.getLogger(__name__)


def _mask_sensitive_data(field_name, value):
    """
    脱敏处理敏感数据
    """
    if not value:
        return value
    
    if field_name == "id_card":
        if len(value) >= 18:
            return value[:3] + "*" * 11 + value[-4:]
        return "****"
    elif field_name in ("phone", "work_phone", "emergency_phone"):
        if len(value) >= 11:
            return value[:3] + "*" * 4 + value[-4:]
        return "****"
    elif field_name in ("email", "work_email"):
        if "@" in value:
            parts = value.split("@")
            if len(parts[0]) >= 2:
                return parts[0][:2] + "*" * (len(parts[0]) - 2) + "@" + parts[1]
        return "****"
    elif field_name == "address":
        if len(value) > 10:
            return value[:10] + "..."
    return value


@api_view(["POST"])
def app_token(request):
    """使用 AppKey + Secret 换取应用 Access Token"""
    ser = AppTokenSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    import hmac

    app = Application.objects.filter(
        app_key=ser.validated_data["app_key"],
        status=True,
    ).first()
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=401)
    provided_secret = str(ser.validated_data["app_secret"] or "")
    stored_secret = str(app.app_secret or "")
    if not hmac.compare_digest(provided_secret.encode("utf-8"), stored_secret.encode("utf-8")):
        return Response(error(ErrorCode.APP_KEY_INVALID), status=401)

    from apps.accounts.models import Tenant
    if not Tenant.objects.filter(id=app.tenant_id, status=True).exists():
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)

    access_token = create_access_token({
        "app_id": app.id,
        "app_key": app.app_key,
        "tenant_id": app.tenant_id,
        "token_type": "app",
    })
    return apply_no_store(Response(success({
        "access_token": access_token,
        "expires_in": 7200,
    })))


@api_view(["POST"])
def verify_token(request):
    """
    验证用户Token有效性（用于开放API的Token认证）。

    ────────────────────────────────────────────────────────────────
    📌 调用方性能指引（重要）
    ────────────────────────────────────────────────────────────────
    有些应用会有轮询（定时重复请求）的需求。为了避免每次轮询都调用
    verify 接口，建议：

    1. Token 本身是 JWT，已包含 exp 字段（过期时间）
    2. 调用方可以在本地缓存"这个 token 在过期前是有效的"
    3. 只有在首次调用、或本地缓存过期时，才请求本接口验证

    这样做的好处：
    - 减少网络往返开销
    - 降低后端请求压力
    - 轮询场景下响应更快

    注意：JWT 是无状态的，一旦签发在 exp 之前都是有效的。
    本接口本身只做 JWT 解码校验，不查数据库，性能已经很高。
    ────────────────────────────────────────────────────────────────
    """
    ser = VerifyTokenSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    invalid_result = {
        "valid": False,
        "user_id": None,
        "tenant_id": None,
        "user_type": None,
        "persisted": None,
        "transient": None,
    }

    payload = decode_access_token(ser.validated_data["token"])
    if payload is None or not is_valid_access_payload(payload):
        return Response(success(invalid_result))
    try:
        if assert_not_revoked(payload):
            return Response(success(invalid_result))
    except CacheUnavailableError:
        return Response(error(ErrorCode.INTERNAL_ERROR), status=503)

    # 租户已停用：该租户下所有 Token 一律视为无效
    from apps.accounts.models import Tenant
    if not Tenant.objects.filter(id=request.tenant_id, status=True).exists():
        return Response(success(invalid_result))

    # 临时身份 Token 校验（未落库用户）
    if payload.get("transient") is True:
        result = _verify_transient_payload(payload, request)
        if not result:
            return Response(success(invalid_result))
        return Response(success(result))

    # 仅认可本租户的用户 Token：非用户 Token 或跨租户一律视为无效
    if not payload.get("user_id") or payload.get("tenant_id") != request.tenant_id:
        return Response(success(invalid_result))

    return Response(success({
        "valid": True,
        "user_id": payload["user_id"],
        "tenant_id": payload["tenant_id"],
        "user_type": payload.get("user_type"),
        "persisted": True,
        "transient": False,
    }))


def _verify_transient_payload(payload, request):
    from apps.accounts.models import Tenant

    required = ("tenant_id", "app_id", "provider", "open_id")
    if any(payload.get(k) in (None, "") for k in required):
        return None
    app = getattr(request, "app", None)
    if app is None:
        return None
    if payload["tenant_id"] != request.tenant_id or payload["app_id"] != app.id:
        return None
    if not app.status or app.tenant_id != payload["tenant_id"]:
        return None
    if not Tenant.objects.filter(id=payload["tenant_id"], status=True).exists():
        return None
    if app.unpersisted_user_policy != "pass_without_persist" or \
            "external" not in (app.default_access_user_types or []):
        return None

    profile = payload.get("profile") or {}
    return {
        "valid": True,
        "user_id": None,
        "tenant_id": payload["tenant_id"],
        "user_type": "external",
        "persisted": False,
        "transient": True,
        "provider": payload["provider"],
        "open_id": payload["open_id"],
        "identity_type": payload.get("identity_type"),
        "nickname": profile.get("nickname") or "企业微信用户",
        "avatar": profile.get("avatar") or None,
    }


def _check_transient_access(payload, request):
    """校验临时身份在开放API中的租户/应用/策略约束，通过返回 None，否则返回错误响应"""
    from apps.accounts.models import Tenant

    required = ("tenant_id", "app_id", "provider", "open_id")
    if any(payload.get(k) in (None, "") for k in required):
        return Response(error(ErrorCode.TOKEN_INVALID), status=401)

    app = getattr(request, "app", None)
    if app is None or payload.get("tenant_id") != request.tenant_id or \
            payload.get("app_id") != app.id or app.tenant_id != payload.get("tenant_id"):
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)
    if not app.status:
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)
    if not Tenant.objects.filter(id=payload["tenant_id"], status=True).exists():
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)
    if app.unpersisted_user_policy != "pass_without_persist" or \
            "external" not in (app.default_access_user_types or []):
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)
    return None


@api_view(["GET", "POST"])
def users_view(request):
    if request.method == "GET":
        users = User.objects.filter(tenant_id=request.tenant_id).prefetch_related("social_accounts")
        ser = UserInfoSerializer(users, many=True)
        return Response(success({"users": ser.data, "total": users.count()}))

    ser = CreateUserSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data

    # 未提供 username 时自动生成：优先用手机号，其次用邮箱前缀，最后用随机值
    username = (data.get("username") or "").strip()
    if not username:
        if data.get("phone"):
            username = data["phone"]
        elif data.get("email"):
            username = data["email"].split("@")[0]
        else:
            username = "user_" + secrets.token_hex(4)

    # 确保生成的 username 在当前租户内不重复
    if User.objects.filter(tenant_id=request.tenant_id, username=username).exists():
        return Response(
            error(ErrorCode.PARAM_INVALID, message="用户名已存在"), status=400
        )
    data["username"] = username

    dept_code = data.get("dept_code")
    dept_id = None
    if dept_code:
        dept = Department.objects.filter(code=dept_code, tenant_id=request.tenant_id).first()
        if not dept:
            return Response(
                error(ErrorCode.PARAM_INVALID, message="指定的部门编码不存在"), status=400
            )
        dept_id = dept.id

    role_codes = data.get("role_codes", [])
    roles = []
    if role_codes:
        roles = list(Role.objects.filter(code__in=role_codes, tenant_id=request.tenant_id))
        if len(roles) != len(role_codes):
            invalid_codes = set(role_codes) - set(r.code for r in roles)
            return Response(
                error(ErrorCode.PARAM_INVALID, message=f"角色编码不存在: {', '.join(invalid_codes)}"), status=400
            )

    check_quota(request.app.tenant, "max_users")

    user = User.objects.create(
        tenant_id=request.tenant_id,
        user_type=data["user_type"],
        username=data["username"],
        email=data.get("email"),
        phone=data.get("phone"),
        nickname=data.get("nickname"),
        department=data.get("department"),
        dept_id=dept_id,
    )
    user.set_password(data["password"])
    user.save(update_fields=["password"])

    for role in roles:
        UserRole.objects.create(user=user, role=role)

    ser = UserInfoSerializer(user)
    return Response(success(ser.data), status=201)


@api_view(["GET", "PUT"])
def user_detail_view(request, user_id):
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    if request.method == "GET":
        ser = UserInfoSerializer(user)
        return Response(success(ser.data))

    ser = UpdateUserSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data

    dept_code = data.get("dept_code")
    if dept_code is not None:
        if dept_code == "":
            user.dept_id = None
        else:
            dept = Department.objects.filter(code=dept_code, tenant_id=request.tenant_id).first()
            if not dept:
                return Response(
                    error(ErrorCode.PARAM_INVALID, message="指定的部门编码不存在"), status=400
                )
            user.dept_id = dept.id

    if "role_codes" in data:
        role_codes = data.get("role_codes") or []
        roles = []
        if role_codes:
            roles = list(Role.objects.filter(code__in=role_codes, tenant_id=request.tenant_id))
            if len(roles) != len(role_codes):
                invalid_codes = set(role_codes) - set(r.code for r in roles)
                return Response(
                    error(ErrorCode.PARAM_INVALID, message=f"角色编码不存在: {', '.join(invalid_codes)}"), status=400
                )
        UserRole.objects.filter(user=user).delete()
        for role in roles:
            UserRole.objects.create(user=user, role=role)

    phone = data.get("phone")
    if phone is not None:
        if User.objects.filter(
            tenant_id=request.tenant_id,
            phone=phone,
        ).exclude(id=user.id).exists():
            return Response(error(ErrorCode.PARAM_INVALID, message="手机号已被占用"), status=400)

    update_fields = []
    for field in ["nickname", "email", "phone", "avatar", "department"]:
        if field in data and data[field] is not None:
            setattr(user, field, data[field])
            update_fields.append(field)

    if dept_code is not None:
        update_fields.append("dept_id")

    if update_fields:
        user.save(update_fields=update_fields)

    return Response(success({"user_id": user.id}))


@api_view(["PATCH"])
def update_user_status(request, user_id):
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    ser = StatusUpdateSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    user.status = ser.validated_data["status"]
    user.save(update_fields=["status"])
    return Response(success({
        "user_id": user.id, "user_uuid": str(user.uuid), "status": user.status
    }))


def _department_serialize(dept):
    return {
        "id": dept.id, "uuid": str(dept.uuid), "tenant_id": dept.tenant_id,
        "name": dept.name, "code": dept.code,
        "parent_id": dept.parent_id, "sort_order": dept.sort_order,
        "created_at": dept.created_at.isoformat() if dept.created_at else None,
    }


@api_view(["GET", "POST"])
def departments_view(request):
    if request.method == "GET":
        depts = Department.objects.filter(tenant_id=request.tenant_id).order_by("sort_order", "name")
        return Response(success({
            "departments": [_department_serialize(d) for d in depts],
            "total": len(depts),
        }))

    ser = CreateDepartmentSerializer(data=request.data)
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

    ser = UpdateDepartmentSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    if "name" in data and data["name"]:
        if Department.objects.filter(
            tenant_id=request.tenant_id, name=data["name"]
        ).exclude(id=dept.id).exists():
            return Response(error(ErrorCode.PARAM_INVALID, message="部门名称已存在"), status=400)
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
            except Department.DoesNotExist:
                return Response(error(ErrorCode.PARAM_INVALID, message="上级部门不存在"), status=400)
            # 禁止把部门挂到自己的子孙部门下，避免形成环
            ancestor = parent
            while ancestor is not None:
                if ancestor.id == dept.id:
                    return Response(error(ErrorCode.PARAM_INVALID, message="上级部门不能是当前部门的下级"), status=400)
                ancestor = ancestor.parent
            dept.parent = parent
        else:
            dept.parent = None
    dept.save()
    return Response(success(_department_serialize(dept)))


@api_view(["GET"])
def user_group_members_view(request, group_ref):
    """读取用户组成员清单

    权限码: user_group:read_members
    group_ref: 用户组数字 ID 或组编码 code，二者均可
    认证方式: AppKey + Signature 或应用 Access Token（由中间件自动处理）
    """
    from apps.users.models import UserGroup

    groups = UserGroup.objects.filter(tenant_id=request.tenant_id)
    if group_ref.isdigit():
        group = groups.filter(id=int(group_ref)).first()
    else:
        group = groups.filter(code=group_ref).first()
    if group is None:
        return Response(error(ErrorCode.PARAM_INVALID, message="用户组不存在"), status=404)

    keyword = (request.GET.get("keyword") or "").strip()
    try:
        page = max(int(request.GET.get("page") or 1), 1)
        page_size = min(max(int(request.GET.get("page_size") or 20), 1), 100)
    except ValueError:
        return Response(error(ErrorCode.PARAM_INVALID, message="分页参数格式错误"), status=400)

    bindings = group.members.select_related("user")
    if keyword:
        bindings = bindings.filter(
            Q(user__username__icontains=keyword)
            | Q(user__nickname__icontains=keyword)
            | Q(user__phone__icontains=keyword)
        )
    total = bindings.count()
    items = bindings.order_by("-created_at")[(page - 1) * page_size:page * page_size]
    return Response(success({
        "group_id": group.id,
        "group_name": group.name,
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


@api_view(["POST"])
def check_permission(request):
    ser = CheckPermissionSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data = ser.validated_data
    try:
        user = User.objects.get(id=data["user_id"], tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    has_perm = UserRole.objects.filter(
        user=user,
        role__permissions__code=data["permission_code"],
    ).exists()

    return Response(success({
        "user_id": user.id,
        "user_uuid": str(user.uuid),
        "permission_code": data["permission_code"],
        "has_permission": has_perm,
    }))


@api_view(["GET", "PUT"])
def user_profile_by_token(request):
    """通过用户Token获取/修改用户资料

    GET  权限码: user:profile:read
    PUT  权限码: user:profile:update
    认证方式: AppKey + Signature（由中间件自动处理）

    GET 请求 token 参数可放在 query string 或 request body 中
    PUT 请求 token 及更新字段放在 request body 中
    """
    if request.method == "GET":
        data = request.query_params.dict() if request.query_params else (request.data or {})
        ser = ProfileByTokenSerializer(data=data)
    else:
        ser = UpdateProfileByTokenSerializer(data=request.data)

    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    payload = decode_access_token(ser.validated_data["access_token"])
    if payload is None or not is_valid_access_payload(payload):
        return Response(error(ErrorCode.TOKEN_INVALID), status=401)
    try:
        if assert_not_revoked(payload):
            return Response(error(ErrorCode.TOKEN_INVALID), status=401)
    except CacheUnavailableError:
        return Response(error(ErrorCode.INTERNAL_ERROR), status=503)

    # 临时身份：PUT 明确拒绝；GET 走只读分支（不落库、不查询 DB 用户）
    if payload.get("transient") is True:
        if request.method == "PUT":
            return Response(error(ErrorCode.TRANSIENT_USER_UNSUPPORTED), status=403)
        access_error = _check_transient_access(payload, request)
        if access_error:
            return access_error
        claims_profile = payload.get("profile") or {}
        profile_data = {
            "user_id": None,
            "username": None,
            "nickname": claims_profile.get("nickname") or "企业微信用户",
            "avatar": claims_profile.get("avatar") or None,
            "real_name": None,
            "gender": None,
            "birthday": None,
            "id_card": None,
            "nationality": None,
            "address": None,
            "zip_code": None,
            "emergency_contact": None,
            "emergency_phone": None,
            "job_title": None,
            "company": None,
            "employee_id": None,
            "hire_date": None,
            "work_email": None,
            "work_phone": None,
            "wechat": None,
            "qq": None,
            "weibo": None,
            "bio": None,
            "interests": None,
            "tags": [],
            "extra_data": {
                "provider": payload.get("provider"),
                "open_id": payload.get("open_id"),
                "identity_type": payload.get("identity_type"),
            },
            "persisted": False,
            "transient": True,
            "provider": payload.get("provider"),
            "open_id": payload.get("open_id"),
            "identity_type": payload.get("identity_type"),
            "tenant_id": payload.get("tenant_id"),
            "app_id": payload.get("app_id"),
        }
        return Response(success(profile_data))

    user_id = payload.get("user_id")
    if not user_id:
        return Response(error(ErrorCode.TOKEN_INVALID), status=401)
    # 用户 Token 必须与应用所属租户一致，避免跨租户读取/修改用户资料
    if payload.get("tenant_id") != request.tenant_id:
        return Response(error(ErrorCode.PERMISSION_DENIED, message="Token 与应用所属租户不一致"), status=403)

    try:
        from apps.accounts.models import User as UserModel
        user = UserModel.objects.get(id=user_id, status=1)
    except UserModel.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    profile, created = UserProfile.objects.get_or_create(user=user)

    if request.method == "GET":
        from datetime import date as date_type
        from apps.tags.models import UserTagBinding
        user_tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
        profile_data = {
            "user_id": user.id, "username": user.username, "nickname": user.nickname,
            "avatar": profile.avatar, "real_name": profile.real_name,
            "gender": profile.gender,
            "birthday": profile.birthday.isoformat() if profile.birthday else None,
            "id_card": _mask_sensitive_data("id_card", profile.id_card),
            "nationality": profile.nationality,
            "address": _mask_sensitive_data("address", profile.address),
            "zip_code": profile.zip_code,
            "emergency_contact": profile.emergency_contact,
            "emergency_phone": _mask_sensitive_data("emergency_phone", profile.emergency_phone),
            "job_title": profile.job_title, "company": profile.company, "employee_id": profile.employee_id,
            "hire_date": profile.hire_date.isoformat() if profile.hire_date else None,
            "work_email": _mask_sensitive_data("work_email", profile.work_email),
            "work_phone": _mask_sensitive_data("work_phone", profile.work_phone),
            "wechat": _mask_sensitive_data("wechat", profile.wechat),
            "qq": _mask_sensitive_data("qq", profile.qq),
            "weibo": _mask_sensitive_data("weibo", profile.weibo),
            "bio": profile.bio, "interests": profile.interests,
            "tags": user_tag_names, "extra_data": profile.extra_data,
        }
        return Response(success(profile_data))

    data = ser.validated_data
    fields = [
        "avatar", "real_name", "gender", "birthday", "id_card", "nationality",
        "address", "zip_code", "emergency_contact", "emergency_phone",
        "job_title", "company", "employee_id", "hire_date", "work_email", "work_phone",
        "wechat", "qq", "weibo", "bio", "interests", "tags", "extra_data",
    ]
    update_fields = []
    for field in fields:
        if field in data:
            setattr(profile, field, data[field])
            update_fields.append(field)

    if update_fields:
        profile.save(update_fields=update_fields)

    return Response(success({"profile_id": profile.id}))


@api_view(["GET", "PUT"])
def user_profile_by_app(request, user_id):
    """应用级用户资料获取/修改（认证方式: AppKey，无需用户Token）

    GET  按 user_id 获取用户资料
    PUT  按 user_id 修改用户资料

    权限控制由 app_auth 中间件完成（应用需具备对应权限码）
    """
    try:
        user = User.objects.get(id=user_id, tenant_id=request.tenant_id)
    except User.DoesNotExist:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)

    if request.method == "GET":
        profile, _ = UserProfile.objects.get_or_create(user=user)
        from datetime import date as date_type
        from apps.tags.models import UserTagBinding
        user_tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
        profile_data = {
            "user_id": user.id, "username": user.username, "nickname": user.nickname,
            "avatar": profile.avatar, "real_name": profile.real_name,
            "gender": profile.gender,
            "birthday": profile.birthday.isoformat() if profile.birthday else None,
            "id_card": _mask_sensitive_data("id_card", profile.id_card),
            "nationality": profile.nationality,
            "address": _mask_sensitive_data("address", profile.address),
            "zip_code": profile.zip_code,
            "emergency_contact": profile.emergency_contact,
            "emergency_phone": _mask_sensitive_data("emergency_phone", profile.emergency_phone),
            "job_title": profile.job_title, "company": profile.company, "employee_id": profile.employee_id,
            "hire_date": profile.hire_date.isoformat() if profile.hire_date else None,
            "work_email": _mask_sensitive_data("work_email", profile.work_email),
            "work_phone": _mask_sensitive_data("work_phone", profile.work_phone),
            "wechat": _mask_sensitive_data("wechat", profile.wechat),
            "qq": _mask_sensitive_data("qq", profile.qq),
            "weibo": _mask_sensitive_data("weibo", profile.weibo),
            "bio": profile.bio, "interests": profile.interests,
            "tags": user_tag_names, "extra_data": profile.extra_data,
        }
        return Response(success(profile_data))

    ser = UpdateUserProfileAppSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    profile, _ = UserProfile.objects.get_or_create(user=user)
    data = ser.validated_data
    fields = [
        "avatar", "real_name", "gender", "birthday", "id_card", "nationality",
        "address", "zip_code", "emergency_contact", "emergency_phone",
        "job_title", "company", "employee_id", "hire_date", "work_email", "work_phone",
        "wechat", "qq", "weibo", "bio", "interests", "tags", "extra_data",
    ]
    update_fields = []
    for field in fields:
        if field in data:
            setattr(profile, field, data[field])
            update_fields.append(field)

    if update_fields:
        profile.save(update_fields=update_fields)

    return Response(success({"profile_id": profile.id}))


# ================== 微信小程序辅助接口 ==================

WECHAT_ACCESS_TOKEN_CACHE_PREFIX = "wechat:access_token:"


def _get_cached_access_token(app_id):
    """从缓存获取 access_token"""
    from django.core.cache import cache
    return cache.get(WECHAT_ACCESS_TOKEN_CACHE_PREFIX + app_id)


def _set_cached_access_token(app_id, token):
    """缓存 access_token，有效期7000秒（微信官方7200秒）"""
    from django.core.cache import cache
    cache.set(WECHAT_ACCESS_TOKEN_CACHE_PREFIX + app_id, token, timeout=7000)


def _fetch_access_token_from_wechat(app_id, app_secret):
    """调用微信接口获取 access_token"""
    url = (
        f"https://api.weixin.qq.com/cgi-bin/token"
        f"?grant_type=client_credential&appid={app_id}&secret={app_secret}"
    )
    resp = requests.get(url, timeout=10)
    data = resp.json()
    if "access_token" in data:
        return data["access_token"]
    logger.error("微信获取access_token失败: %s, app_id=%s", redact_text(data), app_id)
    return None


def _get_app_wechat_config(app_key, tenant_id, app_id=None):
    """根据 app_key 和 app_id 查找微信小程序配置"""
    app = Application.objects.filter(
        app_key=app_key, tenant_id=tenant_id, status=True
    ).first()
    if not app:
        return None, ErrorCode.APP_KEY_INVALID

    if not app.wechat_mp_app_id or not app.wechat_mp_app_secret:
        return None, ErrorCode.WECHAT_NOT_CONFIGURED

    if app_id and app_id != app.wechat_mp_app_id:
        return None, ErrorCode.PARAM_INVALID

    return app, None


@api_view(["GET"])
def get_access_token(request):
    """获取微信小程序 access_token（自动缓存）

    权限码: wechat:access_token
    认证方式: AppKey + Signature（由中间件自动处理）
    """
    app_key = getattr(request, "app_key", None) or request.headers.get("X-App-Key")
    tenant_id = getattr(request, "tenant_id", None)

    app, err = _get_app_wechat_config(app_key, tenant_id)
    if err:
        return Response(error(err), status=400 if err == ErrorCode.PARAM_INVALID else 401)

    cached = _get_cached_access_token(app.wechat_mp_app_id)
    if cached:
        return Response(success({
            "access_token": cached,
            "source": "cache",
            "app_id": app.wechat_mp_app_id,
        }))

    token = _fetch_access_token_from_wechat(app.wechat_mp_app_id, app.wechat_mp_app_secret)
    if not token:
        return Response(error(ErrorCode.WECHAT_API_ERROR), status=502)

    _set_cached_access_token(app.wechat_mp_app_id, token)

    return Response(success({
        "access_token": token,
        "source": "wechat",
        "app_id": app.wechat_mp_app_id,
    }))


@api_view(["POST"])
def get_phone_number(request):
    """通过微信小程序 code 获取用户手机号

    权限码: wechat:phone
    认证方式: AppKey + Signature（由中间件自动处理）
    """
    ser = WeChatPhoneSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    code = ser.validated_data["code"]
    app_key = getattr(request, "app_key", None) or request.headers.get("X-App-Key")
    tenant_id = getattr(request, "tenant_id", None)

    app, err = _get_app_wechat_config(app_key, tenant_id)
    if err:
        return Response(error(err), status=400 if err == ErrorCode.PARAM_INVALID else 401)

    access_token = _get_cached_access_token(app.wechat_mp_app_id)
    if not access_token:
        access_token = _fetch_access_token_from_wechat(
            app.wechat_mp_app_id, app.wechat_mp_app_secret
        )
        if not access_token:
            return Response(error(ErrorCode.WECHAT_API_ERROR), status=502)
        _set_cached_access_token(app.wechat_mp_app_id, access_token)

    url = f"https://api.weixin.qq.com/wxa/business/getuserphonenumber?access_token={access_token}"
    resp = requests.post(url, json={"code": code}, timeout=10)
    data = resp.json()

    if data.get("errcode") != 0:
        logger.error("微信获取手机号失败: %s", redact_text(data))
        return Response(error(ErrorCode.WECHAT_API_ERROR, message=data.get("errmsg", "微信接口调用失败")), status=502)

    phone_info = data.get("phone_info", {})
    return Response(success({
        "phone_number": phone_info.get("phoneNumber", ""),
        "country_code": phone_info.get("countryCode", ""),
        "pure_phone_number": phone_info.get("purePhoneNumber", ""),
    }))
