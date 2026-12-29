from django.conf import settings
from django.shortcuts import render
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from rest_framework.decorators import api_view
from rest_framework.response import Response
from common.response import success, error, apply_no_store
from common.errors import BusinessError, ErrorCode
from common.utils import (
    decode_access_token, create_access_token, generate_refresh_token,
    is_superadmin_credentials, new_session_id,
)
from common.token_security import (
    CacheUnavailableError,
    consume_refresh_jti,
    is_token_revoked,
    register_tenant_session,
    revoke_sid,
    revoke_token_claims,
    token_remaining_ttl,
)
from common.redaction import redact_text
from services.sms_service import send_sms, generate_code
from services.quota_service import check_quota
from apps.applications.models import Application
from .models import Tenant, User, SocialAccount, UserProfile
from apps.audit.models import AuditLog
from .serializers import (
    LoginSerializer, SmsSendSerializer, SmsLoginSerializer, SmsVerifySerializer,
    SocialLoginSerializer, WechatLoginSerializer, RefreshSerializer, UserInfoSerializer,
    UpdateUserInfoSerializer, ChangePasswordSerializer, PwdResetSerializer,
    PasswordChangeSubmitSerializer, UserProfileSerializer, UpdateUserProfileSerializer,
)
from .password_change import (
    create_password_change_entry, exchange_password_change_ticket, submit_password_change,
)
from .wechat_work_service import serialize_social_account, write_social_binding_audit


def _app_claims(request):
    app = getattr(request, "app", None)
    if app is None:
        return {}
    return {"app_id": app.id, "app_key": app.app_key}


def _issue_token_pair(base_claims, provider, login_mode, request=None, app_bound=True):
    sid = new_session_id()
    claims = dict(base_claims)
    if app_bound and request is not None:
        claims.update(_app_claims(request))
    claims["provider"] = provider
    claims["login_mode"] = login_mode
    claims["sid"] = sid
    register_tenant_session(claims.get("tenant_id"), sid)
    return create_access_token(claims), generate_refresh_token(claims)


def _resolve_login_return_url(request, raw_return_url):
    """校验登录后回跳地址：须命中当前应用 cors_origins 信任域，返回 (url, error_response)。"""
    from urllib.parse import urlparse

    value = raw_return_url.strip() if isinstance(raw_return_url, str) else ""
    if not value:
        return None, None
    if len(value) > 512:
        return None, Response(
            error(ErrorCode.PARAM_INVALID, message="return_url 长度不能超过 512 个字符"),
            status=400,
        )
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, Response(
            error(ErrorCode.PARAM_INVALID, message="return_url 必须是合法的 HTTP(S) 地址"),
            status=400,
        )
    app = getattr(request, "app", None)
    allowed = set()
    for item in ((app.cors_origins if app else None) or []):
        if not isinstance(item, str) or not item.strip():
            continue
        item_parsed = urlparse(item.strip())
        if item_parsed.scheme in ("http", "https") and item_parsed.netloc:
            allowed.add(f"{item_parsed.scheme}://{item_parsed.netloc}".lower())
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    if origin not in allowed:
        return None, Response(
            error(ErrorCode.PARAM_INVALID, message="return_url 不在应用信任域列表内"),
            status=400,
        )
    return value, None


def _issue_login_bind_url(
    request, app, user, verification_method="password", return_url=None,
):
    """为刚完成非企微登录的用户签发已二验的托管绑定票据，返回绑定页地址。"""
    from apps.accounts.models import WeChatWorkBindTicket
    from apps.wework.bind_channel import build_bind_url, issue_bind_ticket

    ua = (request.META.get("HTTP_USER_AGENT") or "").lower()
    scene = "oauth" if "wxwork" in ua else "qr"
    scope = "snsapi_base" if scene == "oauth" else ""
    redirect_uri = return_url or request.build_absolute_uri("/wecom-bind/result")
    ticket, raw_ticket = issue_bind_ticket(
        app, user.tenant, user, redirect_uri, scene=scene, scope=scope,
    )
    WeChatWorkBindTicket.objects.filter(id=ticket.id).update(
        verified_at=timezone.now(), verification_method=verification_method
    )
    return build_bind_url(request, raw_ticket)


def _wechat_work_bind_guide(
    request, user, verification_method="password", return_url=None,
):
    """返回当前应用企业微信绑定状态与引导绑定入口（未配置/未开启时均为不提示）。"""
    data = {
        "wechat_work_bound": False,
        "wechat_work_bind_required": False,
        "wechat_work_bind_url": None,
    }
    app = getattr(request, "app", None)
    if app is None or user is None or not user.tenant_id:
        return data
    from .wechat_work_service import (
        get_wechat_work_binding,
        is_wechat_work_login_ready,
    )
    if not is_wechat_work_login_ready(app):
        return data
    corpid = (app.wechat_work_corpid or "").strip()
    if get_wechat_work_binding(user.tenant_id, user.id, corpid) is not None:
        data["wechat_work_bound"] = True
        return data
    data["wechat_work_bind_required"] = bool(app.wechat_work_force_bind)
    data["wechat_work_bind_url"] = _issue_login_bind_url(
        request, app, user, verification_method, return_url=return_url
    )
    return data


@api_view(["POST"])
def login(request):
    ser = LoginSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    username = ser.validated_data["username"]
    password = ser.validated_data["password"]
    return_url, return_url_error = _resolve_login_return_url(
        request, ser.validated_data.get("return_url")
    )
    if return_url_error is not None:
        return return_url_error

    ip_address = request.META.get('REMOTE_ADDR', '')
    user_agent = request.META.get('HTTP_USER_AGENT', '')

    superadmin = is_superadmin_credentials(username, password)
    if superadmin:
        access_token, refresh_token = _issue_token_pair(
            {"username": username, "is_superadmin": True, "tenant_id": None},
            provider="password", login_mode="superadmin",
        )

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
            "token": access_token,
            "refresh_token": refresh_token,
            "username": username,
            "is_superadmin": True,
            "is_superuser": True,
            "is_staff": True,
        })))

    # username/phone 仅租户内唯一，按当前应用所属租户查询
    user = User.objects.filter(
        Q(username=username) | Q(phone=username),
        tenant_id=request.tenant_id,
    ).first()
    if user is None:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=404)
    if user.tenant_id and not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)
    if user.status == 0:
        return Response(error(ErrorCode.USER_DISABLED), status=403)
    if not user.check_password(password):
        return Response(error(ErrorCode.PARAM_INVALID, message="密码错误"), status=400)

    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at"])

    access_token, refresh_token = _issue_token_pair({
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }, provider="password", login_mode="password", request=request)

    from apps.tags.models import UserTagBinding
    tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
    return apply_no_store(Response(success({
        "token": access_token,
        "refresh_token": refresh_token,
        "user_id": user.id,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
        "is_superuser": user.is_superuser,
        "is_staff": user.is_staff,
        "must_change_password": bool(user.must_change_password),
        "tags": tag_names,
        **_wechat_work_bind_guide(request, user, "password", return_url=return_url),
    })))


def _dispatch_sms_code(
    phone, ip, code_cache_key, app_key=None, tenant=None, deliver=True
):
    """
    发送短信验证码的公共流程：限频检查 + 生成验证码 + 发送 + 缓存。

    code_cache_key: 验证码缓存 key（如 sms:{phone} / sms:pwd:{phone}，用于区分用途防重放）
    tenant: 可直接指定租户（使用租户自定义短信渠道），未指定时从 app_key 推导
    deliver: 是否实际投递短信；未注册手机号场景传 False，仍生成并缓存验证码，
             保持限频与响应行为一致，避免通过短信接口枚举手机号注册状态
    返回 (success: bool, response_or_none)
    """
    from django.core.cache import cache

    # ---- 同一手机号冷却期检查（默认60秒内不可重复发送） ----
    phone_cooldown_key = f"sms:rate:phone:{phone}"
    if cache.get(phone_cooldown_key):
        return False, Response(
            error(ErrorCode.RATE_LIMIT_EXCEEDED, message="短信发送太频繁，请稍后再试"),
            status=429,
        )

    # ---- 同一手机号每日上限检查 ----
    phone_daily_key = f"sms:daily:phone:{phone}:{timezone.now().strftime('%Y%m%d')}"
    phone_daily_count = cache.get(phone_daily_key) or 0
    daily_limit = getattr(settings, 'SMS_PHONE_DAILY_LIMIT', 5)
    if phone_daily_count >= daily_limit:
        return False, Response(
            error(ErrorCode.RATE_LIMIT_EXCEEDED, message="该手机号今日短信发送次数已达上限"),
            status=429,
        )

    # ---- 同一IP短信专用限频 ----
    ip_rate_key = f"sms:rate:ip:{ip}"
    ip_max_per_minute = getattr(settings, 'SMS_IP_RATE_PER_MINUTE', 10)

    # 用列表结构 + TTL 实现滑动窗口
    ip_records = cache.get(ip_rate_key) or []
    now = timezone.now().timestamp()
    ip_records = [t for t in ip_records if now - t < 60]
    if len(ip_records) >= ip_max_per_minute:
        return False, Response(
            error(ErrorCode.RATE_LIMIT_EXCEEDED, message="IP请求太频繁，请稍后再试"),
            status=429,
        )

    code = generate_code()

    if tenant is None and app_key:
        app = Application.objects.filter(app_key=app_key, status=True).first()
        if app:
            tenant = Tenant.objects.filter(id=app.tenant_id).first()

    if deliver:
        ok, msg = send_sms(phone, code, tenant=tenant)
        if not ok:
            return False, Response(
                error(ErrorCode.SMS_SEND_FAILED, message=msg),
                status=500,
            )

    # 发送成功后才更新限频计数器
    cooldown_sec = getattr(settings, 'SMS_PHONE_COOLDOWN_SECONDS', 60)
    cache.set(phone_cooldown_key, 1, timeout=cooldown_sec)
    cache.set(phone_daily_key, phone_daily_count + 1, timeout=86400)
    ip_records.append(now)
    cache.set(ip_rate_key, ip_records, timeout=60)

    cache.set(code_cache_key, code, timeout=300)

    if deliver and tenant is not None:
        try:
            AuditLog.objects.create(
                tenant=tenant,
                action="sms.send",
                resource_type="sms",
                detail={"phone": f"{phone[:3]}****{phone[-4:]}" if len(phone) >= 7 else "****"},
                ip_address=ip or None,
            )
        except Exception:
            pass

    return True, None


@api_view(["POST"])
def sms_send(request):
    ser = SmsSendSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    phone = ser.validated_data["phone"]
    ip = request.META.get('REMOTE_ADDR', '')
    app_key = ser.validated_data.get("app_key")

    ok, err_response = _dispatch_sms_code(phone, ip, f"sms:{phone}", app_key=app_key)
    if not ok:
        return err_response

    return Response(success({"phone": phone}))


def _get_or_create_phone_user(tenant, phone):
    """
    按手机号查找用户，不存在则自动创建外部用户。

    手机号/用户名仅租户内唯一，不同租户允许重复。
    返回 (user, created)，user 可能为 None（创建失败且兜底仍查不到）。
    """
    user = User.objects.filter(tenant=tenant, phone=phone).first()
    created = False

    if user is None:
        # 兼容历史数据：可能用户名就是手机号
        user = User.objects.filter(tenant=tenant, username=phone).first()
        if user is None:
            try:
                with transaction.atomic():
                    # 并发兜底：可能在其他事务中已创建
                    user = User.objects.filter(tenant=tenant, phone=phone).first()
                    if user is None:
                        user = User.objects.filter(tenant=tenant, username=phone).first()
                    if user is None:
                        check_quota(tenant, "max_users")
                        user = User.objects.create(
                            tenant=tenant,
                            phone=phone,
                            username=phone,
                            user_type="external",
                            nickname=f"用户{phone[-4:]}",
                        )
                        created = True
            except BusinessError:
                raise
            except Exception:
                user = User.objects.filter(tenant=tenant, phone=phone).first()
                if user is None:
                    user = User.objects.filter(tenant=tenant, username=phone).first()

    return user, created


@api_view(["POST"])
def send_pwd_code(request):
    """
    向当前登录用户绑定的手机号发送修改密码验证码。
    手机号从用户 token 解析（user_id -> user.phone），不接受请求方指定。
    验证码缓存于 sms:pwd:{phone}，与登录验证码（sms:{phone}）隔离，防止重放混用。
    """
    user = getattr(request, "user", None)
    if user is None:
        return Response(error(ErrorCode.TOKEN_INVALID, message="缺少用户身份"), status=401)
    if not user.phone:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="当前用户未绑定手机号，无法发送改密验证码"),
            status=400,
        )

    ip = request.META.get('REMOTE_ADDR', '')
    ok, err_response = _dispatch_sms_code(user.phone, ip, f"sms:pwd:{user.phone}")
    if not ok:
        return err_response

    return Response(success({"phone": user.phone}))


@api_view(["POST"])
def reset_password(request):
    """
    通过手机验证码修改当前用户密码（无需原密码）。
    手机号从用户 token 解析，验证码为 send_pwd_code 发送、缓存于 sms:pwd:{phone} 的一次性验证码。
    验证通过后立即删除验证码并更新密码。
    """
    user = getattr(request, "user", None)
    if user is None:
        return Response(error(ErrorCode.TOKEN_INVALID, message="缺少用户身份"), status=401)
    if not user.phone:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="当前用户未绑定手机号，无法重置密码"),
            status=400,
        )

    ser = PwdResetSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    from django.core.cache import cache
    cached_code = cache.get(f"sms:pwd:{user.phone}")
    if cached_code is None:
        return Response(
            error(ErrorCode.SMS_CODE_EXPIRED, message="验证码已过期，请重新获取"),
            status=400,
        )
    if cached_code != ser.validated_data["code"]:
        return Response(
            error(ErrorCode.SMS_CODE_INVALID, message="验证码错误"),
            status=400,
        )

    cache.delete(f"sms:pwd:{user.phone}")

    user.set_password(ser.validated_data["new_password"])
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password"])
    return Response(success())


@api_view(["POST"])
def sms_verify(request):
    """验证短信验证码是否匹配，不执行登录。用于修改手机号前号主确认等场景。"""
    ser = SmsVerifySerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    phone = ser.validated_data["phone"]
    code = ser.validated_data["code"]

    from django.core.cache import cache
    cached_code = cache.get(f"sms:{phone}")

    if cached_code is None:
        return Response(
            error(ErrorCode.SMS_CODE_EXPIRED, message="验证码已过期，请重新获取"),
            status=400,
        )

    if cached_code != code:
        return Response(
            error(ErrorCode.SMS_CODE_INVALID, message="验证码错误"),
            status=400,
        )

    return Response(success({"verified": True}))


@api_view(["POST"])
def sms_login(request):
    ser = SmsLoginSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    phone = ser.validated_data["phone"]
    code = ser.validated_data["code"]
    return_url, return_url_error = _resolve_login_return_url(
        request, ser.validated_data.get("return_url")
    )
    if return_url_error is not None:
        return return_url_error

    from django.core.cache import cache
    cached = cache.get(f"sms:{phone}")
    if cached is None:
        return Response(error(ErrorCode.SMS_CODE_EXPIRED), status=400)
    if cached != code:
        return Response(error(ErrorCode.SMS_CODE_INVALID), status=400)

    cache.delete(f"sms:{phone}")

    # 按当前应用所属租户查找用户（手机号仅租户内唯一）
    tenant = Tenant.objects.filter(id=request.tenant_id).first()
    if tenant is None:
        return Response(error(ErrorCode.TENANT_NOT_FOUND), status=400)
    if not tenant.status:
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)

    # 按手机号查找用户，不存在则自动创建
    user, created = _get_or_create_phone_user(tenant, phone)

    # 如果仍然没有找到用户，返回错误
    if user is None:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=400)
    
    if user.status == 0:
        return Response(error(ErrorCode.USER_DISABLED), status=403)

    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at"])

    access_token, refresh_token = _issue_token_pair({
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }, provider="sms", login_mode="sms", request=request)

    from apps.tags.models import UserTagBinding
    tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
    return apply_no_store(Response(success({
        "token": access_token,
        "refresh_token": refresh_token,
        "user_id": user.id,
        "is_new": created,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
        "is_superuser": user.is_superuser,
        "is_staff": user.is_staff,
        "must_change_password": bool(user.must_change_password),
        "tags": tag_names,
        **_wechat_work_bind_guide(request, user, "sms", return_url=return_url),
    })))


@api_view(["POST"])
def social_login(request):
    ser = SocialLoginSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    provider = ser.validated_data["provider"]
    code = ser.validated_data["code"]
    app_key = ser.validated_data.get("app_key")
    return_url, return_url_error = _resolve_login_return_url(
        request, ser.validated_data.get("return_url")
    )
    if return_url_error is not None:
        return return_url_error

    app_wechat_config = {}
    mock_mode = False
    social_app = None
    if provider in ("wechat_mp", "wechat_web"):
        if not app_key:
            if not getattr(settings, 'MOCK_ENABLED', False):
                return Response(error(ErrorCode.WECHAT_NOT_CONFIGURED), status=400)
            mock_mode = True
        else:
            app = Application.objects.filter(app_key=app_key, status=True).first()
            if not app:
                return Response(error(ErrorCode.APP_KEY_INVALID), status=400)
            social_app = app
            if provider == "wechat_mp":
                if app.wechat_mp_app_id and app.wechat_mp_app_secret:
                    app_wechat_config = {
                        "app_id": app.wechat_mp_app_id,
                        "app_secret": app.wechat_mp_app_secret,
                    }
                elif not getattr(settings, 'MOCK_ENABLED', False):
                    return Response(error(ErrorCode.WECHAT_NOT_CONFIGURED), status=400)
                else:
                    mock_mode = True
            elif provider == "wechat_web":
                if app.wechat_web_app_id and app.wechat_web_app_secret:
                    app_wechat_config = {
                        "app_id": app.wechat_web_app_id,
                        "app_secret": app.wechat_web_app_secret,
                    }
                elif not getattr(settings, 'MOCK_ENABLED', False):
                    return Response(error(ErrorCode.WECHAT_NOT_CONFIGURED), status=400)
                else:
                    mock_mode = True

    if mock_mode:
        open_id = f"mock_{provider}_{code[:8]}"
        union_id = None
    elif app_wechat_config:
        try:
            open_id, union_id = _exchange_wechat_code(provider, code, app_wechat_config)
        except ValueError as e:
            return Response(error(ErrorCode.WECHAT_API_ERROR, data={"detail": str(e)}), status=400)

    tenant_id = social_app.tenant_id if social_app is not None else getattr(request, "tenant_id", None)
    if tenant_id is None:
        first_tenant = Tenant.objects.order_by("id").first()
        tenant_id = first_tenant.id if first_tenant else None

    with transaction.atomic():
        # 策略①：同租户内 provider + open_id 精确匹配（同一应用再次登录）
        social_qs = SocialAccount.objects.filter(provider=provider, open_id=open_id)
        if tenant_id is not None:
            social_qs = social_qs.filter(tenant_id=tenant_id)
        social = social_qs.first()

        # 策略②：union_id 匹配。同一微信用户在不同应用（appid）下 open_id 不同，
        # 但绑定到同一微信开放平台账号后 union_id 相同，据此归一到同一个用户
        if social is None and union_id:
            union_qs = SocialAccount.objects.filter(union_id=union_id)
            if tenant_id is not None:
                union_qs = union_qs.filter(tenant_id=tenant_id)
            union_social = union_qs.first()
            if union_social:
                if union_social.user.status == 0:
                    return Response(error(ErrorCode.USER_DISABLED), status=403)
                social = union_social
                # 将当前应用的 open_id 挂到已有用户名下，下次登录直接命中策略①
                SocialAccount.objects.create(
                    tenant_id=social.user.tenant_id,
                    user=social.user,
                    provider=provider,
                    open_id=open_id,
                    union_id=union_id,
                    extra_data={"code": code, "app_key": app_key},
                )

        if social:
            # 命中已有账号，直接登录
            created = False
            user = social.user
            if user.status == 0:
                return Response(error(ErrorCode.USER_DISABLED), status=403)
        else:
            # 策略③：全新用户，创建账号并记录社交身份
            created = True
            tenant = Tenant.objects.filter(id=tenant_id).first() if tenant_id is not None else Tenant.objects.first()
            if tenant is None:
                return Response(error(ErrorCode.TENANT_NOT_FOUND), status=400)
            if not tenant.status:
                return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)
            check_quota(tenant, "max_users")
            user = User.objects.create(
                tenant=tenant,
                username=f"{provider}_{open_id[-8:]}",
                user_type="external",
                nickname=f"用户({provider})",
            )
            social = SocialAccount.objects.create(
                tenant_id=tenant.id,
                user=user,
                provider=provider,
                open_id=open_id,
                union_id=union_id,
                extra_data={"code": code, "app_key": app_key},
            )

    if user.tenant_id and not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)

    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at"])

    access_token, refresh_token = _issue_token_pair({
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }, provider=provider, login_mode="social", request=request)

    from apps.tags.models import UserTagBinding
    tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
    return apply_no_store(Response(success({
        "token": access_token,
        "refresh_token": refresh_token,
        "user_id": user.id,
        "is_new": created,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
        "is_superuser": user.is_superuser,
        "is_staff": user.is_staff,
        "must_change_password": bool(user.must_change_password),
        "tags": tag_names,
        **_wechat_work_bind_guide(request, user, "password", return_url=return_url),
    })))


@api_view(["POST"])
def wechat_login(request):
    """微信小程序 code 换手机号并登录

    流程：微信 code → 获取手机号 → 按手机号匹配或自动创建用户 → 发放 token/refresh_token
    认证方式：URL access_token（应用级），同 /api/v1/auth/sms/login
    """
    ser = WechatLoginSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    code = ser.validated_data["code"]
    app_key = ser.validated_data.get("app_key") or getattr(request, "app_key", None)
    tenant_id = getattr(request, "tenant_id", None)
    return_url, return_url_error = _resolve_login_return_url(
        request, ser.validated_data.get("return_url")
    )
    if return_url_error is not None:
        return return_url_error

    from apps.openapi.views import (
        _get_app_wechat_config, _get_cached_access_token,
        _fetch_access_token_from_wechat, _set_cached_access_token,
    )

    mock_mode = False
    if app_key:
        app, err = _get_app_wechat_config(app_key, tenant_id)
        if err:
            if err == ErrorCode.WECHAT_NOT_CONFIGURED and getattr(settings, "MOCK_ENABLED", False):
                mock_mode = True
            else:
                return Response(
                    error(err),
                    status=400 if err == ErrorCode.PARAM_INVALID else 401,
                )
    elif getattr(settings, "MOCK_ENABLED", False):
        mock_mode = True
    else:
        return Response(error(ErrorCode.APP_KEY_INVALID, message="缺少 app_key"), status=400)

    if mock_mode:
        # 模拟微信接口：根据 code 派生一个稳定的模拟手机号
        phone = "138" + (code[:8].ljust(8, "0"))
    else:
        access_token = _get_cached_access_token(app.wechat_mp_app_id)
        if not access_token:
            access_token = _fetch_access_token_from_wechat(
                app.wechat_mp_app_id, app.wechat_mp_app_secret
            )
            if not access_token:
                return Response(error(ErrorCode.WECHAT_API_ERROR), status=502)
            _set_cached_access_token(app.wechat_mp_app_id, access_token)

        import logging
        logger = logging.getLogger(__name__)
        import requests as http_requests
        url = f"https://api.weixin.qq.com/wxa/business/getuserphonenumber?access_token={access_token}"
        resp = http_requests.post(url, json={"code": code}, timeout=10)
        data = resp.json()

        if data.get("errcode") != 0:
            logger.error("微信获取手机号失败: %s", redact_text(data))
            return Response(
                error(ErrorCode.WECHAT_API_ERROR, message=data.get("errmsg", "微信接口调用失败")),
                status=502,
            )

        phone = (data.get("phone_info", {}) or {}).get("purePhoneNumber", "")
        if not phone:
            logger.error("微信未返回手机号: %s", redact_text(data))
            return Response(error(ErrorCode.WECHAT_API_ERROR, message="微信未返回手机号"), status=502)

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        return Response(error(ErrorCode.TENANT_NOT_FOUND), status=400)
    if not tenant.status:
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)

    # 按手机号查找用户，找不到则自动创建（手机号仅租户内唯一）
    user, created = _get_or_create_phone_user(tenant, phone)

    if user is None:
        return Response(error(ErrorCode.USER_NOT_FOUND), status=400)
    if user.status == 0:
        return Response(error(ErrorCode.USER_DISABLED), status=403)

    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at"])

    access_token, refresh_token = _issue_token_pair({
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
    }, provider="wechat", login_mode="qr", request=request)

    from apps.tags.models import UserTagBinding
    tag_names = [b.tag.name for b in UserTagBinding.objects.filter(user=user)]
    return apply_no_store(Response(success({
        "token": access_token,
        "refresh_token": refresh_token,
        "user_id": user.id,
        "is_new": created,
        "username": user.username,
        "nickname": user.nickname,
        "user_type": user.user_type,
        "is_superuser": user.is_superuser,
        "is_staff": user.is_staff,
        "must_change_password": bool(user.must_change_password),
        "tags": tag_names,
        **_wechat_work_bind_guide(request, user, "password", return_url=return_url),
    })))


def _exchange_wechat_code(provider, code, config):
    """
    通过微信授权码换取 open_id / union_id
    支持微信小程序(wechat_mp)和微信网页(wechat_web)
    使用应用自定义的 AppID/AppSecret
    """
    import requests as http_requests

    app_id = config["app_id"]
    app_secret = config["app_secret"]

    if provider == "wechat_mp":
        url = (
            f"https://api.weixin.qq.com/sns/jscode2session"
            f"?appid={app_id}&secret={app_secret}&js_code={code}&grant_type=authorization_code"
        )
    else:
        url = (
            f"https://api.weixin.qq.com/sns/oauth2/access_token"
            f"?appid={app_id}&secret={app_secret}&code={code}&grant_type=authorization_code"
        )

    try:
        resp = http_requests.get(url, timeout=10)
        data = resp.json()
        if "errcode" in data and data["errcode"] != 0:
            errcode = data["errcode"]
            errmsg = data.get("errmsg", "微信API返回错误")
            import logging
            logging.getLogger(__name__).error(
                "微信登录API错误: errcode=%s, errmsg=%s", errcode, errmsg
            )
            if errcode in (40029, 40125):
                raise ValueError(f"无效的微信授权码: {errmsg}")
            raise ValueError(f"微信API返回错误: {errmsg}")
        open_id = data.get("openid")
        if not open_id:
            raise ValueError("微信API响应中未找到openid")
        union_id = data.get("unionid")
        return open_id, union_id
    except ValueError:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("微信登录接口调用失败: %s", redact_text(e))
        raise ValueError("微信登录接口调用失败")


@api_view(["POST"])
def refresh(request):
    ser = RefreshSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID), status=400)

    refresh_token = ser.validated_data["refresh_token"]
    if len(refresh_token) < 32:
        return Response(error(ErrorCode.TOKEN_INVALID), status=401)

    # 解码 refresh_token
    user_payload = decode_access_token(refresh_token)
    if not user_payload or user_payload.get("token_type") != "refresh":
        return Response(error(ErrorCode.TOKEN_INVALID), status=401)

    jti = user_payload.get("jti")
    sid = user_payload.get("sid")
    if not jti or not sid:
        return Response(error(ErrorCode.TOKEN_INVALID, message="refresh_token 版本已失效"), status=401)

    try:
        if is_token_revoked(jti=jti, sid=sid):
            return Response(error(ErrorCode.TOKEN_INVALID, message="refresh_token 已失效"), status=401)
        # 一次性轮换：首次消费成功，重复使用判定为重放并撤销整会话
        if not consume_refresh_jti(jti, ttl=token_remaining_ttl(user_payload)):
            revoke_sid(sid, int(settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS) * 86400)
            return Response(error(ErrorCode.TOKEN_INVALID, message="refresh_token 已失效"), status=401)
    except CacheUnavailableError:
        return Response(error(ErrorCode.INTERNAL_ERROR), status=503)

    base_payload = {
        k: v for k, v in user_payload.items()
        if k not in ("exp", "iat", "jti", "token_type")
    }

    # 临时身份 Token：保留全部 transient 声明重新签发，不落库
    if user_payload.get("transient") is True:
        tenant = Tenant.objects.filter(id=user_payload.get("tenant_id"), status=True).first()
        if tenant is None:
            return Response(error(ErrorCode.TENANT_DISABLED), status=403)
        app = Application.objects.filter(id=user_payload.get("app_id")).first()
        if app is None or app.tenant_id != tenant.id:
            return Response(error(ErrorCode.APP_KEY_INVALID), status=403)
        if not app.status:
            return Response(error(ErrorCode.APP_DISABLED), status=403)
        return apply_no_store(Response(success({
            "token": create_access_token(base_payload),
            "refresh_token": generate_refresh_token(base_payload),
        })))

    if user_payload.get("is_superadmin"):
        return apply_no_store(Response(success({
            "token": create_access_token(base_payload),
            "refresh_token": generate_refresh_token(base_payload),
        })))

    # 保留刷新前的应用上下文与登录声明；app_id 只读取服务端签发载荷
    try:
        user = User.objects.get(id=user_payload["user_id"], status=1)
    except (User.DoesNotExist, KeyError):
        return Response(error(ErrorCode.USER_NOT_FOUND), status=401)
    if user_payload.get("tenant_id") and user.tenant_id != user_payload.get("tenant_id"):
        return Response(error(ErrorCode.TOKEN_INVALID, message="Token 租户不匹配"), status=401)
    if user.tenant_id and not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
        return Response(error(ErrorCode.TENANT_DISABLED, message="租户已停用"), status=403)
    if user_payload.get("app_id"):
        app = Application.objects.filter(id=user_payload["app_id"], status=True).first()
        if app is None:
            return Response(error(ErrorCode.APP_KEY_INVALID), status=403)
        if app.tenant_id != user.tenant_id:
            return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)

    return apply_no_store(Response(success({
        "token": create_access_token(base_payload),
        "refresh_token": generate_refresh_token(base_payload),
    })))


@api_view(["POST"])
def logout(request):
    payload = getattr(request, "token_payload", None)
    if payload:
        try:
            revoke_token_claims(payload)
        except CacheUnavailableError:
            return Response(error(ErrorCode.INTERNAL_ERROR), status=503)
    return Response(success())


def _transient_profile_claims(request):
    return (getattr(request, "transient_claims", None) or {}).get("profile") or {}


@api_view(["GET", "PUT"])
def userinfo(request):
    if getattr(request, "is_transient", False):
        claims = request.transient_claims or {}
        profile = _transient_profile_claims(request)
        data = {
            "id": None,
            "uuid": None,
            "user_type": "external",
            "username": None,
            "email": profile.get("email") or None,
            "phone": profile.get("mobile") or None,
            "nickname": profile.get("nickname") or "企业微信用户",
            "avatar": profile.get("avatar") or None,
            "department": profile.get("department") or None,
            "status": None,
            "tenant_id": claims.get("tenant_id"),
            "last_login_at": None,
            "created_at": None,
            "tags": [],
            "company": None,
            "persisted": False,
            "transient": True,
            "provider": claims.get("provider"),
            "open_id": claims.get("open_id"),
            "identity_type": claims.get("identity_type"),
            "app_id": claims.get("app_id"),
            "app_key": claims.get("app_key"),
        }
        return Response(success(data))

    if request.method == "GET":
        ser = UserInfoSerializer(request.user)
        return Response(success(ser.data))

    ser = UpdateUserInfoSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    phone = ser.validated_data.get("phone")
    if phone is not None:
        if User.objects.filter(
            tenant_id=request.user.tenant_id,
            phone=phone,
        ).exclude(id=request.user.id).exists():
            return Response(error(ErrorCode.PARAM_INVALID, message="手机号已被占用"), status=400)

    # 从 validated_data 中分离 User 字段和 UserProfile 字段
    profile_fields = {"company"}
    user_fields = {}
    profile_data = {}
    for field, value in ser.validated_data.items():
        if field in profile_fields:
            profile_data[field] = value
        else:
            user_fields[field] = value

    # 保存 User 字段
    for field, value in user_fields.items():
        setattr(request.user, field, value)
    if user_fields:
        request.user.save(update_fields=user_fields.keys())

    # 保存 UserProfile 字段
    if profile_data:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        for field, value in profile_data.items():
            setattr(profile, field, value)
        profile.save(update_fields=profile_data.keys())

    return Response(success({"user_id": request.user.id}))


@api_view(["PATCH"])
def change_password(request):
    ser = ChangePasswordSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    old_password = ser.validated_data.get("old_password") or ""
    if old_password:
        if not request.user.check_password(old_password):
            return Response(error(ErrorCode.PARAM_INVALID, message="原密码错误"), status=400)
    elif not request.user.must_change_password:
        return Response(error(ErrorCode.PARAM_INVALID, message="原密码错误"), status=400)

    request.user.set_password(ser.validated_data["new_password"])
    request.user.must_change_password = False
    request.user.save(update_fields=["password", "must_change_password"])
    return Response(success())


@api_view(["POST"])
def password_change_entry(request):
    """应用侧发起改密入口：签发一次性票据并按应用配置返回跳转地址。"""
    app = getattr(request, "app", None)
    if app is None:
        return Response(error(ErrorCode.APP_KEY_INVALID), status=401)

    token_app_id = getattr(request, "app_id", None)
    if token_app_id and int(token_app_id) != app.id:
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)
    if request.user.tenant_id != app.tenant_id:
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)

    from apps.users.access import evaluate_app_access
    allowed, _reason, _group_id = evaluate_app_access(request.user, app)
    if not allowed:
        return Response(error(ErrorCode.USER_ACCESS_DENIED), status=403)

    data, err = create_password_change_entry(
        request, request.user, app, return_url=request.data.get("return_url")
    )
    if err:
        code, message, status = err
        return Response(error(code, message=message), status=status)

    response = Response(success(data))
    response["Cache-Control"] = "no-store"
    return response


@api_view(["POST"])
def public_password_change_exchange(request):
    """公开接口：一次性消费改密票据并签发短时改密会话凭证。"""
    data, err = exchange_password_change_ticket(request.data.get("ticket"))
    if err:
        code, message, status = err
        return Response(error(code, message=message), status=status)

    response = Response(success(data))
    response["Cache-Control"] = "no-store"
    return response


@api_view(["POST"])
def public_password_change_submit(request):
    """公开接口：凭短时改密会话提交新密码。"""
    ser = PasswordChangeSubmitSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    data, err = submit_password_change(
        ser.validated_data["session_token"],
        ser.validated_data.get("old_password") or "",
        ser.validated_data["new_password"],
    )
    if err:
        code, message, status = err
        return Response(error(code, message=message), status=status)

    try:
        AuditLog.objects.create(
            tenant_id=data["tenant_id"],
            actor_id=data["user_id"],
            actor_name=data["username"],
            action="auth.password.change",
            resource_type="user",
            resource_id=data["user_id"],
            detail={
                "source": "admin_panel" if data["app_id"] is None else "password_change_page",
                "app_id": data["app_id"],
            },
            ip_address=request.META.get("REMOTE_ADDR") or None,
            user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:512],
        )
    except Exception:
        pass

    response = Response(success())
    response["Cache-Control"] = "no-store"
    return response


def password_change_page(request):
    """平台自带密码修改页：仅做静态渲染，票据通过公开接口换取短时会话。"""
    response = render(request, "accounts/password_change_page.html", {})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@api_view(["GET", "PUT"])
def profile(request):
    if getattr(request, "is_transient", False):
        claims = request.transient_claims or {}
        claims_profile = _transient_profile_claims(request)
        data = {
            "id": None,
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
                "provider": claims.get("provider"),
                "open_id": claims.get("open_id"),
                "identity_type": claims.get("identity_type"),
            },
            "created_at": None,
            "updated_at": None,
            # 临时身份扩展字段
            "persisted": False,
            "transient": True,
            "user_id": None,
            "username": None,
            "nickname": claims_profile.get("nickname") or "企业微信用户",
            "phone": claims_profile.get("mobile") or None,
            "email": claims_profile.get("email") or None,
            "department": claims_profile.get("department") or None,
            "provider": claims.get("provider"),
            "open_id": claims.get("open_id"),
            "identity_type": claims.get("identity_type"),
            "tenant_id": claims.get("tenant_id"),
            "app_id": claims.get("app_id"),
            "app_key": claims.get("app_key"),
        }
        return Response(success(data))

    profile, created = UserProfile.objects.get_or_create(user=request.user)

    if request.method == "GET":
        ser = UserProfileSerializer(profile)
        return Response(success(ser.data))

    ser = UpdateUserProfileSerializer(data=request.data)
    if not ser.is_valid():
        return Response(error(ErrorCode.PARAM_INVALID, data=ser.errors), status=400)

    for field, value in ser.validated_data.items():
        setattr(profile, field, value)
    profile.save(update_fields=ser.validated_data.keys())

    return Response(success({"profile_id": profile.id}))


@api_view(["GET"])
def social_accounts_view(request):
    socials = SocialAccount.objects.filter(
        user_id=request.user_id, tenant_id=request.tenant_id
    ).order_by("id")
    data = [serialize_social_account(s) for s in socials]
    return apply_no_store(Response(success({
        "count": len(data),
        "social_accounts": data,
    })))


@api_view(["DELETE"])
def social_account_detail_view(request, social_id):
    user = request.user
    social = SocialAccount.objects.filter(
        id=social_id, user_id=user.id, tenant_id=request.tenant_id
    ).first()
    if social is None:
        return Response(
            error(ErrorCode.PARAM_INVALID, message="绑定关系不存在"), status=404
        )
    has_usable_password = bool(user.password) and user.has_usable_password()
    if not has_usable_password:
        has_other = SocialAccount.objects.filter(
            user_id=user.id, tenant_id=request.tenant_id
        ).exclude(id=social.id).exists()
        if not has_other:
            return Response(
                error(
                    ErrorCode.PARAM_INVALID,
                    message="至少保留一种登录方式，暂不能解绑最后一个第三方绑定",
                ),
                status=400,
            )
    snapshot = serialize_social_account(social)
    with transaction.atomic():
        social.delete()
        write_social_binding_audit(
            user.tenant_id, user.id, user.nickname or user.username,
            "wechat_work.unbind", social=None,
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
        "social_account_id": snapshot["id"],
    })))
