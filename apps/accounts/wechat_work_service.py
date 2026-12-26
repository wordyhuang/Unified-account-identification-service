import logging
import re
import secrets
import string
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.applications.models import Application
from apps.users.models import UserGroup, UserGroupMember
from common.errors import ErrorCode, ERROR_MESSAGES
from common.utils import create_access_token, generate_refresh_token, new_session_id
from common.token_security import register_tenant_session
from services.quota_service import check_quota
from .models import SocialAccount, Tenant, User
from .wechat_work_utils import (
    WeChatWorkAPIException,
    get_user_detail,
    get_user_identity,
    get_wechat_work_token,
)

logger = logging.getLogger(__name__)

ALLOWED_MODES = ("oauth", "qr")
ALLOWED_SCOPES = ("snsapi_base", "snsapi_privateinfo")
PASS_WITHOUT_PERSIST_HINT = "开启登录放行不落库前请先开放外部用户"
DEFAULT_JS_SDK_URL = "https://wwcdn.weixin.qq.com/node/wework/wwopen/js/wwLogin-1.2.4.js"
JS_SDK_URL_PATTERN = re.compile(
    r"^https://wwcdn\.weixin\.qq\.com/node/wework/wwopen/js/wwLogin-[0-9A-Za-z.\-]+\.js$"
)
MAX_REDIRECT_URI_LENGTH = 512


class WeChatWorkConfigError(Exception):
    """企业微信配置异常"""


class WeChatWorkLoginError(Exception):
    """企业微信登录业务错误（携带错误码、消息与 HTTP 状态码）"""

    def __init__(self, code, message=None, http_status=400):
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "unknown")
        self.http_status = http_status
        super().__init__(self.message)


def app_config_complete(app):
    return bool(
        (app.wechat_work_corpid or "").strip()
        and (app.wechat_work_agentid or "").strip()
        and (app.wechat_work_secret or "").strip()
    )


def policy_valid(app):
    if app.unpersisted_user_policy == "pass_without_persist" and \
            "external" not in (app.default_access_user_types or []):
        return False
    return True


def resolve_js_sdk_url():
    url = getattr(settings, "WECHAT_WORK_JS_SDK_URL", DEFAULT_JS_SDK_URL) or ""
    if not JS_SDK_URL_PATTERN.match(url):
        logger.error("WECHAT_WORK_JS_SDK_URL 配置非企业微信官方地址")
        raise WeChatWorkConfigError("企业微信 JS SDK 地址配置错误")
    return url


def validate_redirect_uri_format(redirect_uri):
    if not isinstance(redirect_uri, str) or not redirect_uri:
        return False
    if len(redirect_uri) > MAX_REDIRECT_URI_LENGTH:
        return False
    if any(ch.isspace() for ch in redirect_uri):
        return False
    if "#" in redirect_uri:
        return False
    parsed = urlparse(redirect_uri)
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    return True


def _unique_username_in_tenant(tenant_id, base_username):
    max_length = 64
    if len(base_username) <= max_length and \
            not User.objects.filter(
                tenant_id=tenant_id, username__iexact=base_username
            ).exists():
        return base_username
    while True:
        suffix = "_" + secrets.token_hex(2)
        candidate = base_username[: max_length - len(suffix)] + suffix
        if not User.objects.filter(
            tenant_id=tenant_id, username__iexact=candidate
        ).exists():
            return candidate


def _find_existing_user_for_wechat_work(tenant_id, identity_value, mobile):
    """按手机号、企业微信账号（登录名大小写不敏感）匹配同租户已有正常用户"""
    if mobile:
        user = User.objects.filter(
            tenant_id=tenant_id, phone=mobile, status=1
        ).first()
        if user is not None:
            return user
    if identity_value:
        return User.objects.filter(
            tenant_id=tenant_id, username__iexact=identity_value, status=1
        ).first()
    return None


def get_identity_with_retry(app, code):
    """换取企业微信身份；access_token 失效时清缓存并重试一次"""
    corpid = (app.wechat_work_corpid or "").strip()
    access_token = get_wechat_work_token(app.id, corpid, app.wechat_work_secret)
    try:
        identity = get_user_identity(access_token, code)
    except WeChatWorkAPIException as exc:
        if exc.errcode in (40001, 42001):
            cache.delete(f"wechat_work:access_token:{app.id}")
            access_token = get_wechat_work_token(
                app.id, corpid, app.wechat_work_secret
            )
            identity = get_user_identity(access_token, code)
        else:
            raise
    return identity, access_token


def resolve_identity(identity):
    """解析企业微信身份类型与身份值，均缺失时按上游异常处理"""
    userid = identity.get("userid")
    openid = identity.get("openid")
    if userid:
        return "internal", userid
    if openid:
        return "external", openid
    raise WeChatWorkAPIException(
        ErrorCode.WECHAT_API_ERROR, "企业微信API调用失败", http_status=502,
        errmsg="企业微信未返回用户身份（userid/openid 均为空）",
    )


def _build_social_extra(corpid, identity, identity_type, scope):
    return {
        "corpid": corpid,
        "userid": identity.get("userid") or "",
        "openid": identity.get("openid") or "",
        "identity_type": identity_type,
        "scope": scope or "snsapi_base",
    }


def _write_login_audit(
    tenant, user, identity_type, persisted,
    result="success", reason="", login_mode="oauth", app_id=None, app_key=None,
):
    try:
        from apps.audit.models import AuditLog
        AuditLog.objects.create(
            tenant=tenant,
            actor_id=user.id if user else None,
            actor_name=(user.nickname or user.username) if user else "企业微信临时用户",
            action="wechat_work.login",
            resource_type="user",
            resource_id=user.id if user else None,
            detail={
                "identity_type": identity_type,
                "persisted": persisted,
                "provider": "wechat_work",
                "result": result,
                "reason": reason,
                "login_mode": login_mode,
                "app_id": app_id,
                "app_key": app_key,
            },
        )
    except Exception as exc:
        logger.warning("写入企业微信登录审计日志失败: %s", type(exc).__name__)


def write_login_failure_audit(
    tenant, app, reason, login_mode, identity_type="", persisted=False,
):
    _write_login_audit(
        tenant, None, identity_type, persisted,
        result="failure", reason=reason, login_mode=login_mode,
        app_id=app.id if app else None, app_key=app.app_key if app else None,
    )


def _save_social_identity_type(social, identity_type):
    if not social.identity_type:
        social.identity_type = identity_type
        extra = dict(social.extra_data or {})
        extra.setdefault("identity_type", identity_type)
        social.extra_data = extra
        social.save(update_fields=["identity_type", "extra_data"])
    elif social.identity_type != identity_type:
        raise WeChatWorkLoginError(
            ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
            "企业微信身份绑定冲突，请联系管理员",
            http_status=409,
        )


def _generate_policy_password():
    """按当前密码策略生成随机密码，保证含大写、小写、数字、符号"""
    from apps.saas.services import get_password_policy

    policy = get_password_policy()
    length = max(16, policy["min_length"])
    symbols = "!@#$%^&*"
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, symbols]
    chars = [secrets.choice(pool) for pool in pools]
    all_chars = string.ascii_letters + string.digits + symbols
    chars += [secrets.choice(all_chars) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


MAPPED_COMPARE_FIELDS = (
    "username", "nickname", "avatar", "department", "email", "phone",
)


def _mapped_user_profile(identity_value, identity_type, detail, mobile):
    """企业微信字段到 UAIS 用户字段的映射"""
    return {
        "username": identity_value or "",
        "nickname": detail.get("name") or "企业微信用户",
        "avatar": detail.get("avatar") or "",
        "department": detail.get("department_name") or "",
        "email": detail.get("email") or None,
        "phone": mobile,
        "user_type": "internal" if identity_type == "internal" else "external",
    }


def _normalize_compare_value(value):
    return "" if value is None else str(value)


def _compare_mapped_profile(user, mapped_profile):
    return [
        field for field in MAPPED_COMPARE_FIELDS
        if _normalize_compare_value(getattr(user, field))
        != _normalize_compare_value(mapped_profile[field])
    ]


def _assign_auto_groups(tenant_id, user, auto_group_ids):
    group_ids = list(dict.fromkeys(int(gid) for gid in (auto_group_ids or [])))
    if not group_ids:
        return
    valid_ids = UserGroup.objects.filter(
        tenant_id=tenant_id, id__in=group_ids, status=True,
    ).values_list("id", flat=True)
    UserGroupMember.objects.bulk_create(
        [UserGroupMember(group_id=gid, user=user) for gid in valid_ids],
        ignore_conflicts=True,
    )


def _create_user_and_social(
    tenant, corpid, identity, identity_type, identity_value,
    detail, scope, mobile, social_open_id, auto_group_ids=None,
):
    username = _unique_username_in_tenant(tenant.id, identity_value)
    profile = _mapped_user_profile(identity_value, identity_type, detail, mobile)
    check_quota(tenant, "max_users")
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                tenant=tenant,
                username=username,
                password=_generate_policy_password(),
                must_change_password=True,
                nickname=profile["nickname"],
                avatar=profile["avatar"],
                department=profile["department"],
                email=profile["email"],
                phone=profile["phone"],
                user_type=profile["user_type"],
            )
            _assign_auto_groups(tenant.id, user, auto_group_ids)
            SocialAccount.objects.create(
                tenant_id=tenant.id,
                user=user,
                provider="wechat_work",
                open_id=social_open_id,
                identity_type=identity_type,
                extra_data=_build_social_extra(corpid, identity, identity_type, scope),
            )
            return user
    except IntegrityError:
        # 并发创建或唯一键冲突：回查已创建的社交账号绑定，否则按绑定冲突处理
        social = SocialAccount.objects.filter(
            tenant_id=tenant.id,
            provider="wechat_work",
            open_id=social_open_id,
        ).select_related("user").first()
        if social is None:
            raise WeChatWorkLoginError(
                ErrorCode.WECHAT_WORK_BINDING_REQUIRED, http_status=409
            )
        _save_social_identity_type(social, identity_type)
        return social.user


def _bind_social_account_to_user(
    tenant, user, corpid, identity, identity_type, scope, social_open_id,
):
    try:
        with transaction.atomic():
            SocialAccount.objects.create(
                tenant_id=tenant.id,
                user=user,
                provider="wechat_work",
                open_id=social_open_id,
                identity_type=identity_type,
                extra_data=_build_social_extra(corpid, identity, identity_type, scope),
            )
        return user
    except IntegrityError:
        social = SocialAccount.objects.filter(
            tenant_id=tenant.id,
            provider="wechat_work",
            open_id=social_open_id,
        ).select_related("user").first()
        if social is None:
            raise WeChatWorkLoginError(
                ErrorCode.WECHAT_WORK_BINDING_REQUIRED, http_status=409
            )
        _save_social_identity_type(social, identity_type)
        return social.user


def _build_transient_result(
    app, tenant, identity_type, identity_value, detail, mobile, login_mode,
):
    sid = new_session_id()
    claims = {
        "user_id": None,
        "transient": True,
        "tenant_id": tenant.id,
        "app_id": app.id,
        "app_key": app.app_key,
        "provider": "wechat_work",
        "login_mode": login_mode,
        "sid": sid,
        "open_id": identity_value,
        "identity_type": identity_type,
        "user_type": "external",
        "profile": {
            "nickname": detail.get("name") or "企业微信用户",
            "avatar": detail.get("avatar") or None,
            "mobile": mobile or None,
            "email": detail.get("email") or None,
            "department": detail.get("department_name") or None,
        },
    }
    access_token_jwt = create_access_token(claims)
    refresh_expire = int(
        getattr(settings, "WECHAT_WORK_TRANSIENT_REFRESH_TOKEN_EXPIRE_SECONDS", 7200)
    )
    refresh_token_jwt = generate_refresh_token(claims, expires_seconds=refresh_expire)
    register_tenant_session(tenant.id, sid)
    return {
        "access_token": access_token_jwt,
        "refresh_token": refresh_token_jwt,
        "token_type": "Bearer",
        "expires_in": int(settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60),
        "persisted": False,
        "created_new_user": False,
        "mismatched_fields": [],
        "must_change_password": False,
        "user": None,
    }


def complete_wechat_work_login(
    app, tenant, identity, detail, access_token, scope, login_mode,
    request_meta=None,
):
    """自托管与托管模式共享的登录完成逻辑：匹配/创建用户并签发应用绑定 Token"""
    corpid = (app.wechat_work_corpid or "").strip()
    identity_type, identity_value = resolve_identity(identity)
    if identity_type == "internal" and detail is None:
        detail = get_user_detail(
            access_token, identity_value, identity.get("user_ticket")
        )
    detail = detail or {}
    mobile = (detail.get("mobile") or None) if identity_type == "internal" else None

    social_open_id = f"{corpid}:{identity_value}"
    social = SocialAccount.objects.filter(
        tenant_id=tenant.id,
        provider="wechat_work",
        open_id=social_open_id,
    ).select_related("user").first()

    created_new_user = False
    if social:
        _save_social_identity_type(social, identity_type)
        user = social.user
    elif app.unpersisted_user_policy == "pass_without_persist":
        _write_login_audit(
            tenant, None, identity_type, False,
            result="success", reason="", login_mode=login_mode,
            app_id=app.id, app_key=app.app_key,
        )
        return _build_transient_result(
            app, tenant, identity_type, identity_value, detail, mobile, login_mode
        )
    else:
        existing_user = _find_existing_user_for_wechat_work(
            tenant.id, identity_value, mobile
        )
        if existing_user is not None:
            user = _bind_social_account_to_user(
                tenant, existing_user, corpid, identity, identity_type, scope,
                social_open_id,
            )
        else:
            user = _create_user_and_social(
                tenant, corpid, identity, identity_type, identity_value,
                detail, scope, mobile, social_open_id,
                auto_group_ids=app.wechat_work_auto_group_ids,
            )
            created_new_user = True

    if created_new_user:
        mismatched_fields = []
    else:
        mismatched_fields = _compare_mapped_profile(
            user, _mapped_user_profile(identity_value, identity_type, detail, mobile)
        )

    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at"])

    sid = new_session_id()
    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
        "app_id": app.id,
        "app_key": app.app_key,
        "provider": "wechat_work",
        "login_mode": login_mode,
        "sid": sid,
    }
    access_token_jwt = create_access_token(claims)
    refresh_token_jwt = generate_refresh_token(claims)
    register_tenant_session(user.tenant_id, sid)
    _write_login_audit(
        tenant, user, identity_type, True,
        result="success", reason="", login_mode=login_mode,
        app_id=app.id, app_key=app.app_key,
    )
    return {
        "access_token": access_token_jwt,
        "refresh_token": refresh_token_jwt,
        "token_type": "Bearer",
        "expires_in": int(settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60),
        "persisted": True,
        "created_new_user": created_new_user,
        "mismatched_fields": mismatched_fields,
        "must_change_password": bool(user.must_change_password),
        "user": {
            "id": user.id,
            "tenant_id": user.tenant_id,
            "username": user.username,
            "nickname": user.nickname,
            "user_type": user.user_type,
        },
    }


def serialize_social_account(social):
    extra = social.extra_data or {}
    return {
        "id": social.id,
        "provider": social.provider,
        "provider_display": social.get_provider_display(),
        "open_id": social.open_id,
        "union_id": social.union_id or "",
        "identity_type": social.identity_type or "",
        "corpid": extra.get("corpid") or "",
        "userid": extra.get("userid") or "",
        "openid": extra.get("openid") or "",
        "scope": extra.get("scope") or "",
        "created_at": social.created_at.isoformat() if social.created_at else None,
    }


def write_social_binding_audit(
    tenant_id, actor_id, actor_name, action, social=None, detail=None,
):
    try:
        from apps.audit.models import AuditLog
        payload = dict(detail or {})
        if social is not None:
            payload.setdefault("provider", social.provider)
            payload.setdefault("open_id", social.open_id)
            payload.setdefault("identity_type", social.identity_type or "")
            payload.setdefault("social_account_id", social.id)
        AuditLog.objects.create(
            tenant_id=tenant_id,
            actor_id=actor_id,
            actor_name=actor_name or "",
            action=action,
            resource_type="social_account",
            resource_id=social.id if social is not None else None,
            detail=payload,
        )
    except Exception as exc:
        logger.warning("写入社交绑定审计日志失败: %s", type(exc).__name__)


def complete_wechat_work_bind(app, tenant, user, identity, scope, login_mode):
    """将企业微信身份显式绑定到当前已登录用户，不创建用户、不签发 Token"""
    corpid = (app.wechat_work_corpid or "").strip()
    identity_type, identity_value = resolve_identity(identity)
    social_open_id = f"{corpid}:{identity_value}"
    existing = SocialAccount.objects.filter(
        tenant_id=tenant.id, provider="wechat_work", open_id=social_open_id
    ).first()
    if existing is not None:
        if existing.user_id != user.id:
            raise WeChatWorkLoginError(
                ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
                "该企业微信身份已绑定其他账号，请联系管理员处理",
                http_status=409,
            )
        _save_social_identity_type(existing, identity_type)
        social = existing
        already_bound = True
    else:
        try:
            with transaction.atomic():
                social = SocialAccount.objects.create(
                    tenant_id=tenant.id,
                    user=user,
                    provider="wechat_work",
                    open_id=social_open_id,
                    identity_type=identity_type,
                    extra_data=_build_social_extra(
                        corpid, identity, identity_type, scope
                    ),
                )
        except IntegrityError:
            social = SocialAccount.objects.filter(
                tenant_id=tenant.id,
                provider="wechat_work",
                open_id=social_open_id,
            ).first()
            if social is None:
                raise WeChatWorkLoginError(
                    ErrorCode.WECHAT_WORK_BINDING_REQUIRED, http_status=409
                )
            if social.user_id != user.id:
                raise WeChatWorkLoginError(
                    ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
                    "该企业微信身份已绑定其他账号，请联系管理员处理",
                    http_status=409,
                )
            _save_social_identity_type(social, identity_type)
            already_bound = True
        else:
            already_bound = False

    write_social_binding_audit(
        tenant.id, user.id, user.nickname or user.username,
        "wechat_work.bind", social=social,
        detail={
            "result": "success",
            "already_bound": already_bound,
            "login_mode": login_mode,
            "app_id": app.id,
            "app_key": app.app_key,
        },
    )
    return {
        "bound": True,
        "already_bound": already_bound,
        "social_account": serialize_social_account(social),
        "user": {
            "id": user.id,
            "tenant_id": user.tenant_id,
            "username": user.username,
            "nickname": user.nickname,
            "user_type": user.user_type,
        },
    }
