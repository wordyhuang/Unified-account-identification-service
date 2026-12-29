"""UAIS 托管绑定通道页面：票据换会话、强制二次验证（密码/短信/降级）、授权跳转与回调。"""
import hmac
import logging
import secrets
from urllib.parse import urlencode, urlparse

from django.core.cache import cache
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.utils import timezone

from apps.accounts.models import WeChatWorkBindTicket
from apps.accounts.views import _dispatch_sms_code
from apps.accounts.wechat_work_service import (
    WeChatWorkConfigError,
    WeChatWorkLoginError,
    app_config_complete,
    attach_wechat_work_mobile,
    complete_wechat_work_bind,
    configured_wechat_work_redirect_uri,
    get_identity_with_retry,
    get_wechat_work_binding,
)
from apps.accounts.wechat_work_utils import (
    SELF_HOSTED_BIND_MODES,
    SELF_HOSTED_BIND_OAUTH_MODE,
    SELF_HOSTED_BIND_QR_MODE,
    WeChatWorkAPIException,
    build_authorize_url,
    consume_state_bound,
    issue_state,
)
from common.errors import ErrorCode
from common.field_crypto import SecretDecryptionError
from common.logging_filters import debug_log
from common.response import api_response, apply_no_store
from services.sms_service import is_sms_configured
from .bind_channel import (
    BIND_COOKIE_NAME,
    BIND_COOKIE_PATH,
    BIND_TICKET_PREFIX,
    MAX_VERIFICATION_ATTEMPTS,
    SMS_CODE_KEY_PREFIX,
    SMS_CODE_TTL_SECONDS,
    hash_token,
    resolve_bind_callback_url,
)

logger = logging.getLogger(__name__)

BIND_PAGE_PATH = "/wework/bind"
BIND_TEMPLATE = "accounts/wework_bind_page.html"
PAGE_CSP = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    # 确认页通过表单 POST /wework/bind/start 后 302 跳转企业微信授权，
    # 浏览器会按 form-action 校验重定向目标，需放行企业微信授权域名
    "form-action 'self' https://*.weixin.qq.com; "
    "frame-ancestors 'none'"
)


def _apply_page_security_headers(response):
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = PAGE_CSP
    return response


def _render_page(request, context, status=200):
    response = render(request, BIND_TEMPLATE, context)
    response.status_code = status
    return _apply_page_security_headers(response)


def _redirect_page(location):
    response = HttpResponseRedirect(location)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _set_bind_cookie(response, request, token, max_age):
    response.set_cookie(
        BIND_COOKIE_NAME,
        token,
        max_age=max(1, int(max_age)),
        path=BIND_COOKIE_PATH,
        httponly=True,
        secure=request.is_secure(),
        samesite="Lax",
    )


def _clear_bind_cookie(response):
    response.delete_cookie(BIND_COOKIE_NAME, path=BIND_COOKIE_PATH)
    return response


def _append_query(url, params):
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode(params)}"


def _json_response(payload, status=200):
    response = JsonResponse(payload, status=status, json_dumps_params={"ensure_ascii": False})
    return apply_no_store(response)


def _json_error(message, status=400, code=ErrorCode.PARAM_INVALID):
    return _json_response(api_response(code, message=message), status=status)


def _mask_phone(phone):
    phone = (phone or "").strip()
    if not phone:
        return ""
    if len(phone) >= 7:
        return f"{phone[:3]}****{phone[-4:]}"
    return "****"


def _subject_active(ticket):
    app = ticket.app
    tenant = ticket.tenant
    user = ticket.user
    if not app.status or not tenant.status:
        return False
    if app.tenant_id != tenant.id or user.tenant_id != tenant.id:
        return False
    if user.status != 1:
        return False
    return True


def _subject_error_message(ticket):
    app = ticket.app
    tenant = ticket.tenant
    user = ticket.user
    if not app.status:
        return "应用已停用，无法继续绑定"
    if not tenant.status:
        return "租户已停用，无法继续绑定"
    if app.tenant_id != tenant.id or user.tenant_id != tenant.id:
        return "绑定账号与当前应用租户不匹配，无法继续绑定"
    if user.status != 1:
        return "绑定账号已被禁用，无法继续绑定"
    return "应用、租户或账号状态异常，无法继续绑定"


def _login_disabled(ticket):
    """应用关闭企业微信登录后阻断托管绑定流程（保留已有配置与绑定信息）。"""
    return not ticket.app.wechat_work_login_enabled


def _get_ticket_from_cookie(request):
    token = request.COOKIES.get(BIND_COOKIE_NAME)
    if not token or len(token) > 256:
        return None
    now = timezone.now()
    return (
        WeChatWorkBindTicket.objects.select_related("app", "tenant", "user")
        .filter(
            session_hash=hash_token(token),
            completed_at__isnull=True,
            expires_at__gt=now,
        )
        .first()
    )


def _verification_options(ticket):
    user = ticket.user
    password_available = bool(user.has_usable_password())
    phone = (user.phone or "").strip()
    sms_available = bool(phone) and is_sms_configured(ticket.tenant)
    return password_available, sms_available


def _mask_account_name(value):
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 1:
        return value + "*"
    if len(value) == 2:
        return value[0] + "*"
    return value[0] + "*" * (len(value) - 2) + value[-1]


def _base_context(ticket):
    now = timezone.now()
    remaining = max(0, int((ticket.expires_at - now).total_seconds()))
    is_bind_code = bool(ticket.bind_code_id)
    username = ticket.user.username
    nickname = ticket.user.nickname or ""
    if is_bind_code:
        username = _mask_account_name(username)
        nickname = _mask_account_name(nickname) if nickname else ""
    return {
        "page_state": "error",
        "error_message": "",
        "notice_message": "",
        "app_name": ticket.app.name,
        "tenant_name": ticket.tenant.name,
        "username": username,
        "nickname": nickname,
        "account_label": "绑定账号" if is_bind_code else "当前账号",
        "phone_masked": _mask_phone(ticket.user.phone),
        "scene_label": "网页授权" if ticket.scene == "oauth" else "扫码授权",
        "password_available": False,
        "sms_available": False,
        "verification_method": ticket.verification_method,
        "degraded": ticket.verification_method == "degraded",
        "can_import_phone": not (ticket.user.phone or "").strip(),
        "remaining_seconds": remaining,
    }


def _error_page(request, message, status=400):
    response = _render_page(
        request,
        {
            "page_state": "error",
            "error_message": message,
            "notice_message": "",
            "app_name": "",
            "tenant_name": "",
            "username": "",
            "nickname": "",
            "phone_masked": "",
            "scene_label": "",
            "password_available": False,
            "sms_available": False,
            "verification_method": "",
            "degraded": False,
            "can_import_phone": False,
            "remaining_seconds": 0,
        },
        status=status,
    )
    _clear_bind_cookie(response)
    return response


def _bind_code_account_already_bound(ticket):
    """绑定码场景下，账号在该应用 CorpID 下已有绑定则不允许重复绑定"""
    if not ticket.bind_code_id:
        return False
    corpid = (ticket.app.wechat_work_corpid or "").strip()
    if not corpid:
        return False
    return get_wechat_work_binding(ticket.tenant_id, ticket.user_id, corpid) is not None


def _render_bind_state(request, ticket, error_message="", status=200):
    if not _subject_active(ticket):
        return _error_page(request, _subject_error_message(ticket), status=403)
    if _login_disabled(ticket):
        return _error_page(request, "企业微信登录已关闭，无法继续绑定", status=403)
    if _bind_code_account_already_bound(ticket):
        return _error_page(
            request,
            "该账号已绑定该应用的企业微信，无需重复绑定；如需更换绑定，请联系管理员解绑。",
            status=400,
        )
    context = _base_context(ticket)
    context["error_message"] = error_message
    if ticket.verified_at is None:
        password_available, sms_available = _verification_options(ticket)
        if not password_available and not sms_available:
            # 无可用密码且未配置短信通道：按降级策略免二次验证
            updated = WeChatWorkBindTicket.objects.filter(
                id=ticket.id, verified_at__isnull=True
            ).update(verification_method="degraded", verified_at=timezone.now())
            if updated:
                ticket.verification_method = "degraded"
                ticket.verified_at = timezone.now()
            else:
                ticket.refresh_from_db()
            context["verification_method"] = ticket.verification_method
            context["degraded"] = ticket.verification_method == "degraded"
        else:
            context["page_state"] = "verify"
            context["password_available"] = password_available
            context["sms_available"] = sms_available
            return _render_page(request, context, status=status)
    context["page_state"] = "confirm"
    context["notice_message"] = (
        "当前账号未设置可用密码且未配置短信服务，本次绑定已降级为免二次验证。"
        if context["degraded"]
        else ""
    )
    return _render_page(request, context, status=status)


def _enter_from_ticket(request, raw_ticket):
    now = timezone.now()
    if len(raw_ticket) > 256 or not raw_ticket.startswith(BIND_TICKET_PREFIX):
        return _error_page(request, "绑定链接无效或已过期，请返回应用重新发起绑定", status=400)
    ticket = (
        WeChatWorkBindTicket.objects.select_related("app", "tenant", "user")
        .filter(
            ticket_hash=hash_token(raw_ticket),
            completed_at__isnull=True,
            expires_at__gt=now,
        )
        .first()
    )
    if ticket is None:
        return _error_page(request, "绑定链接无效或已过期，请返回应用重新发起绑定", status=400)
    if ticket.ticket_used_at is not None:
        existing = _get_ticket_from_cookie(request)
        if existing is not None and existing.id == ticket.id:
            return _redirect_page(BIND_PAGE_PATH)
        return _error_page(request, "绑定链接已使用，请返回应用重新发起绑定", status=400)
    if not _subject_active(ticket):
        return _error_page(request, _subject_error_message(ticket), status=403)
    if _login_disabled(ticket):
        return _error_page(request, "企业微信登录已关闭，无法继续绑定", status=403)

    session_token = secrets.token_urlsafe(32)
    updated = WeChatWorkBindTicket.objects.filter(
        id=ticket.id, ticket_used_at__isnull=True, session_hash__isnull=True
    ).update(ticket_used_at=now, session_hash=hash_token(session_token))
    if updated != 1:
        return _error_page(request, "绑定链接已使用，请返回应用重新发起绑定", status=400)
    response = _redirect_page(BIND_PAGE_PATH)
    _set_bind_cookie(
        response,
        request,
        session_token,
        max_age=int((ticket.expires_at - now).total_seconds()),
    )
    return response


def bind_page(request):
    """绑定页入口：携带 ticket 时换取绑定会话 Cookie 并清洗地址栏。"""
    if request.method not in ("GET", "HEAD"):
        return _error_page(request, "请求方式不支持", status=405)
    raw_ticket = request.GET.get("ticket")
    if raw_ticket:
        return _enter_from_ticket(request, raw_ticket)
    ticket = _get_ticket_from_cookie(request)
    if ticket is None:
        return _error_page(request, "绑定会话无效或已过期，请返回应用重新发起绑定", status=400)
    return _render_bind_state(request, ticket)


def bind_verify_password(request):
    """密码二次验证。"""
    if request.method != "POST":
        return _error_page(request, "请求方式不支持", status=405)
    ticket = _get_ticket_from_cookie(request)
    if ticket is None:
        return _error_page(request, "绑定会话无效或已过期，请返回应用重新发起绑定", status=400)
    if not _subject_active(ticket):
        return _error_page(request, _subject_error_message(ticket), status=403)
    if _login_disabled(ticket):
        return _error_page(request, "企业微信登录已关闭，无法继续绑定", status=403)
    if ticket.verified_at is not None:
        return _redirect_page(BIND_PAGE_PATH)
    password_available, _sms_available = _verification_options(ticket)
    if not password_available:
        return _render_bind_state(
            request, ticket, error_message="当前账号未设置可用密码，请使用短信验证", status=400
        )
    if ticket.verification_attempts >= MAX_VERIFICATION_ATTEMPTS:
        return _render_bind_state(
            request, ticket, error_message="验证失败次数过多，请返回应用重新发起绑定", status=429
        )
    password = request.POST.get("password") or ""
    if not password:
        return _render_bind_state(request, ticket, error_message="请输入登录密码", status=400)
    if not ticket.user.check_password(password):
        new_attempts = ticket.verification_attempts + 1
        WeChatWorkBindTicket.objects.filter(id=ticket.id).update(
            verification_attempts=new_attempts
        )
        ticket.verification_attempts = new_attempts
        remaining = MAX_VERIFICATION_ATTEMPTS - new_attempts
        if remaining <= 0:
            return _render_bind_state(
                request, ticket, error_message="验证失败次数过多，请返回应用重新发起绑定", status=429
            )
        return _render_bind_state(
            request, ticket, error_message=f"密码错误，还可重试 {remaining} 次", status=400
        )
    updated = WeChatWorkBindTicket.objects.filter(
        id=ticket.id, verified_at__isnull=True
    ).update(verification_method="password", verified_at=timezone.now())
    if updated == 0:
        ticket.refresh_from_db()
        if ticket.verified_at is None:
            return _error_page(request, "绑定会话状态异常，请返回应用重新发起绑定", status=400)
    return _redirect_page(BIND_PAGE_PATH)


def bind_sms_send(request):
    """发送绑定短信验证码（页面内 fetch 调用）。"""
    if request.method != "POST":
        return _json_error("请求方式不支持", status=405)
    ticket = _get_ticket_from_cookie(request)
    if ticket is None:
        return _json_error("绑定会话无效或已过期，请返回应用重新发起绑定", status=400)
    if not _subject_active(ticket):
        return _json_error(_subject_error_message(ticket), status=403)
    if _login_disabled(ticket):
        return _json_error(
            "企业微信登录已关闭，无法继续绑定",
            status=403,
            code=ErrorCode.WECHAT_WORK_LOGIN_DISABLED,
        )
    if ticket.verified_at is not None:
        return _json_error("二次验证已通过，无需重复发送验证码", status=400)
    _password_available, sms_available = _verification_options(ticket)
    if not sms_available:
        return _json_error("未配置短信服务或账号未绑定手机号，无法使用短信验证", status=400)

    phone = (ticket.user.phone or "").strip()
    ip = request.META.get("REMOTE_ADDR", "")
    ok, error_response = _dispatch_sms_code(
        phone, ip, f"{SMS_CODE_KEY_PREFIX}{ticket.id}", tenant=ticket.tenant
    )
    if not ok:
        data = getattr(error_response, "data", None) or {}
        message = data.get("message") if isinstance(data, dict) else None
        code = data.get("code") if isinstance(data, dict) else None
        if not isinstance(code, int) or code >= 0:
            code = ErrorCode.PARAM_INVALID
        status = getattr(error_response, "status_code", 500) or 500
        return _json_error(
            message or "验证码发送失败，请稍后重试", status=status, code=code
        )
    return _json_response(
        api_response(ErrorCode.SUCCESS, {"expires_in": SMS_CODE_TTL_SECONDS})
    )


def bind_verify_sms(request):
    """短信验证码二次验证。"""
    if request.method != "POST":
        return _error_page(request, "请求方式不支持", status=405)
    ticket = _get_ticket_from_cookie(request)
    if ticket is None:
        return _error_page(request, "绑定会话无效或已过期，请返回应用重新发起绑定", status=400)
    if not _subject_active(ticket):
        return _error_page(request, _subject_error_message(ticket), status=403)
    if _login_disabled(ticket):
        return _error_page(request, "企业微信登录已关闭，无法继续绑定", status=403)
    if ticket.verified_at is not None:
        return _redirect_page(BIND_PAGE_PATH)
    _password_available, sms_available = _verification_options(ticket)
    if not sms_available:
        return _render_bind_state(
            request, ticket, error_message="未配置短信服务或账号未绑定手机号，无法使用短信验证", status=400
        )
    if ticket.verification_attempts >= MAX_VERIFICATION_ATTEMPTS:
        return _render_bind_state(
            request, ticket, error_message="验证失败次数过多，请返回应用重新发起绑定", status=429
        )
    code = (request.POST.get("code") or "").strip()
    if not code:
        return _render_bind_state(request, ticket, error_message="请输入短信验证码", status=400)
    code_key = f"{SMS_CODE_KEY_PREFIX}{ticket.id}"
    cached_code = cache.get(code_key)
    if not cached_code:
        return _render_bind_state(
            request, ticket, error_message="验证码已失效，请重新获取", status=400
        )
    if not hmac.compare_digest(str(cached_code), code):
        new_attempts = ticket.verification_attempts + 1
        WeChatWorkBindTicket.objects.filter(id=ticket.id).update(
            verification_attempts=new_attempts
        )
        ticket.verification_attempts = new_attempts
        remaining = MAX_VERIFICATION_ATTEMPTS - new_attempts
        if remaining <= 0:
            cache.delete(code_key)
            return _render_bind_state(
                request, ticket, error_message="验证失败次数过多，请返回应用重新发起绑定", status=429
            )
        return _render_bind_state(
            request, ticket, error_message=f"验证码错误，还可重试 {remaining} 次", status=400
        )
    cache.delete(code_key)
    updated = WeChatWorkBindTicket.objects.filter(
        id=ticket.id, verified_at__isnull=True
    ).update(verification_method="sms", verified_at=timezone.now())
    if updated == 0:
        ticket.refresh_from_db()
        if ticket.verified_at is None:
            return _error_page(request, "绑定会话状态异常，请返回应用重新发起绑定", status=400)
    return _redirect_page(BIND_PAGE_PATH)


def bind_start(request):
    """二次验证通过后整页跳转到企业微信授权。"""
    if request.method != "POST":
        return _error_page(request, "请求方式不支持", status=405)
    ticket = _get_ticket_from_cookie(request)
    if ticket is None:
        return _error_page(request, "绑定会话无效或已过期，请返回应用重新发起绑定", status=400)
    if not _subject_active(ticket):
        return _error_page(request, _subject_error_message(ticket), status=403)
    if _login_disabled(ticket):
        return _error_page(request, "企业微信登录已关闭，无法继续绑定", status=403)
    if ticket.verified_at is None:
        return _redirect_page(BIND_PAGE_PATH)

    app = ticket.app
    try:
        if not app_config_complete(app):
            return _render_bind_state(
                request, ticket, error_message="企业微信应用未配置，请联系管理员", status=400
            )
    except SecretDecryptionError:
        logger.error("托管绑定发起授权配置解密失败: app_id=%s", app.id)
        return _render_bind_state(
            request, ticket, error_message="绑定配置异常，请联系管理员", status=500
        )
    except WeChatWorkConfigError:
        return _render_bind_state(
            request, ticket, error_message="绑定配置异常，请联系管理员", status=500
        )

    corpid = (app.wechat_work_corpid or "").strip()
    agentid = (app.wechat_work_agentid or "").strip()
    is_oauth = ticket.scene == "oauth"
    mode = SELF_HOSTED_BIND_OAUTH_MODE if is_oauth else SELF_HOSTED_BIND_QR_MODE
    configured_bind_uri = configured_wechat_work_redirect_uri(app, "bind")
    state_redirect_uri = configured_bind_uri or ticket.redirect_uri
    callback_url = configured_bind_uri or resolve_bind_callback_url(request)
    state_record = issue_state(
        app_key=app.app_key,
        redirect_uri=state_redirect_uri,
        scope=ticket.scope or "",
        mode=mode,
        client_state=ticket.client_state,
        bind_user_id=ticket.user_id,
    )
    raw_import_phone = request.POST.get("import_phone")
    if raw_import_phone is None:
        import_phone = True
    else:
        import_phone = raw_import_phone.strip().lower() not in (
            "0", "false", "off", "no", "",
        )
    WeChatWorkBindTicket.objects.filter(
        id=ticket.id, completed_at__isnull=True
    ).update(auth_state=state_record.state, import_phone=import_phone)
    ticket.import_phone = import_phone
    debug_log(
        logger,
        "[企微调试] 托管绑定发起授权 app_key=%s user_id=%s ticket_id=%s mode=%s "
        "state_redirect_uri=%s callback_url=%s redirect_source=%s state_prefix=%s",
        app.app_key, ticket.user_id, ticket.id, mode, state_redirect_uri,
        callback_url, "config" if configured_bind_uri else "ticket",
        state_record.state[:12],
    )

    authorize_url = build_authorize_url(
        mode="oauth" if is_oauth else "qr",
        corpid=corpid,
        agentid=agentid,
        callback_url=callback_url,
        scope=ticket.scope or "",
        state=state_record.state,
    )
    response = HttpResponseRedirect(authorize_url)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _render_bind_success_page(
    request, ticket, target_url, already_bound=False, phone_imported=False
):
    """绑定成功提示页：先提示绑定结果，再由页面自动跳转回应用"""
    context = _base_context(ticket)
    context["page_state"] = "success"
    message = (
        "该企业微信已绑定到当前账号，无需重复绑定。"
        if already_bound
        else "企业微信已成功绑定到您的账号。"
    )
    if phone_imported:
        message += " 已同步导入企业微信手机号。"
    context["success_message"] = message
    context["redirect_url"] = target_url
    response = _render_page(request, context, status=200)
    _clear_bind_cookie(response)
    return response


def _finish_bind_redirect(
    request, ticket, params, result_status, phone_imported=False
):
    now = timezone.now()
    WeChatWorkBindTicket.objects.filter(id=ticket.id, completed_at__isnull=True).update(
        completed_at=now, result_status=result_status
    )
    debug_log(
        logger,
        "[企微调试] 托管绑定结束并回跳 app_key=%s user_id=%s ticket_id=%s "
        "result_status=%s wework_bind=%s",
        ticket.app.app_key, ticket.user_id, ticket.id, result_status,
        params.get("wework_bind"),
    )
    if ticket.client_state:
        params["state"] = ticket.client_state
    target_url = _append_query(ticket.redirect_uri, params)
    is_result_page = (
        ticket.bind_code_id is not None
        and urlparse(ticket.redirect_uri).path.rstrip("/") == "/wecom-bind/result"
    )
    if is_result_page:
        response = HttpResponseRedirect(target_url)
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        _clear_bind_cookie(response)
        return response
    return _render_bind_success_page(
        request,
        ticket,
        target_url,
        already_bound=(result_status == "already_bound"),
        phone_imported=phone_imported,
    )


def _finish_bind_error(
    request, ticket, code, message, result_status="error", detail=None
):
    """托管绑定中断时留在 UAIS 页面提示，不再携带错误参数跳回应用。"""
    now = timezone.now()
    updated = WeChatWorkBindTicket.objects.filter(
        id=ticket.id, completed_at__isnull=True
    ).update(completed_at=now, result_status=result_status)
    if not updated:
        ticket.refresh_from_db()
    debug_log(
        logger,
        "[企微调试] 托管绑定失败 app_key=%s user_id=%s ticket_id=%s mode=%s "
        "code=%s message=%s detail=%s result_status=%s",
        ticket.app.app_key, ticket.user_id, ticket.id, ticket.scene,
        code, message, detail or {}, result_status,
    )
    context = _base_context(ticket)
    context["error_message"] = message or "绑定失败，请返回应用重新发起绑定"
    response = _render_page(request, context, status=200)
    _clear_bind_cookie(response)
    return response


def _record_bind_code_use(ticket, already_bound):
    """绑定码票据绑定成功后累计使用次数（已绑定幂等不重复计数）。"""
    if not ticket.bind_code_id or already_bound:
        return
    from django.db.models import F

    from apps.audit.models import AuditLog
    from apps.invites.models import WeChatWorkBindCode

    now = timezone.now()
    WeChatWorkBindCode.objects.filter(id=ticket.bind_code_id).update(
        used_count=F("used_count") + 1, updated_at=now
    )
    code_obj = WeChatWorkBindCode.objects.filter(id=ticket.bind_code_id).first()
    if code_obj is None:
        return
    if code_obj.max_uses is not None and code_obj.used_count >= code_obj.max_uses:
        WeChatWorkBindCode.objects.filter(id=code_obj.id).update(status=0, updated_at=now)
    AuditLog.objects.create(
        tenant_id=ticket.tenant_id,
        actor_id=ticket.user_id,
        actor_name=ticket.user.username if ticket.user else "",
        action="wecom_bind_code.bind",
        resource_type="wechat_work_bind_code",
        resource_id=code_obj.id,
        detail={"short_code": code_obj.short_code, "provider": "wechat_work"},
    )


def bind_callback(request):
    """企业微信授权回调：完成绑定并携带结果回跳应用。"""
    if request.method != "GET":
        return _error_page(request, "请求方式不支持", status=405)
    state = (request.GET.get("state") or "").strip()
    debug_log(
        logger,
        "[企微调试] 托管绑定回调收到参数 path=%s params=%s",
        request.path, request.GET.dict(),
    )
    ticket = None
    if state and len(state) <= 128:
        ticket = (
            WeChatWorkBindTicket.objects.select_related("app", "tenant", "user")
            .filter(auth_state=state)
            .order_by("-id")
            .first()
        )
    if ticket is None:
        debug_log(
            logger,
            "[企微调试] 托管绑定回调票据无效或已过期 state_prefix=%s",
            state[:12],
        )
        return _error_page(request, "授权回调无效或已过期，请返回应用重新发起绑定", status=400)
    if ticket.completed_at is not None:
        debug_log(
            logger,
            "[企微调试] 托管绑定回调票据已完成 app_key=%s user_id=%s ticket_id=%s",
            ticket.app.app_key, ticket.user_id, ticket.id,
        )
        return _error_page(request, "该绑定请求已完成，请返回应用查看结果", status=400)
    if ticket.expires_at <= timezone.now():
        return _finish_bind_error(
            request, ticket, ErrorCode.PARAM_INVALID,
            "绑定请求已过期，请返回应用重新发起", "expired",
        )
    if not _subject_active(ticket):
        return _finish_bind_error(
            request, ticket, ErrorCode.USER_ACCESS_DENIED, _subject_error_message(ticket)
        )
    if _login_disabled(ticket):
        return _finish_bind_error(
            request, ticket, ErrorCode.WECHAT_WORK_LOGIN_DISABLED,
            "企业微信登录已关闭，无法继续绑定",
        )

    app = ticket.app
    try:
        if not app_config_complete(app):
            return _finish_bind_error(
                request, ticket, ErrorCode.WECHAT_NOT_CONFIGURED,
                "企业微信应用未配置，请联系管理员",
            )
    except SecretDecryptionError:
        logger.error("托管绑定回调配置解密失败: app_id=%s", app.id)
        return _finish_bind_error(
            request, ticket, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )
    except WeChatWorkConfigError:
        return _finish_bind_error(
            request, ticket, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )

    code = (request.GET.get("code") or "").strip()
    if request.GET.get("error") or not code:
        return _finish_bind_error(
            request, ticket, ErrorCode.PARAM_INVALID,
            "用户取消授权或授权失败", "cancelled",
        )

    state_record = consume_state_bound(
        state,
        app.app_key,
        redirect_uri=configured_wechat_work_redirect_uri(app, "bind")
        or ticket.redirect_uri,
        modes=SELF_HOSTED_BIND_MODES,
        bind_user_id=ticket.user_id,
    )
    if state_record is None:
        debug_log(
            logger,
            "[企微调试] 托管绑定回调 state 消费失败 app_key=%s user_id=%s ticket_id=%s "
            "state_prefix=%s",
            app.app_key, ticket.user_id, ticket.id, state[:12],
        )
        return _finish_bind_error(
            request, ticket, ErrorCode.PARAM_INVALID,
            "绑定请求已失效，请返回应用重新发起绑定",
        )

    scope = state_record.scope or ticket.scope or ""
    login_mode = state_record.mode
    debug_log(
        logger,
        "[企微调试] 托管绑定回调 state 已消费 app_key=%s user_id=%s ticket_id=%s "
        "mode=%s state_redirect_uri=%s result_redirect_uri=%s",
        app.app_key, ticket.user_id, ticket.id, login_mode,
        state_record.redirect_uri, ticket.redirect_uri,
    )
    try:
        identity, access_token = get_identity_with_retry(app, code)
        if ticket.import_phone and not (ticket.user.phone or "").strip():
            identity = attach_wechat_work_mobile(identity, access_token)
        result = complete_wechat_work_bind(
            app, ticket.tenant, ticket.user, identity, scope, login_mode,
            import_phone=ticket.import_phone,
        )
    except WeChatWorkLoginError as exc:
        return _finish_bind_error(request, ticket, exc.code, exc.message)
    except WeChatWorkAPIException as exc:
        return _finish_bind_error(
            request, ticket, exc.code, exc.message, detail=exc.detail_data()
        )
    except SecretDecryptionError:
        logger.error("托管绑定回调密钥解密失败: app_id=%s", app.id)
        return _finish_bind_error(
            request, ticket, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )
    except Exception as exc:
        logger.error(
            "托管绑定回调异常: app_id=%s, exception=%s", app.id, type(exc).__name__
        )
        return _finish_bind_error(
            request, ticket, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )

    already_bound = bool(result.get("already_bound"))
    phone_imported = bool(result.get("phone_imported"))
    if already_bound and ticket.bind_code_id:
        return _finish_bind_error(
            request, ticket, ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
            "该账号已绑定该应用的企业微信，无需重复绑定；如需更换绑定，请联系管理员解绑。",
            "already_bound",
        )
    debug_log(
        logger,
        "[企微调试] 托管绑定完成 app_key=%s user_id=%s ticket_id=%s already_bound=%s",
        app.app_key, ticket.user_id, ticket.id, already_bound,
    )
    try:
        _record_bind_code_use(ticket, already_bound)
    except Exception as exc:
        logger.error(
            "企业微信绑定码次数累计异常: ticket_id=%s, exception=%s", ticket.id, type(exc).__name__
        )
    return _finish_bind_redirect(
        request,
        ticket,
        {
            "wework_bind": "success",
            "already_bound": "true" if already_bound else "false",
        },
        "already_bound" if already_bound else "success",
        phone_imported=phone_imported,
    )
