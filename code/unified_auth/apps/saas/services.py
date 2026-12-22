import hashlib
import ipaddress
import logging
import os
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from apps.accounts.models import Tenant, User
from apps.audit.models import AuditLog
from apps.rbac.models import ApiPermission, Role, RolePermission, UserRole
from apps.saas.models import PlatformVerificationCode
from common.errors import BusinessError, ErrorCode
from common.utils import create_access_token, generate_refresh_token, new_session_id
from common.token_security import register_tenant_session
from services import email_service, sms_service

logger = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_PATTERN = re.compile(r"^1[3-9]\d{9}$")
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$")
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,32}$")
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")

SIGNUP_PURPOSE = "signup"


# ==================== 规范化与脱敏 ====================


def normalize_email(email) -> str:
    return str(email or "").strip().lower()


def normalize_phone(phone) -> str:
    value = re.sub(r"[\s-]", "", str(phone or ""))
    if value.startswith("+86"):
        value = value[3:]
    elif value.startswith("86") and len(value) == 13:
        value = value[2:]
    return value


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    if not domain:
        return "***"
    if len(name) > 2:
        return f"{name[:2]}***@{domain}"
    return f"{name[:1]}***@{domain}"


def mask_phone(phone: str) -> str:
    if len(phone) >= 7:
        return f"{phone[:3]}****{phone[-4:]}"
    return "****"


def _valid_ip(ip) -> str:
    try:
        ipaddress.ip_address(str(ip))
        return str(ip)
    except ValueError:
        return None


# ==================== 可用性判定 ====================


def get_signup_channels() -> list:
    """当前可用注册通道：email 恒启用（配置齐全时）；sms 仅在平台短信配置齐全时生效"""
    channels = []
    configured = list(settings.SAAS_SIGNUP_CHANNELS or [])
    if "email" in configured and email_service.is_email_configured():
        channels.append("email")
    if "sms" in configured and sms_service.is_platform_sms_configured():
        channels.append("sms")
    return channels


def is_signup_enabled() -> bool:
    return bool(settings.SAAS_SIGNUP_ENABLED and "email" in get_signup_channels())


def is_phone_verification_required() -> bool:
    return "sms" in get_signup_channels()


def get_password_policy() -> dict:
    return {
        "min_length": int(os.getenv("PASSWORD_MIN_LENGTH", "8")),
        "require_digit": os.getenv("PASSWORD_MUST_HAVE_DIGIT", "false").lower() == "true",
        "require_upper": os.getenv("PASSWORD_MUST_HAVE_UPPER", "false").lower() == "true",
    }


def get_signup_config() -> dict:
    channels = get_signup_channels()
    email_ready = "email" in channels
    return {
        "enabled": bool(settings.SAAS_SIGNUP_ENABLED and email_ready),
        "channels": channels,
        "email_required": True,
        "phone_verification_required": "sms" in channels,
        "terms_version": settings.PLATFORM_TERMS_VERSION,
        "terms_url": settings.PLATFORM_TERMS_URL,
        "privacy_url": settings.PLATFORM_PRIVACY_URL,
        "password_policy": get_password_policy(),
        "slug_pattern": SLUG_PATTERN.pattern,
        "captcha_enabled": bool(settings.SAAS_SIGNUP_CAPTCHA_ENABLED),
        "code_ttl": int(settings.SAAS_SIGNUP_CODE_TTL_SECONDS),
        "code_cooldown": int(settings.SAAS_SIGNUP_CODE_COOLDOWN_SECONDS),
    }


# ==================== 验证码 ====================


def _hash_code(target: str, channel: str, code: str) -> str:
    raw = f"{target}|{channel}|{code}|{settings.SECRET_KEY}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _raise_rate_limit(message: str):
    raise BusinessError(ErrorCode.RATE_LIMIT_EXCEEDED, message=message)


def _day_start():
    now = timezone.now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _validate_signup_channel_target(channel: str, target) -> str:
    if channel == "email":
        normalized = normalize_email(target)
        if not normalized or len(normalized) > 128 or not EMAIL_PATTERN.match(normalized):
            raise BusinessError(ErrorCode.PARAM_INVALID, message="邮箱格式不正确")
        return normalized
    if channel == "sms":
        normalized = normalize_phone(target)
        if not PHONE_PATTERN.match(normalized):
            raise BusinessError(ErrorCode.PARAM_INVALID, message="手机号格式不正确，请输入 11 位中国大陆手机号")
        return normalized
    raise BusinessError(ErrorCode.PARAM_INVALID, message="不支持的验证通道")


def send_signup_code(channel: str, target, ip_address: str = "", captcha_token: str = "") -> dict:
    """发送注册验证码（邮箱/短信），含冷却、目标日限、IP 时限与平台短信日总量闸门"""
    if not settings.SAAS_SIGNUP_ENABLED:
        raise BusinessError(ErrorCode.SIGNUP_DISABLED)

    channel = str(channel or "").strip().lower()
    normalized = _validate_signup_channel_target(channel, target)

    channels = get_signup_channels()
    if channel not in channels:
        if channel == "email":
            raise BusinessError(ErrorCode.SIGNUP_SEND_FAILED, message="邮件通道不可用")
        raise BusinessError(ErrorCode.SIGNUP_SEND_FAILED, message="短信通道不可用")

    if settings.SAAS_SIGNUP_CAPTCHA_ENABLED and not str(captcha_token or "").strip():
        raise BusinessError(ErrorCode.PARAM_INVALID, message="请完成人机验证")

    now = timezone.now()
    day_start = _day_start()
    purpose = SIGNUP_PURPOSE

    # 同目标 60 秒冷却
    latest = (
        PlatformVerificationCode.objects.filter(
            target=normalized, channel=channel, purpose=purpose
        )
        .order_by("-created_at", "-id")
        .first()
    )
    cooldown = int(settings.SAAS_SIGNUP_CODE_COOLDOWN_SECONDS)
    if latest and (now - latest.created_at).total_seconds() < cooldown:
        _raise_rate_limit("验证码发送过于频繁，请稍后再试")

    # 同目标每日发送上限（邮箱/短信分别计数）
    target_daily = PlatformVerificationCode.objects.filter(
        target=normalized,
        channel=channel,
        purpose=purpose,
        created_at__gte=day_start,
    ).count()
    if target_daily >= int(settings.SAAS_SIGNUP_CODE_DAILY_LIMIT):
        _raise_rate_limit("该账号今日验证码发送次数已达上限，请明天再试")

    # 同 IP 每小时发送上限（每通道分别计数）
    if ip_address:
        ip_hourly = PlatformVerificationCode.objects.filter(
            ip_address=ip_address,
            channel=channel,
            purpose=purpose,
            created_at__gte=now - timedelta(hours=1),
        ).count()
        if ip_hourly >= int(settings.SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT):
            _raise_rate_limit("当前网络验证码发送过于频繁，请稍后再试")

    # 平台每日短信总量闸门
    if channel == "sms":
        sms_daily_total = PlatformVerificationCode.objects.filter(
            channel="sms", purpose=purpose, created_at__gte=day_start
        ).count()
        if sms_daily_total >= int(settings.SAAS_SIGNUP_DAILY_SMS_TOTAL):
            logger.warning("平台注册短信日总量已达上限，已停止发送")
            _raise_rate_limit("平台今日短信发送额度已用完，请明天再试或使用邮箱验证")

    # 同目标旧验证码作废
    PlatformVerificationCode.objects.filter(
        target=normalized, channel=channel, purpose=purpose, used_at__isnull=True
    ).update(used_at=now)

    code = f"{secrets.randbelow(1000000):06d}"
    ttl = int(settings.SAAS_SIGNUP_CODE_TTL_SECONDS)
    record = PlatformVerificationCode.objects.create(
        target=normalized,
        channel=channel,
        purpose=purpose,
        code_hash=_hash_code(normalized, channel, code),
        expires_at=now + timedelta(seconds=ttl),
        ip_address=str(ip_address or "")[:64],
    )

    try:
        if channel == "email":
            email_service.send_verification_email(normalized, code)
        else:
            ok, error_msg = sms_service.send_sms(normalized, code, tenant=None)
            if not ok:
                logger.warning("注册短信验证码发送失败: %s", error_msg)
                raise BusinessError(ErrorCode.SIGNUP_SEND_FAILED)
    except BusinessError:
        record.used_at = timezone.now()
        record.save(update_fields=["used_at"])
        raise
    except Exception as exc:
        logger.error("注册验证码发送异常(%s): %s", channel, exc)
        record.used_at = timezone.now()
        record.save(update_fields=["used_at"])
        raise BusinessError(ErrorCode.SIGNUP_SEND_FAILED)

    masked = mask_email(normalized) if channel == "email" else mask_phone(normalized)
    try:
        AuditLog.objects.create(
            tenant=None,
            action="platform.signup.code_sent",
            resource_type="verification_code",
            resource_id=record.id,
            detail={"channel": channel, "target": masked},
            ip_address=_valid_ip(ip_address),
        )
    except Exception:
        pass

    return {
        "expires_in": ttl,
        "cooldown": cooldown,
        "channel": channel,
    }


def verify_signup_code(channel: str, target: str, code: str, consume: bool = False,
                       purpose: str = SIGNUP_PURPOSE) -> PlatformVerificationCode:
    """校验注册验证码：过期 -11003、错误 -11002、5 次错误作废、已用不可复用"""
    code = str(code or "").strip()
    if not code:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="验证码不能为空")

    channel_label = "邮箱" if channel == "email" else "短信"
    qs = PlatformVerificationCode.objects.filter(
        target=target, channel=channel, purpose=purpose, used_at__isnull=True
    ).order_by("-created_at", "-id")
    if consume and connection.in_atomic_block:
        qs = qs.select_for_update()
    record = qs.first()
    if record is None:
        raise BusinessError(
            ErrorCode.SIGNUP_CODE_INVALID, message=f"{channel_label}验证码错误或已失效"
        )

    now = timezone.now()
    if record.expires_at <= now:
        raise BusinessError(
            ErrorCode.SIGNUP_CODE_EXPIRED, message=f"{channel_label}验证码已过期，请重新获取"
        )

    max_attempts = int(settings.SAAS_SIGNUP_CODE_MAX_ATTEMPTS)
    if record.attempts >= max_attempts:
        record.used_at = now
        record.save(update_fields=["used_at"])
        raise BusinessError(
            ErrorCode.SIGNUP_CODE_INVALID, message=f"{channel_label}验证码错误或已失效"
        )

    if not constant_time_compare(record.code_hash, _hash_code(target, channel, code)):
        record.attempts += 1
        update_fields = ["attempts"]
        if record.attempts >= max_attempts:
            record.used_at = now
            update_fields.append("used_at")
        record.save(update_fields=update_fields)
        raise BusinessError(
            ErrorCode.SIGNUP_CODE_INVALID, message=f"{channel_label}验证码错误"
        )

    if consume:
        record.used_at = now
        record.save(update_fields=["used_at"])
    return record


# ==================== 注册开通 ====================


def _require_text(data: dict, key: str) -> str:
    value = str(data.get(key, "") or "").strip()
    return value


def _validate_password(password: str) -> None:
    policy = get_password_policy()
    if len(password) < policy["min_length"]:
        raise BusinessError(
            ErrorCode.PARAM_INVALID, message=f"密码长度不能少于 {policy['min_length']} 位"
        )
    if len(password) > 128:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="密码长度不能超过 128 位")
    if policy["require_digit"] and not re.search(r"\d", password):
        raise BusinessError(ErrorCode.PARAM_INVALID, message="密码必须包含数字")
    if policy["require_upper"] and not re.search(r"[A-Z]", password):
        raise BusinessError(ErrorCode.PARAM_INVALID, message="密码必须包含大写字母")


def check_slug_available(slug: str) -> dict:
    """租户标识可用性检查，返回 {available, reason}"""
    value = str(slug or "").strip()
    if not value:
        return {"available": False, "reason": "租户标识不能为空"}
    if not SLUG_PATTERN.match(value):
        return {
            "available": False,
            "reason": "租户标识需为 3~32 位小写字母、数字或连字符，且不能以连字符开头或结尾",
        }
    if value in (settings.SAAS_RESERVED_SLUGS or []):
        return {"available": False, "reason": "该租户标识为系统保留字，不可使用"}
    if Tenant.objects.filter(slug=value).exists():
        return {"available": False, "reason": "该租户标识已被占用"}
    return {"available": True, "reason": ""}


def register_tenant(data: dict, ip_address: str = "", user_agent: str = "") -> dict:
    """自助注册并开通租户（原子事务），成功后返回管理端登录凭证与租户/管理员信息"""
    if not settings.SAAS_SIGNUP_ENABLED:
        raise BusinessError(ErrorCode.SIGNUP_DISABLED)
    if not is_signup_enabled():
        raise BusinessError(ErrorCode.SIGNUP_DISABLED, message="平台开放注册暂未开放（邮件通道未就绪）")

    phone_verification_required = is_phone_verification_required()

    tenant_name = _require_text(data, "tenant_name")
    slug = _require_text(data, "slug")
    username = _require_text(data, "username")
    email = normalize_email(data.get("email"))
    email_code = _require_text(data, "email_code")
    phone = normalize_phone(data.get("phone"))
    phone_code = _require_text(data, "phone_code")
    password = str(data.get("password", "") or "")
    agreed_terms = data.get("agreed_terms")

    if not tenant_name:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="企业/团队名称不能为空")
    if len(tenant_name) < 2 or len(tenant_name) > 64:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="企业/团队名称长度需为 2~64 个字符")
    if HTML_TAG_PATTERN.search(tenant_name):
        raise BusinessError(ErrorCode.PARAM_INVALID, message="企业/团队名称不能包含 HTML 标签")

    if not SLUG_PATTERN.match(slug):
        raise BusinessError(
            ErrorCode.PARAM_INVALID,
            message="租户标识需为 3~32 位小写字母、数字或连字符，且不能以连字符开头或结尾",
        )

    if not USERNAME_PATTERN.match(username):
        raise BusinessError(ErrorCode.PARAM_INVALID, message="管理员用户名需为 3~32 位字母、数字或下划线")

    if not email or len(email) > 128 or not EMAIL_PATTERN.match(email):
        raise BusinessError(ErrorCode.PARAM_INVALID, message="邮箱格式不正确")
    if not email_code:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="邮箱验证码不能为空")

    if not phone or not PHONE_PATTERN.match(phone):
        raise BusinessError(
            ErrorCode.PARAM_INVALID, message="手机号格式不正确，请输入 11 位中国大陆手机号"
        )
    if phone_verification_required and not phone_code:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="手机验证码不能为空")

    _validate_password(password)

    if agreed_terms is not True:
        raise BusinessError(ErrorCode.PARAM_INVALID, message="请阅读并同意用户协议与隐私政策")

    # 租户标识不可用（保留字/已占用）
    if slug in (settings.SAAS_RESERVED_SLUGS or []):
        raise BusinessError(ErrorCode.SIGNUP_SLUG_UNAVAILABLE, message="该租户标识为系统保留字，不可使用")
    if Tenant.objects.filter(slug=slug).exists():
        raise BusinessError(ErrorCode.SIGNUP_SLUG_UNAVAILABLE)

    # 验证码预校验（不消费）
    verify_signup_code("email", email, email_code, consume=False)
    if phone_verification_required:
        verify_signup_code("sms", phone, phone_code, consume=False)

    # 唯一性
    if User.objects.filter(username=username).filter(Q(is_staff=True) | Q(is_superuser=True)).exists():
        raise BusinessError(ErrorCode.SIGNUP_USERNAME_OCCUPIED)
    if Tenant.objects.filter(source="self_service", contact_email=email).exists():
        raise BusinessError(ErrorCode.SIGNUP_TARGET_REGISTERED, message="该邮箱已注册过租户")
    if phone_verification_required and Tenant.objects.filter(
        source="self_service", contact_phone=phone
    ).exists():
        raise BusinessError(ErrorCode.SIGNUP_TARGET_REGISTERED, message="该手机号已注册过租户")

    # 同 IP 每日成功注册上限
    if ip_address:
        ip_daily = Tenant.objects.filter(
            source="self_service",
            registered_ip=ip_address,
            created_at__gte=_day_start(),
        ).count()
        if ip_daily >= int(settings.SAAS_SIGNUP_IP_DAILY_LIMIT):
            _raise_rate_limit("当前网络今日注册数量已达上限，请明天再试")

    npw = timezone.now()
    try:
        with transaction.atomic():
            # 事务内消费验证码（失败回滚则不消费）
            verify_signup_code("email", email, email_code, consume=True)
            if phone_verification_required:
                verify_signup_code("sms", phone, phone_code, consume=True)

            tenant = Tenant.objects.create(
                name=tenant_name,
                slug=slug,
                status=True,
                source="self_service",
                contact_email=email,
                contact_phone=phone,
                terms_version=settings.PLATFORM_TERMS_VERSION,
                terms_accepted_at=npw,
                registered_ip=str(ip_address or "")[:64],
            )

            user = User(
                tenant=tenant,
                username=username,
                user_type="internal",
                email=email,
                phone=phone,
                nickname=username,
                status=1,
                is_staff=True,
                is_superuser=False,
            )
            user.set_password(password)
            user.save()

            role = Role.objects.create(tenant=tenant, name="管理员", code="admin")
            permissions = list(ApiPermission.objects.all())
            if permissions:
                RolePermission.objects.bulk_create(
                    [RolePermission(role=role, permission=p) for p in permissions]
                )
            UserRole.objects.create(user=user, role=role)

            AuditLog.objects.create(
                tenant=tenant,
                actor_id=user.id,
                actor_name=user.username,
                action="platform.signup.create",
                resource_type="tenant",
                resource_id=tenant.id,
                detail={
                    "slug": tenant.slug,
                    "email": mask_email(email),
                    "phone": mask_phone(phone),
                    "terms_version": settings.PLATFORM_TERMS_VERSION,
                },
                ip_address=_valid_ip(ip_address),
                user_agent=str(user_agent or "")[:512] or None,
            )
    except IntegrityError as exc:
        message = str(exc).lower()
        if "slug" in message:
            raise BusinessError(ErrorCode.SIGNUP_SLUG_UNAVAILABLE)
        if "username" in message:
            raise BusinessError(ErrorCode.SIGNUP_USERNAME_OCCUPIED)
        raise BusinessError(ErrorCode.PARAM_INVALID, message="注册信息冲突，请检查后重试")

    user.last_login_at = npw
    user.save(update_fields=["last_login_at"])

    sid = new_session_id()
    claims = {
        "user_id": user.id,
        "tenant_id": tenant.id,
        "user_type": user.user_type,
        "provider": "password",
        "login_mode": "admin",
        "sid": sid,
    }
    access_token = create_access_token(claims)
    refresh_token = generate_refresh_token(claims)
    register_tenant_session(tenant.id, sid)

    try:
        AuditLog.objects.create(
            tenant=tenant,
            actor_id=user.id,
            actor_name=user.username,
            action="admin.login",
            ip_address=_valid_ip(ip_address),
            user_agent=str(user_agent or "")[:512] or None,
        )
    except Exception:
        pass

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "tenant": {
            "id": tenant.id,
            "uuid": str(tenant.uuid),
            "name": tenant.name,
            "slug": tenant.slug,
        },
        "admin": {
            "user_id": user.id,
            "username": user.username,
        },
        "is_staff": True,
        "is_superuser": False,
        "is_superadmin": False,
        # 与 admin_login_view 响应兼容，便于管理端直接复用登录态存储
        "tenant_id": tenant.id,
        "tenant_name": tenant.name,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
    }
