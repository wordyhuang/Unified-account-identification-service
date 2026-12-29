import logging
import hashlib
import hmac
import json
import re
import secrets
import string
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.applications.models import Application
from apps.users.models import UserGroup, UserGroupMember
from common.errors import ErrorCode, ERROR_MESSAGES
from common.field_crypto import SecretDecryptionError, decrypt_value, encrypt_value
from common.logging_filters import debug_log
from common.utils import create_access_token, generate_refresh_token, new_session_id
from common.token_security import register_tenant_session
from services.quota_service import check_quota
from .models import (
    SocialAccount,
    Tenant,
    User,
    WeChatWorkPendingLogin,
    WeChatWorkTokenExchange,
)
from .wechat_work_utils import (
    WeChatWorkAPIException,
    get_corp_name,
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
PENDING_LOGIN_TTL_SECONDS = 600
PENDING_BROWSER_COOKIE_NAME = "uais_wecom_pending"
LOGIN_STATE_COOKIE_NAME = "uais_wework_login_state"
TOKEN_EXCHANGE_TTL_SECONDS = 60
CORP_NAME_CACHE_TTL_SECONDS = 24 * 60 * 60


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


def is_wechat_work_login_ready(app):
    """当前应用是否已启用且具备完整的企业微信登录配置"""
    if app is None or not app.status or not app.wechat_work_login_enabled:
        return False
    try:
        return app_config_complete(app)
    except SecretDecryptionError:
        return False


def get_wechat_work_binding(tenant_id, user_id, corpid):
    """按当前应用 CorpID 精确判断用户是否已绑定企业微信身份"""
    corpid = (corpid or "").strip()
    if not corpid:
        return None
    return SocialAccount.objects.filter(
        tenant_id=tenant_id,
        user_id=user_id,
        provider="wechat_work",
        open_id__startswith=f"{corpid}:",
    ).first()


SAME_CORPID_BINDING_CONFLICT_MESSAGE = (
    "该账号在当前企业已绑定其他企业微信身份，请联系管理员解绑后再绑定"
)
IDENTITY_BOUND_OTHER_ACCOUNT_MESSAGE = (
    "该企业微信身份已绑定其他账号，请联系管理员解绑后再绑定"
)


def get_wechat_work_corp_name(app, access_token):
    """获取并缓存当前企业微信应用所属企业名称，失败时返回空字符串"""
    corpid = (app.wechat_work_corpid or "").strip()
    cache_key = f"wechat_work:corp_name:{app.id}:{corpid}"
    cached = cache.get(cache_key)
    if cached:
        return cached
    name = get_corp_name(access_token)
    if name:
        cache.set(cache_key, name, CORP_NAME_CACHE_TTL_SECONDS)
    return name


def wechat_work_open_id_corpid(open_id):
    """从 open_id（格式 corpid:identity_value）中提取 CorpID"""
    value = (open_id or "").strip()
    return value.split(":", 1)[0] if ":" in value else ""


def find_same_corpid_binding_conflict(tenant_id, user_id, corpid, social_open_id):
    """同一 UAIS 账号在同一 CorpID 下已绑定其他企微身份时返回冲突记录"""
    corpid = (corpid or "").strip()
    records = SocialAccount.objects.filter(
        tenant_id=tenant_id,
        user_id=user_id,
        provider="wechat_work",
    ).exclude(open_id=social_open_id)
    for record in records:
        record_corpid = wechat_work_open_id_corpid(record.open_id)
        if not record_corpid or record_corpid == corpid:
            return record
    return None


def is_wechat_work_force_bind_required(app, tenant_id, user_id):
    """应用开启强制绑定且企业微信登录可用时，未绑定本应用 CorpID 的账号需先绑定"""
    if app is None or not getattr(app, "wechat_work_force_bind", False):
        return False
    if not is_wechat_work_login_ready(app):
        return False
    corpid = (app.wechat_work_corpid or "").strip()
    return get_wechat_work_binding(tenant_id, user_id, corpid) is None


def _hash_pending_token(raw_token):
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def hash_browser_token(raw_token):
    return _hash_pending_token(raw_token)


def state_browser_cookie_name(base_name, state):
    """按 state 派生浏览器绑定 Cookie 名称，避免多次发起登录时互相覆盖"""
    value = (state or "").strip()
    if not value:
        return base_name
    return f"{base_name}_{value[-12:]}"


def _pending_identity(pending):
    if pending.identity_type == "internal":
        return {"userid": pending.identity_value}
    return {"openid": pending.identity_value}


def pending_browser_matches(pending, raw_browser_token):
    """待绑定凭证是否与发起登录的浏览器匹配（未绑定浏览器的凭证直接放行）"""
    if not pending.browser_token_hash:
        return True
    if not raw_browser_token:
        return False
    return hmac.compare_digest(
        _hash_pending_token(raw_browser_token), pending.browser_token_hash
    )


def create_pending_wechat_login(
    app, tenant, identity_type, identity_value, corpid, detail, mobile,
    scope, login_mode, redirect_uri, client_state, flow, browser_token=None,
    browser_token_hash=None,
):
    raw_token = secrets.token_urlsafe(32)
    resolved_browser_hash = browser_token_hash or (
        _hash_pending_token(browser_token) if browser_token else None
    )
    pending = WeChatWorkPendingLogin.objects.create(
        token_hash=_hash_pending_token(raw_token),
        browser_token_hash=resolved_browser_hash,
        tenant=tenant,
        app=app,
        identity_type=identity_type,
        identity_value=identity_value,
        corpid=corpid or "",
        scope=scope or "",
        login_mode=login_mode or "",
        detail=detail or {},
        mobile=mobile,
        redirect_uri=redirect_uri or "",
        client_state=client_state,
        flow=flow or "hosted",
        expires_at=timezone.now() + timedelta(seconds=PENDING_LOGIN_TTL_SECONDS),
    )
    return pending, raw_token


def get_valid_pending_login(raw_token):
    if not raw_token:
        return None
    pending = WeChatWorkPendingLogin.objects.filter(
        token_hash=_hash_pending_token(raw_token),
        used_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).select_related("app", "tenant").first()
    if pending is None:
        return None
    if not is_wechat_work_login_ready(pending.app) or not pending.tenant.status:
        return None
    return pending


def issue_login_exchange_code(app, tenant, redirect_uri, result):
    """签发一次性登录交换码，避免 Token 通过浏览器 URL 传递"""
    raw_code = secrets.token_urlsafe(32)
    WeChatWorkTokenExchange.objects.create(
        code_hash=_hash_pending_token(raw_code),
        app=app,
        tenant=tenant,
        result_cipher=encrypt_value(json.dumps(result, ensure_ascii=False)),
        expires_at=timezone.now() + timedelta(seconds=TOKEN_EXCHANGE_TTL_SECONDS),
    )
    return raw_code


def consume_login_exchange_code(raw_code, app_id=None):
    """原子消费一次性登录交换码，返回解密后的登录结果；无效/过期返回 None"""
    if not raw_code:
        return None
    now = timezone.now()
    filters = {
        "code_hash": _hash_pending_token(raw_code),
        "used_at__isnull": True,
        "expires_at__gt": now,
    }
    if app_id is not None:
        filters["app_id"] = app_id
    updated = WeChatWorkTokenExchange.objects.filter(**filters).update(used_at=now)
    if updated != 1:
        return None
    record = WeChatWorkTokenExchange.objects.filter(
        code_hash=_hash_pending_token(raw_code)
    ).first()
    if record is None:
        return None
    try:
        return json.loads(decrypt_value(record.result_cipher))
    except Exception as exc:
        logger.warning("登录交换码结果解密失败: %s", type(exc).__name__)
        return None


def get_pending_login_for_update(pending):
    """校验待绑定凭证对应应用/租户状态，不满足时抛出业务错误"""
    if not pending.tenant.status:
        raise WeChatWorkLoginError(ErrorCode.TENANT_DISABLED, http_status=403)
    if not pending.app.status:
        raise WeChatWorkLoginError(ErrorCode.APP_DISABLED, http_status=403)
    if not pending.app.wechat_work_login_enabled:
        raise WeChatWorkLoginError(ErrorCode.WECHAT_WORK_LOGIN_DISABLED, http_status=403)
    try:
        if not app_config_complete(pending.app):
            raise WeChatWorkLoginError(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", 400
            )
    except SecretDecryptionError:
        raise WeChatWorkLoginError(ErrorCode.INTERNAL_ERROR, http_status=500)


def pending_login_preview(pending):
    """返回账号选择/新建设密页面所需的展示信息"""
    detail = pending.detail or {}
    return {
        "app_name": pending.app.name,
        "tenant_name": pending.tenant.name,
        "suggested_username": _unique_username_in_tenant(
            pending.tenant_id, pending.identity_value
        ),
        "wechat_work_identity": {
            "name": detail.get("name") or "",
            "avatar": detail.get("avatar") or "",
            "department": detail.get("department_name") or "",
            "corp_name": detail.get("corp_name") or "",
            "corpid": pending.corpid or (pending.app.wechat_work_corpid or ""),
        },
        "wechat_work_force_bind": bool(pending.app.wechat_work_force_bind),
        "expires_in": max(
            0, int((pending.expires_at - timezone.now()).total_seconds())
        ),
    }


def _validate_new_password(password):
    if not isinstance(password, str) or not password:
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "请输入密码", http_status=400
        )
    from apps.saas.services import get_password_policy
    policy = get_password_policy()
    if len(password) < policy["min_length"]:
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID,
            f"密码长度不能少于 {policy['min_length']} 位",
            http_status=400,
        )
    if len(password) > 128:
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "密码长度不能超过 128 位", http_status=400
        )
    if policy["require_digit"] and not re.search(r"\d", password):
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "密码必须包含数字", http_status=400
        )
    if policy["require_upper"] and not re.search(r"[A-Z]", password):
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "密码必须包含大写字母", http_status=400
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
    return _is_valid_redirect_uri(redirect_uri, allowed_schemes=("https",))


def _is_valid_redirect_uri(redirect_uri, allowed_schemes):
    if not isinstance(redirect_uri, str) or not redirect_uri:
        return False
    if len(redirect_uri) > MAX_REDIRECT_URI_LENGTH:
        return False
    if any(ch.isspace() for ch in redirect_uri):
        return False
    if "#" in redirect_uri:
        return False
    parsed = urlparse(redirect_uri)
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        return False
    return True


WECHAT_WORK_REDIRECT_PURPOSE_LABELS = {
    "login": "扫码登录 redirect_uri",
    "bind": "扫码绑定 redirect_uri",
}


def configured_wechat_work_redirect_uri(app, purpose):
    """读取应用「企业微信设置」中配置的扫码登录/绑定 redirect_uri（未配置返回空串）"""
    field_name = (
        "wechat_work_login_redirect_uri"
        if purpose == "login"
        else "wechat_work_bind_redirect_uri"
    )
    value = getattr(app, field_name, "") or ""
    return value.strip() if isinstance(value, str) else ""


def _validate_configured_redirect_uri_format(redirect_uri):
    # 管理后台配置项允许 http/https（与历史托管回调配置兼容），其余格式要求同公开回调地址
    return _is_valid_redirect_uri(redirect_uri, allowed_schemes=("http", "https"))


def resolve_wechat_work_redirect_uri(app, purpose, provided=None):
    """解析登录/绑定使用的 redirect_uri。

    返回 (redirect_uri, error_message, from_config)：
    - 应用已配置对应 redirect_uri：以配置为准，请求可不再传；若传则必须与配置一致；
    - 应用未配置：兼容旧方式，请求必须传 HTTPS 地址并命中 callback_urls 白名单（由调用方校验）。
    """
    configured = configured_wechat_work_redirect_uri(app, purpose)
    label = WECHAT_WORK_REDIRECT_PURPOSE_LABELS.get(purpose, "redirect_uri")
    if configured:
        if not _validate_configured_redirect_uri_format(configured):
            return None, "企业微信设置中的{}配置不合法".format(label), True
        if provided is not None and provided != configured:
            return None, "redirect_uri 必须与企业微信设置中的{}一致".format(label), True
        return configured, None, True
    if not provided:
        return None, "缺少必要参数: redirect_uri", False
    if not validate_redirect_uri_format(provided):
        return None, "回调地址必须是合法的 HTTPS 地址", False
    return provided, None, False


def validate_wechat_work_callback_redirect_uri(app, purpose, redirect_uri):
    """校验 state 中的 redirect_uri 是否仍被当前应用配置允许；返回错误消息或 None"""
    configured = configured_wechat_work_redirect_uri(app, purpose)
    label = WECHAT_WORK_REDIRECT_PURPOSE_LABELS.get(purpose, "redirect_uri")
    if configured:
        if not _validate_configured_redirect_uri_format(configured):
            return "企业微信设置中的{}配置不合法".format(label)
        if redirect_uri != configured:
            return "回调地址与企业微信设置中的{}不一致".format(label)
        return None
    if redirect_uri not in (app.callback_urls or []):
        return "回调地址不在白名单内"
    return None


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


def attach_wechat_work_mobile(identity, access_token):
    """为内部成员身份补充企微手机号；获取失败静默降级，不阻断绑定"""
    identity = dict(identity or {})
    if str(identity.get("mobile") or "").strip():
        return identity
    try:
        identity_type, identity_value = resolve_identity(identity)
    except WeChatWorkAPIException:
        return identity
    if identity_type != "internal" or not access_token:
        return identity
    detail = get_user_detail(
        access_token, identity_value, identity.get("user_ticket")
    ) or {}
    mobile = str(detail.get("mobile") or "").strip()
    if mobile:
        identity["mobile"] = mobile
    return identity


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
    password=None, must_change_password=True,
):
    username = _unique_username_in_tenant(tenant.id, identity_value)
    profile = _mapped_user_profile(identity_value, identity_type, detail, mobile)
    check_quota(tenant, "max_users")
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                tenant=tenant,
                username=username,
                password=password or _generate_policy_password(),
                must_change_password=must_change_password,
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


def _issue_user_login_result(
    app, tenant, user, identity_type, identity_value, detail, mobile,
    created_new_user, login_mode,
):
    if created_new_user:
        mismatched_fields = []
    else:
        mismatched_fields = _compare_mapped_profile(
            user, _mapped_user_profile(identity_value, identity_type, detail, mobile)
        )

    user.last_login_at = timezone.now()
    User.objects.filter(pk=user.pk).update(last_login_at=user.last_login_at)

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


def complete_wechat_work_login(
    app, tenant, identity, detail, access_token, scope, login_mode,
    request_meta=None, redirect_uri=None, client_state=None, flow="hosted",
    bind_browser=False, browser_token_hash=None,
):
    """自托管与托管模式共享的登录完成逻辑：已有绑定直接登录；未绑定进入账号选择流程"""
    corpid = (app.wechat_work_corpid or "").strip()
    identity_type, identity_value = resolve_identity(identity)
    debug_log(
        logger,
        "[企微调试] 登录身份核验完成 app_key=%s flow=%s mode=%s identity_type=%s",
        app.app_key, flow, login_mode, identity_type,
    )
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

    if social:
        user = social.user
        if user.status != 1:
            raise WeChatWorkLoginError(
                ErrorCode.USER_DISABLED, "账号已被禁用", http_status=403
            )
        _save_social_identity_type(social, identity_type)
        debug_log(
            logger,
            "[企微调试] 已存在绑定，直接登录 app_key=%s flow=%s user_id=%s",
            app.app_key, flow, user.id,
        )
        return _issue_user_login_result(
            app, tenant, user, identity_type, identity_value, detail, mobile,
            False, login_mode,
        )
    if app.unpersisted_user_policy == "pass_without_persist":
        debug_log(
            logger,
            "[企微调试] 未绑定身份按策略免持久化登录 app_key=%s flow=%s",
            app.app_key, flow,
        )
        _write_login_audit(
            tenant, None, identity_type, False,
            result="success", reason="", login_mode=login_mode,
            app_id=app.id, app_key=app.app_key,
        )
        return _build_transient_result(
            app, tenant, identity_type, identity_value, detail, mobile, login_mode
        )

    raw_browser_token = secrets.token_urlsafe(32) if bind_browser else None
    corp_name = get_wechat_work_corp_name(app, access_token)
    if corp_name:
        detail = dict(detail or {})
        detail["corp_name"] = corp_name
    _pending, raw_token = create_pending_wechat_login(
        app, tenant, identity_type, identity_value, corpid, detail, mobile,
        scope, login_mode, redirect_uri, client_state, flow,
        browser_token=raw_browser_token,
        browser_token_hash=browser_token_hash,
    )
    debug_log(
        logger,
        "[企微调试] 未绑定企微身份，进入账号选择 app_key=%s flow=%s pending_login_id=%s",
        app.app_key, flow, _pending.id,
    )
    result = {
        "needs_account_choice": True,
        "pending_token": raw_token,
        "expires_in": PENDING_LOGIN_TTL_SECONDS,
    }
    if raw_browser_token:
        result["pending_browser_token"] = raw_browser_token
    return result


def _consume_pending_login(pending):
    updated = WeChatWorkPendingLogin.objects.filter(
        pk=pending.pk, used_at__isnull=True, expires_at__gt=timezone.now(),
    ).update(used_at=timezone.now())
    if not updated:
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "绑定请求已失效，请重新登录企业微信", http_status=400
        )


def _release_pending_login(pending):
    """后续步骤失败时释放已消费的临时凭证，允许用户修正后重试"""
    try:
        WeChatWorkPendingLogin.objects.filter(pk=pending.pk).update(used_at=None)
    except Exception as exc:
        logger.warning("释放企微登录临时凭证失败: %s", type(exc).__name__)


def complete_pending_wechat_login_with_existing_account(pending, account, password):
    """企微登录未绑定：选择已有账号，账号密码登录成功后绑定并签发 Token"""
    get_pending_login_for_update(pending)
    account = (account or "").strip()
    password = password or ""
    if not account or not password:
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "请输入账号和密码", http_status=400
        )
    user = User.objects.filter(
        Q(username__iexact=account) | Q(phone=account),
        tenant_id=pending.tenant_id,
        status=1,
    ).first()
    if user is None or not user.has_usable_password() or not user.check_password(password):
        raise WeChatWorkLoginError(
            ErrorCode.PARAM_INVALID, "账号或密码错误", http_status=400
        )
    return complete_pending_wechat_login_for_user(pending, user)


def complete_pending_wechat_login_for_user(pending, user):
    """已确认 UAIS 用户身份（密码或短信验证通过）后完成绑定与登录"""
    get_pending_login_for_update(pending)
    identity = _pending_identity(pending)
    if pending.mobile:
        identity["mobile"] = pending.mobile
    _consume_pending_login(pending)
    try:
        complete_wechat_work_bind(
            pending.app, pending.tenant, user, identity,
            pending.scope, pending.login_mode,
        )
        return _issue_user_login_result(
            pending.app, pending.tenant, user,
            pending.identity_type, pending.identity_value,
            pending.detail or {}, pending.mobile, False, pending.login_mode,
        )
    except Exception:
        _release_pending_login(pending)
        raise


def complete_pending_wechat_login_with_new_account(pending, password):
    """企微登录未绑定：选择没有账号，用户设密后按现有落库规则创建并绑定"""
    get_pending_login_for_update(pending)
    _validate_new_password(password)
    corpid = (pending.corpid or pending.app.wechat_work_corpid or "").strip()
    identity = _pending_identity(pending)
    social_open_id = f"{corpid}:{pending.identity_value}"
    detail = pending.detail or {}
    existing = SocialAccount.objects.filter(
        tenant_id=pending.tenant_id,
        provider="wechat_work",
        open_id=social_open_id,
    ).first()
    if existing is not None:
        raise WeChatWorkLoginError(
            ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
            IDENTITY_BOUND_OTHER_ACCOUNT_MESSAGE,
            http_status=409,
        )
    _consume_pending_login(pending)
    try:
        user = _create_user_and_social(
            pending.tenant, corpid, identity, pending.identity_type,
            pending.identity_value, detail, pending.scope, pending.mobile,
            social_open_id,
            auto_group_ids=pending.app.wechat_work_auto_group_ids,
            password=password, must_change_password=False,
        )
        social = SocialAccount.objects.filter(
            tenant_id=pending.tenant_id,
            provider="wechat_work",
            open_id=social_open_id,
        ).first()
        if social is not None:
            write_social_binding_audit(
                pending.tenant_id, user.id, user.nickname or user.username,
                "wechat_work.bind", social=social,
                detail={
                    "result": "success",
                    "already_bound": False,
                    "created_new_user": True,
                    "login_mode": pending.login_mode,
                    "app_id": pending.app_id,
                    "app_key": pending.app.app_key,
                },
            )
        return _issue_user_login_result(
            pending.app, pending.tenant, user,
            pending.identity_type, pending.identity_value, detail,
            pending.mobile, True, pending.login_mode,
        )
    except Exception:
        _release_pending_login(pending)
        raise


def serialize_social_account(social):
    extra = social.extra_data or {}
    return {
        "id": social.id,
        "provider": social.provider,
        "provider_display": social.get_provider_display(),
        "open_id": social.open_id,
        "union_id": social.union_id or "",
        "identity_type": social.identity_type or "",
        "corpid": extra.get("corpid") or wechat_work_open_id_corpid(social.open_id),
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


def _import_wechat_work_phone(tenant_id, user, identity, import_phone):
    """账号未填写手机号时，按需将企微手机号导入为账号手机号"""
    if not import_phone or (user.phone or "").strip():
        return False
    mobile = str((identity or {}).get("mobile") or "").strip()
    if not mobile:
        return False
    conflict = (
        User.objects.filter(tenant_id=tenant_id, phone=mobile)
        .exclude(pk=user.pk)
        .exists()
    )
    if conflict:
        logger.warning(
            "企微绑定导入手机号跳过: tenant_id=%s user_id=%s reason=手机号已被同租户其他账号使用",
            tenant_id, user.id,
        )
        return False
    try:
        User.objects.filter(pk=user.pk).update(phone=mobile)
    except IntegrityError:
        logger.warning(
            "企微绑定导入手机号失败: tenant_id=%s user_id=%s reason=手机号唯一约束冲突",
            tenant_id, user.id,
        )
        return False
    user.phone = mobile
    return True


def complete_wechat_work_bind(
    app, tenant, user, identity, scope, login_mode, import_phone=True
):
    """将企业微信身份显式绑定到当前已登录用户，不创建用户、不签发 Token"""
    corpid = (app.wechat_work_corpid or "").strip()
    identity_type, identity_value = resolve_identity(identity)
    debug_log(
        logger,
        "[企微调试] 完成绑定开始 app_key=%s user_id=%s mode=%s identity_type=%s",
        app.app_key, user.id, login_mode, identity_type,
    )
    social_open_id = f"{corpid}:{identity_value}"
    existing = SocialAccount.objects.filter(
        tenant_id=tenant.id, provider="wechat_work", open_id=social_open_id
    ).first()
    if existing is not None:
        if existing.user_id != user.id:
            debug_log(
                logger,
                "[企微调试] 绑定被拒绝 app_key=%s user_id=%s reason=该企微身份已绑定其他账号",
                app.app_key, user.id,
            )
            raise WeChatWorkLoginError(
                ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
                IDENTITY_BOUND_OTHER_ACCOUNT_MESSAGE,
                http_status=409,
            )
        _save_social_identity_type(existing, identity_type)
        social = existing
        already_bound = True
    else:
        conflict_account = find_same_corpid_binding_conflict(
            tenant.id, user.id, corpid, social_open_id
        )
        if conflict_account is not None:
            debug_log(
                logger,
                "[企微调试] 绑定被拒绝 app_key=%s user_id=%s "
                "reason=该账号在当前企业下已绑定其他企微身份 corpid=%s",
                app.app_key, user.id, corpid,
            )
            raise WeChatWorkLoginError(
                ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
                SAME_CORPID_BINDING_CONFLICT_MESSAGE,
                http_status=409,
            )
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
                    IDENTITY_BOUND_OTHER_ACCOUNT_MESSAGE,
                    http_status=409,
                )
            _save_social_identity_type(social, identity_type)
            already_bound = True
        else:
            already_bound = False

    phone_imported = _import_wechat_work_phone(
        tenant.id, user, identity, import_phone
    )
    debug_log(
        logger,
        "[企微调试] 绑定完成 app_key=%s user_id=%s already_bound=%s phone_imported=%s",
        app.app_key, user.id, already_bound, phone_imported,
    )
    write_social_binding_audit(
        tenant.id, user.id, user.nickname or user.username,
        "wechat_work.bind", social=social,
        detail={
            "result": "success",
            "already_bound": already_bound,
            "login_mode": login_mode,
            "app_id": app.id,
            "app_key": app.app_key,
            "phone_imported": phone_imported,
        },
    )
    return {
        "bound": True,
        "already_bound": already_bound,
        "phone_imported": phone_imported,
        "social_account": serialize_social_account(social),
        "user": {
            "id": user.id,
            "tenant_id": user.tenant_id,
            "username": user.username,
            "nickname": user.nickname,
            "user_type": user.user_type,
        },
    }
