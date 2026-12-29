from django.core.cache import cache
from django.shortcuts import render
from rest_framework.decorators import api_view
from rest_framework.response import Response

from apps.accounts.models import User
from apps.accounts.wechat_work_service import (
    LOGIN_STATE_COOKIE_NAME,
    PENDING_BROWSER_COOKIE_NAME,
    WeChatWorkLoginError,
    complete_pending_wechat_login_for_user,
    complete_pending_wechat_login_with_existing_account,
    complete_pending_wechat_login_with_new_account,
    get_pending_login_for_update,
    get_valid_pending_login,
    issue_login_exchange_code,
    pending_browser_matches,
    pending_login_preview,
)
from apps.accounts.wechat_work_utils import build_login_redirect_url
from common.errors import BusinessError, ErrorCode
from common.response import api_response, apply_no_store, error, success


PENDING_LOGIN_SMS_KEY_PREFIX = "sms:wl:"


def _no_store(response):
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _pending_redirect_url(pending, result):
    redirect_uri = pending.redirect_uri or "/wecom-bind/result"
    exchange_code = issue_login_exchange_code(
        pending.app, pending.tenant, redirect_uri, result
    )
    return build_login_redirect_url(
        redirect_uri, pending.client_state, exchange_code
    )


def _invalid_pending_response():
    return _no_store(Response(
        error(ErrorCode.PARAM_INVALID, message="登录凭证无效或已过期，请重新使用企业微信登录"),
        status=400,
    ))


def _browser_mismatch_response():
    return _no_store(Response(
        error(
            ErrorCode.PARAM_INVALID,
            message="请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录",
        ),
        status=403,
    ))


def _browser_tokens_from_cookies(request):
    tokens = []
    for name, value in request.COOKIES.items():
        if not value:
            continue
        if name == PENDING_BROWSER_COOKIE_NAME:
            tokens.append(value)
        elif name == LOGIN_STATE_COOKIE_NAME or name.startswith(
            LOGIN_STATE_COOKIE_NAME + "_"
        ):
            tokens.append(value)
    return tokens


def _resolve_pending(request, token):
    """校验凭证有效性及其与发起登录浏览器的绑定关系"""
    pending = get_valid_pending_login(token)
    if pending is None:
        return None, _invalid_pending_response()
    if pending.browser_token_hash:
        matched = any(
            pending_browser_matches(pending, browser_token)
            for browser_token in _browser_tokens_from_cookies(request)
        )
        if not matched:
            return None, _browser_mismatch_response()
    return pending, None


def _is_bind_confirmed(request):
    value = request.data.get("confirm_bind")
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes")


def _confirm_required_response():
    return _no_store(Response(
        error(ErrorCode.PARAM_INVALID, message="请先确认要绑定的企业微信身份"),
        status=400,
    ))


def _finish_success(data):
    response = Response(success(data))
    response.delete_cookie(PENDING_BROWSER_COOKIE_NAME, path="/")
    return _no_store(response)


def _handle_pending_error(exc):
    if isinstance(exc, WeChatWorkLoginError):
        return _no_store(Response(
            error(exc.code, message=exc.message), status=exc.http_status,
        ))
    if isinstance(exc, BusinessError):
        return _no_store(Response(
            error(exc.code, message=exc.message, data=exc.data), status=400,
        ))
    raise exc


def pending_login_choice_page(request):
    token = (request.GET.get("token") or "").strip()
    response = render(
        request,
        "accounts/wecom_login_choice.html",
        {"pending_token": token},
    )
    return _no_store(response)


@api_view(["GET"])
def pending_login_info(request, token):
    pending, error_response = _resolve_pending(request, token)
    if error_response is not None:
        return error_response
    try:
        get_pending_login_for_update(pending)
        preview = pending_login_preview(pending)
    except WeChatWorkLoginError as exc:
        return _handle_pending_error(exc)
    return _no_store(Response(success(preview)))


@api_view(["POST"])
def pending_login_password(request, token):
    pending, error_response = _resolve_pending(request, token)
    if error_response is not None:
        return error_response
    if not _is_bind_confirmed(request):
        return _confirm_required_response()
    account = str(request.data.get("account") or "").strip()
    password = request.data.get("password") or ""
    try:
        result = complete_pending_wechat_login_with_existing_account(
            pending, account, password
        )
    except (WeChatWorkLoginError, BusinessError) as exc:
        return _handle_pending_error(exc)
    return _finish_success({
        "redirect_url": _pending_redirect_url(pending, result),
        "user": result.get("user"),
    })


@api_view(["POST"])
def pending_login_new_account(request, token):
    pending, error_response = _resolve_pending(request, token)
    if error_response is not None:
        return error_response
    if not _is_bind_confirmed(request):
        return _confirm_required_response()
    password = request.data.get("password") or ""
    confirm_password = request.data.get("confirm_password")
    if confirm_password is not None and confirm_password != password:
        return _no_store(Response(
            error(ErrorCode.PARAM_INVALID, message="两次输入的密码不一致"),
            status=400,
        ))
    try:
        result = complete_pending_wechat_login_with_new_account(pending, password)
    except (WeChatWorkLoginError, BusinessError) as exc:
        return _handle_pending_error(exc)
    return _finish_success({
        "redirect_url": _pending_redirect_url(pending, result),
        "user": result.get("user"),
    })


@api_view(["POST"])
def pending_login_sms_send(request, token):
    pending, error_response = _resolve_pending(request, token)
    if error_response is not None:
        return error_response
    phone = str(request.data.get("phone") or "").strip()
    if not phone.isdigit() or len(phone) > 20:
        return _no_store(Response(
            error(ErrorCode.PARAM_INVALID, message="请输入正确的手机号"), status=400,
        ))
    user = User.objects.filter(
        tenant_id=pending.tenant_id, phone=phone, status=1
    ).first()
    from apps.accounts.views import _dispatch_sms_code
    ip = request.META.get("REMOTE_ADDR", "")
    cache_key = f"{PENDING_LOGIN_SMS_KEY_PREFIX}{pending.id}:{phone}"
    ok, err_response = _dispatch_sms_code(
        phone, ip, cache_key, tenant=pending.tenant, deliver=user is not None,
    )
    if not ok:
        return err_response
    return _no_store(Response(success({"sent": True})))


@api_view(["POST"])
def pending_login_sms_verify(request, token):
    pending, error_response = _resolve_pending(request, token)
    if error_response is not None:
        return error_response
    if not _is_bind_confirmed(request):
        return _confirm_required_response()
    phone = str(request.data.get("phone") or "").strip()
    code = str(request.data.get("code") or "").strip()
    if not phone or not code:
        return _no_store(Response(
            error(ErrorCode.PARAM_INVALID, message="请输入手机号和验证码"), status=400,
        ))
    cache_key = f"{PENDING_LOGIN_SMS_KEY_PREFIX}{pending.id}:{phone}"
    cached = cache.get(cache_key)
    if cached is None:
        return _no_store(Response(error(ErrorCode.SMS_CODE_EXPIRED), status=400))
    if cached != code:
        return _no_store(Response(error(ErrorCode.SMS_CODE_INVALID), status=400))
    cache.delete(cache_key)
    user = User.objects.filter(
        tenant_id=pending.tenant_id, phone=phone, status=1
    ).first()
    if user is None:
        # 未注册手机号与验证码错误返回同一错误码，避免枚举手机号注册状态
        return _no_store(Response(error(ErrorCode.SMS_CODE_INVALID), status=400))
    try:
        result = complete_pending_wechat_login_for_user(pending, user)
    except (WeChatWorkLoginError, BusinessError) as exc:
        return _handle_pending_error(exc)
    return _finish_success({
        "redirect_url": _pending_redirect_url(pending, result),
        "user": result.get("user"),
    })
