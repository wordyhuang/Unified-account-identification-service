"""企业微信自托管公开接口与统一回调（接入端仅需转发 code/state）。"""
import hmac
import logging
import secrets
from datetime import timedelta
from functools import wraps
from urllib.parse import quote

from django.conf import settings
from django.core import signing
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from apps.accounts.models import (
    SocialAccount,
    Tenant,
    User,
    WeChatWorkAuthState,
    WeChatWorkPendingBind,
)
from apps.accounts.wechat_work_service import (
    LOGIN_STATE_COOKIE_NAME,
    PENDING_BROWSER_COOKIE_NAME,
    PENDING_LOGIN_TTL_SECONDS,
    PASS_WITHOUT_PERSIST_HINT,
    IDENTITY_BOUND_OTHER_ACCOUNT_MESSAGE,
    SAME_CORPID_BINDING_CONFLICT_MESSAGE,
    WeChatWorkConfigError,
    WeChatWorkLoginError,
    app_config_complete,
    attach_wechat_work_mobile,
    complete_wechat_work_bind,
    consume_login_exchange_code,
    find_same_corpid_binding_conflict,
    get_identity_with_retry,
    get_wechat_work_corp_name,
    hash_browser_token,
    issue_login_exchange_code,
    policy_valid,
    resolve_identity,
    state_browser_cookie_name,
    validate_wechat_work_callback_redirect_uri,
    write_login_failure_audit,
)
from apps.accounts.wechat_work_utils import (
    SELF_HOSTED_BIND_MODES,
    SELF_HOSTED_BIND_OAUTH_MODE,
    SELF_HOSTED_MODES,
    SELF_HOSTED_OAUTH_MODE,
    WeChatWorkAPIException,
    _append_query,
    build_authorize_url,
    build_login_redirect_url,
    consume_state_bound,
    redirect_with_error,
    redirect_with_login_code,
)
from apps.applications.models import Application
from common.errors import ERROR_MESSAGES, ErrorCode
from common.field_crypto import SecretDecryptionError
from common.logging_filters import debug_log
from common.request_security import check_rate_limit
from common.token_security import CacheUnavailableError
from . import views as wework_views

logger = logging.getLogger(__name__)

SELF_HOSTED_BIND_COOKIE_NAME = "uais_wework_bind_state"
SELF_HOSTED_BIND_COOKIE_TTL_SECONDS = 600
SELF_HOSTED_LOGIN_COOKIE_NAME = LOGIN_STATE_COOKIE_NAME
SELF_HOSTED_ALL_MODES = SELF_HOSTED_MODES + SELF_HOSTED_BIND_MODES
PUBLIC_LOGIN_ENDPOINT = "login_sessions"
PUBLIC_BIND_ENDPOINT = "bind_sessions"
PUBLIC_TOKEN_EXCHANGE_ENDPOINT = "token_exchanges"
PENDING_BIND_TTL_SECONDS = 300
BIND_ERROR_PAGE_SALT = "uais.wecom.bind.error"
BIND_ERROR_PAGE_TTL_SECONDS = 600


def _public_json_view(view_func):
    """公开 JSON 接口统一异常兜底（与 signed_app_view 保持一致）"""

    @csrf_exempt
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        debug_log(
            logger,
            "[企微调试] 公开接口请求 view=%s method=%s path=%s",
            view_func.__name__, request.method, request.path,
        )
        try:
            response = view_func(request, *args, **kwargs)
            debug_log(
                logger,
                "[企微调试] 公开接口响应 view=%s status=%s",
                view_func.__name__, response.status_code,
            )
            return response
        except CacheUnavailableError:
            debug_log(
                logger,
                "[企微调试] 公开接口响应 view=%s status=503 reason=cache_unavailable",
                view_func.__name__,
            )
            logger.error("自托管企业微信公开接口安全缓存不可用，已拒绝请求")
            return wework_views._error_response(
                ErrorCode.INTERNAL_ERROR, "服务暂时不可用，请稍后再试", status=503
            )
        except SecretDecryptionError:
            debug_log(
                logger,
                "[企微调试] 公开接口响应 view=%s status=500 reason=secret_decrypt_error",
                view_func.__name__,
            )
            logger.error("自托管企业微信公开接口应用密钥解密失败，已拒绝请求")
            return wework_views._error_response(ErrorCode.INTERNAL_ERROR, status=500)
        except Exception as exc:
            debug_log(
                logger,
                "[企微调试] 公开接口响应 view=%s status=500 reason=unexpected_exception exception=%s",
                view_func.__name__, type(exc).__name__,
            )
            logger.error(
                "自托管企业微信公开接口发生未预期异常: view=%s, exception=%s",
                view_func.__name__, type(exc).__name__,
            )
            return wework_views._error_response(ErrorCode.INTERNAL_ERROR, status=500)

    return wrapped


def _resolve_public_app(body):
    """公开接口按 app_key 解析应用并校验状态，返回 (app, tenant, error_response)"""
    if "app_key" not in body or body.get("app_key") is None:
        return None, None, wework_views._error_response(
            ErrorCode.PARAM_MISSING, "缺少必要参数: app_key", status=400
        )
    app_key = body.get("app_key")
    if not isinstance(app_key, str) or not app_key.strip():
        return None, None, wework_views._error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: app_key", status=400
        )
    app = Application.objects.filter(app_key=app_key).first()
    if app is None:
        return None, None, wework_views._error_response(
            ErrorCode.APP_KEY_INVALID, status=401
        )
    if not app.status:
        return None, None, wework_views._error_response(
            ErrorCode.APP_DISABLED, status=403
        )
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        return None, None, wework_views._error_response(
            ErrorCode.TENANT_DISABLED, status=403
        )
    if not app.wechat_work_login_enabled:
        return None, None, wework_views._error_response(
            ErrorCode.WECHAT_WORK_LOGIN_DISABLED, status=403
        )
    return app, tenant, None


def _check_rate_limit(app, endpoint, setting_name):
    limit = getattr(settings, setting_name, None)
    window_seconds = int(getattr(settings, "WECHAT_WORK_RATE_LIMIT_WINDOW_SECONDS", 60))
    if not check_rate_limit(app.id, endpoint, limit, window_seconds):
        return wework_views._error_response(ErrorCode.RATE_LIMIT_EXCEEDED, status=429)
    return None


def _parse_client_state(body):
    client_state = body.get("state")
    if client_state is None:
        return None, None
    if not isinstance(client_state, str) or len(client_state) > 256:
        return None, wework_views._error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: state", status=400
        )
    return (client_state or None), None


def _set_browser_cookie(response, request, cookie_name, raw_token, max_age):
    response.set_cookie(
        cookie_name,
        raw_token,
        max_age=max_age,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure(),
        path="/",
    )
    return response


def _browser_cookie_matches(request, cookie_name, state_record):
    """校验 state 是否由当前浏览器发起；未绑定浏览器的历史 state 保持兼容"""
    if not state_record.browser_token_hash:
        return True
    cookie_names = (
        state_browser_cookie_name(cookie_name, state_record.state),
        cookie_name,
    )
    provided_tokens = [request.COOKIES.get(name, "") or "" for name in cookie_names]
    return any(
        token and hmac.compare_digest(
            hash_browser_token(token), state_record.browser_token_hash
        )
        for token in provided_tokens
    )


@_public_json_view
def public_login_sessions(request):
    """公开登录物料接口：浏览器凭 app_key 发起自托管登录，无需签名"""
    if request.method != "POST":
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "仅支持 POST 请求", status=405
        )
    try:
        body = wework_views._parse_json_body(request.body)
    except ValueError as exc:
        return wework_views._error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    app, _tenant, error = _resolve_public_app(body)
    if error is not None:
        return error
    error = _check_rate_limit(
        app, PUBLIC_LOGIN_ENDPOINT, "WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT"
    )
    if error is not None:
        return error
    client_state, error = _parse_client_state(body)
    if error is not None:
        return error
    browser_token = secrets.token_urlsafe(32)
    data, error = wework_views._create_login_session(
        app, body, client_state=client_state, browser_token=browser_token
    )
    if error is not None:
        return error
    state_value = data.get("state") or ""
    if data.get("scene") == "oauth":
        data["authorize_url"] = _browser_binding_entry_url(
            request, "login_sessions", state_value
        )
    response = wework_views._success_response(data)
    _set_browser_cookie(
        response, request,
        state_browser_cookie_name(SELF_HOSTED_LOGIN_COOKIE_NAME, state_value),
        browser_token, SELF_HOSTED_BIND_COOKIE_TTL_SECONDS,
    )
    return response


@_public_json_view
def public_bind_sessions(request):
    """公开绑定物料接口：浏览器凭用户 Bearer Token 发起绑定，并下发绑定浏览器 Cookie"""
    if request.method != "POST":
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "仅支持 POST 请求", status=405
        )
    try:
        body = wework_views._parse_json_body(request.body)
    except ValueError as exc:
        return wework_views._error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    app, _tenant, error = _resolve_public_app(body)
    if error is not None:
        return error
    error = _check_rate_limit(
        app, PUBLIC_BIND_ENDPOINT, "WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT"
    )
    if error is not None:
        return error
    user, error = wework_views._authenticate_bearer_user(request, app)
    if error is not None:
        return error
    client_state, error = _parse_client_state(body)
    if error is not None:
        return error
    browser_token = secrets.token_urlsafe(32)
    data, error = wework_views._create_login_session(
        app, body, bind_user=user, client_state=client_state,
        browser_token=browser_token,
    )
    if error is not None:
        return error
    state_value = data.get("state") or ""
    if data.get("scene") == "oauth":
        data["authorize_url"] = _browser_binding_entry_url(
            request, "bind_sessions", state_value
        )
    response = wework_views._success_response(data)
    _set_browser_cookie(
        response, request, SELF_HOSTED_BIND_COOKIE_NAME, browser_token,
        SELF_HOSTED_BIND_COOKIE_TTL_SECONDS,
    )
    return response


def _browser_binding_entry_url(request, session_resource, state_value):
    """企业微信客户端内一键登录/绑定的浏览器绑定入口 URL"""
    return request.build_absolute_uri(
        "/api/v1/wework/public/{}/{}/authorize".format(
            session_resource, state_value
        )
    )


def _public_authorize_entry(request, state, bind):
    """浏览器绑定入口：顶层导航写入第一方 Cookie 后再 302 到企业微信授权页"""
    state_value = (state or "").strip()
    debug_log(
        logger,
        "[企微调试] 浏览器绑定入口收到请求 path=%s state_prefix=%s bind=%s",
        request.path, state_value[:12], bind,
    )
    if request.method != "GET":
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "仅支持 GET 请求", status=405
        )
    allowed_modes = (
        (SELF_HOSTED_BIND_OAUTH_MODE,) if bind else (SELF_HOSTED_OAUTH_MODE,)
    )
    now = timezone.now()
    state_record = WeChatWorkAuthState.objects.filter(
        state=state_value, mode__in=allowed_modes
    ).first()
    if (
        state_record is None
        or state_record.used_at is not None
        or state_record.expires_at <= now
    ):
        debug_log(
            logger,
            "[企微调试] 浏览器绑定入口 state 无效或已过期 state_prefix=%s bind=%s",
            state_value[:12], bind,
        )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )
    app = Application.objects.filter(app_key=state_record.app_key).first()
    if app is None:
        return wework_views._error_response(ErrorCode.APP_KEY_INVALID, status=400)
    if not app.status:
        return wework_views._error_response(ErrorCode.APP_DISABLED, status=403)
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        return wework_views._error_response(ErrorCode.TENANT_DISABLED, status=403)
    if not app.wechat_work_login_enabled:
        return wework_views._error_response(
            ErrorCode.WECHAT_WORK_LOGIN_DISABLED, status=403
        )
    try:
        if not app_config_complete(app):
            return wework_views._error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED,
                "企业微信应用未配置，请联系管理员",
                status=400,
            )
    except SecretDecryptionError:
        logger.error("企业微信应用密钥解密失败: app_id=%s", app.id)
        return wework_views._error_response(ErrorCode.INTERNAL_ERROR, status=500)
    redirect_error = validate_wechat_work_callback_redirect_uri(
        app, "bind" if bind else "login", state_record.redirect_uri
    )
    if redirect_error:
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, redirect_error, status=400
        )

    browser_token = secrets.token_urlsafe(32)
    updated = WeChatWorkAuthState.objects.filter(
        pk=state_record.pk, used_at__isnull=True, expires_at__gt=now
    ).update(browser_token_hash=hash_browser_token(browser_token))
    if not updated:
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )
    authorize_url = build_authorize_url(
        mode="oauth",
        corpid=(app.wechat_work_corpid or "").strip(),
        agentid=(app.wechat_work_agentid or "").strip(),
        callback_url=state_record.redirect_uri,
        scope=state_record.scope,
        state=state_record.state,
    )
    debug_log(
        logger,
        "[企微调试] 浏览器绑定入口已写入 Cookie 并跳转企微授权 app_key=%s bind=%s "
        "state_prefix=%s",
        app.app_key, bind, state_record.state[:12],
    )
    response = HttpResponseRedirect(authorize_url)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    cookie_name = SELF_HOSTED_BIND_COOKIE_NAME if bind else (
        state_browser_cookie_name(
            SELF_HOSTED_LOGIN_COOKIE_NAME, state_record.state
        )
    )
    return _set_browser_cookie(
        response, request, cookie_name, browser_token,
        SELF_HOSTED_BIND_COOKIE_TTL_SECONDS,
    )


def public_login_session_authorize(request, state):
    """公开登录会话浏览器绑定入口（网页授权一键登录）"""
    return _public_authorize_entry(request, state, bind=False)


def public_bind_session_authorize(request, state):
    """公开绑定会话浏览器绑定入口（网页授权一键绑定）"""
    return _public_authorize_entry(request, state, bind=True)


@_public_json_view
def public_token_exchanges(request):
    """公开登录交换码换取 Token：一次性、短 TTL，Token 不经浏览器 URL 传递"""
    if request.method != "POST":
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "仅支持 POST 请求", status=405
        )
    try:
        body = wework_views._parse_json_body(request.body)
    except ValueError as exc:
        return wework_views._error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)
    debug_log(
        logger,
        "[企微调试] 公开登录交换码换取收到参数 path=%s params=%s",
        request.path, body,
    )
    app, _tenant, error = _resolve_public_app(body)
    if error is not None:
        return error
    error = _check_rate_limit(
        app, PUBLIC_TOKEN_EXCHANGE_ENDPOINT, "WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT"
    )
    if error is not None:
        return error
    exchange_code = body.get("code")
    if not isinstance(exchange_code, str) or not exchange_code.strip():
        return wework_views._error_response(
            ErrorCode.PARAM_MISSING, "缺少必要参数: code", status=400
        )
    result = consume_login_exchange_code(exchange_code.strip(), app_id=app.id)
    if result is None:
        debug_log(
            logger,
            "[企微调试] 公开登录交换码换取失败 app_key=%s reason=invalid_or_expired",
            app.app_key,
        )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "交换码无效或已过期，请重新登录", status=400
        )
    debug_log(
        logger,
        "[企微调试] 公开登录交换码换取成功 app_key=%s",
        app.app_key,
    )
    return wework_views._success_response(result)


def _redirect_no_store(url):
    response = HttpResponseRedirect(url)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _bind_result_url(state_record, params):
    params = dict(params)
    if state_record.client_state:
        params["state"] = state_record.client_state
    return _append_query(state_record.redirect_uri, params)


def _bind_error_page_url(request, message):
    """生成 UAIS 侧绑定错误提示页地址，避免服务端回调错误跳回接入端。"""
    token = signing.dumps(
        {"message": message or "绑定失败"},
        salt=BIND_ERROR_PAGE_SALT,
        compress=True,
    )
    return request.build_absolute_uri(
        "/wecom-bind/error?token={}".format(quote(token, safe=""))
    )


def _bind_redirect(state_record, params):
    response = _redirect_no_store(_bind_result_url(state_record, params))
    response.delete_cookie(SELF_HOSTED_BIND_COOKIE_NAME, path="/")
    return response


def _bind_error_page(request, state_record, code, message, detail=None):
    """绑定中断时留在 UAIS 页面直接提示，不再带错误参数跳回接入端。"""
    debug_log(
        logger,
        "[企微调试] 统一绑定回调错误 app_key=%s bind_user_id=%s mode=%s code=%s message=%s",
        state_record.app_key if state_record else None,
        state_record.bind_user_id if state_record else None,
        state_record.mode if state_record else None, code, message,
    )
    response = _render_pending_bind_page(
        request,
        {
            "error_message": message or "绑定失败，请返回应用重新发起绑定",
            "token": "",
        },
        status=200,
    )
    return _clear_bind_cookie(response)


def _bind_account_conflict(app, tenant, user, identity):
    """校验待绑定企微身份与目标账号的既有绑定冲突，返回 (code, message) 或 None。"""
    _identity_type, identity_value = resolve_identity(identity)
    corpid = (app.wechat_work_corpid or "").strip()
    social_open_id = f"{corpid}:{identity_value}"
    existing_identity = SocialAccount.objects.filter(
        tenant_id=tenant.id, provider="wechat_work", open_id=social_open_id
    ).first()
    if existing_identity is not None and existing_identity.user_id != user.id:
        return (
            ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
            IDENTITY_BOUND_OTHER_ACCOUNT_MESSAGE,
        )
    conflict_account = find_same_corpid_binding_conflict(
        tenant.id, user.id, corpid, social_open_id
    )
    if conflict_account is not None:
        return (
            ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
            SAME_CORPID_BINDING_CONFLICT_MESSAGE,
        )
    return None


def _create_pending_bind(app, tenant, user, state_record, identity):
    if user is None or user.status != 1:
        raise WeChatWorkLoginError(ErrorCode.USER_DISABLED, "账号已被禁用")
    raw_token = secrets.token_urlsafe(32)
    record = WeChatWorkPendingBind.objects.create(
        token_hash=hash_browser_token(raw_token),
        tenant=tenant,
        app=app,
        user=user,
        identity=identity or {},
        scope=state_record.scope or "",
        login_mode=state_record.mode,
        redirect_uri=state_record.redirect_uri,
        client_state=state_record.client_state,
        expires_at=timezone.now() + timedelta(seconds=PENDING_BIND_TTL_SECONDS),
    )
    debug_log(
        logger,
        "[企微调试] 已创建待确认绑定 app_key=%s user_id=%s pending_bind_id=%s "
        "mode=%s redirect_uri=%s",
        app.app_key, user.id, record.id, state_record.mode,
        state_record.redirect_uri,
    )
    return record, raw_token


def _bind_confirm_url(request, raw_token):
    return request.build_absolute_uri(
        "/wecom-bind/confirm?token={}".format(raw_token)
    )


def _bind_confirm_redirect(request, raw_token):
    debug_log(logger, "[企微调试] 绑定回调重定向到身份确认页 path=/wecom-bind/confirm")
    response = _redirect_no_store(_bind_confirm_url(request, raw_token))
    response.delete_cookie(SELF_HOSTED_BIND_COOKIE_NAME, path="/")
    return response


def _pending_choice_response(request, result):
    response = _redirect_no_store(
        request.build_absolute_uri(
            "/wecom-login/choice?token={}".format(result["pending_token"])
        )
    )
    browser_token = result.get("pending_browser_token")
    if browser_token:
        response.set_cookie(
            PENDING_BROWSER_COOKIE_NAME,
            browser_token,
            max_age=PENDING_LOGIN_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=request.is_secure(),
            path="/",
        )
    return response


def _handle_login_callback(request, app, tenant, state_record):
    login_mode = state_record.mode
    debug_log(
        logger,
        "[企微调试] 统一登录回调处理开始 app_key=%s mode=%s redirect_uri=%s",
        app.app_key, login_mode, state_record.redirect_uri,
    )
    try:
        if not app_config_complete(app):
            write_login_failure_audit(tenant, app, "wechat_not_configured", login_mode)
            return redirect_with_error(
                state_record, ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员"
            )
        if not policy_valid(app):
            return redirect_with_error(
                state_record, ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT
            )
    except SecretDecryptionError:
        logger.error("统一回调企业微信配置解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        return redirect_with_error(
            state_record, ErrorCode.INTERNAL_ERROR,
            ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误"),
        )
    except WeChatWorkConfigError:
        return redirect_with_error(
            state_record, ErrorCode.INTERNAL_ERROR,
            ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误"),
        )

    if request.GET.get("error"):
        message = request.GET.get("error_description") or "用户已拒绝授权"
        return redirect_with_error(state_record, ErrorCode.PARAM_INVALID, message)
    code = (request.GET.get("code") or "").strip()
    if not code:
        return redirect_with_error(state_record, ErrorCode.PARAM_INVALID, "缺少授权码")

    try:
        result = wework_views._complete_self_hosted_login(
            app, tenant, code, state_record, bind_browser=True
        )
    except WeChatWorkLoginError as exc:
        write_login_failure_audit(
            tenant, app, wework_views._failure_reason(exc.code), login_mode
        )
        return redirect_with_error(state_record, exc.code, exc.message)
    except WeChatWorkAPIException as exc:
        write_login_failure_audit(
            tenant, app, wework_views._failure_reason(exc.code), login_mode
        )
        return redirect_with_error(
            state_record, exc.code, exc.message, detail=exc.detail_data()
        )
    except SecretDecryptionError:
        logger.error("统一回调企业微信授权码核验密钥解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        return redirect_with_error(
            state_record, ErrorCode.INTERNAL_ERROR,
            ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误"),
        )
    except Exception as exc:
        logger.error(
            "统一回调企业微信登录异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        return redirect_with_error(
            state_record, ErrorCode.INTERNAL_ERROR,
            ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误"),
        )

    if result.get("needs_account_choice"):
        debug_log(
            logger,
            "[企微调试] 统一登录回调结果 app_key=%s outcome=need_account_choice",
            app.app_key,
        )
        return _pending_choice_response(request, result)
    exchange_code = issue_login_exchange_code(
        app, tenant, state_record.redirect_uri, result
    )
    return redirect_with_login_code(state_record, exchange_code)


def _handle_bind_callback(request, app, tenant, state_record):
    debug_log(
        logger,
        "[企微调试] 统一绑定回调处理开始 app_key=%s bind_user_id=%s mode=%s "
        "redirect_uri=%s",
        app.app_key, state_record.bind_user_id, state_record.mode,
        state_record.redirect_uri,
    )
    user = User.objects.filter(id=state_record.bind_user_id).first()
    if user is None:
        return _bind_error_page(
            request, state_record, ErrorCode.USER_ACCESS_DENIED,
            "绑定账号不存在，请返回应用重新发起绑定",
        )
    if user.tenant_id != app.tenant_id:
        return _bind_error_page(
            request, state_record, ErrorCode.USER_ACCESS_DENIED,
            "绑定账号不属于当前应用租户，无法完成绑定",
        )
    if user.status != 1:
        return _bind_error_page(
            request, state_record, ErrorCode.USER_DISABLED, "账号已被禁用"
        )

    try:
        if not app_config_complete(app):
            return _bind_error_page(
                request, state_record, ErrorCode.WECHAT_NOT_CONFIGURED,
                "企业微信应用未配置，请联系管理员",
            )
    except SecretDecryptionError:
        logger.error("统一回调企业微信绑定配置解密失败: app_id=%s", app.id)
        return _bind_error_page(
            request, state_record, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )
    except WeChatWorkConfigError:
        return _bind_error_page(
            request, state_record, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )

    if request.GET.get("error"):
        message = request.GET.get("error_description") or "用户已拒绝授权"
        return _bind_error_page(request, state_record, ErrorCode.PARAM_INVALID, message)
    code = (request.GET.get("code") or "").strip()
    if not code:
        return _bind_error_page(
            request, state_record, ErrorCode.PARAM_INVALID, "缺少授权码"
        )

    try:
        identity, access_token = get_identity_with_retry(app, code)
        conflict = _bind_account_conflict(app, tenant, user, identity)
        if conflict is not None:
            return _bind_error_page(request, state_record, conflict[0], conflict[1])
        corp_name = get_wechat_work_corp_name(app, access_token)
        if corp_name:
            identity = dict(identity)
            identity["corp_name"] = corp_name
        if not (user.phone or "").strip():
            identity = attach_wechat_work_mobile(identity, access_token)
        _pending_bind, raw_token = _create_pending_bind(
            app, tenant, user, state_record, identity
        )
    except WeChatWorkLoginError as exc:
        return _bind_error_page(request, state_record, exc.code, exc.message)
    except WeChatWorkAPIException as exc:
        return _bind_error_page(
            request, state_record, exc.code, exc.message, detail=exc.detail_data()
        )
    except SecretDecryptionError:
        logger.error("统一回调企业微信绑定密钥解密失败: app_id=%s", app.id)
        return _bind_error_page(
            request, state_record, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )
    except Exception as exc:
        logger.error(
            "统一回调企业微信绑定异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        return _bind_error_page(
            request, state_record, ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试"
        )
    debug_log(
        logger,
        "[企微调试] 统一绑定回调处理完成 app_key=%s bind_user_id=%s next=confirm",
        app.app_key, state_record.bind_user_id,
    )
    return _bind_confirm_redirect(request, raw_token)


def _callback_error_with_redirect(code, message, status, redirect_url, detail=None):
    data = dict(detail or {})
    data["redirect_url"] = redirect_url
    return wework_views._error_response(code, message, status=status, data=data)


def _login_result_redirect_url(app, tenant, state_record, result):
    exchange_code = issue_login_exchange_code(
        app, tenant, state_record.redirect_uri, result
    )
    return build_login_redirect_url(
        state_record.redirect_uri, state_record.client_state, exchange_code
    )


def _handle_login_callback_json(request, app, tenant, state_record, body):
    """服务端 POST 转发模式：登录回调直接返回 JSON（Token 不落地 URL）"""
    login_mode = state_record.mode
    debug_log(
        logger,
        "[企微调试] 服务端登录回调处理开始 app_key=%s mode=%s redirect_uri=%s",
        app.app_key, login_mode, state_record.redirect_uri,
    )
    try:
        if not app_config_complete(app):
            write_login_failure_audit(tenant, app, "wechat_not_configured", login_mode)
            message = "企业微信应用未配置，请联系管理员"
            return _callback_error_with_redirect(
                ErrorCode.WECHAT_NOT_CONFIGURED, message, 400,
                redirect_with_error(
                    state_record, ErrorCode.WECHAT_NOT_CONFIGURED, message
                ).url,
            )
        if not policy_valid(app):
            return _callback_error_with_redirect(
                ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT, 400,
                redirect_with_error(
                    state_record, ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT
                ).url,
            )
    except SecretDecryptionError:
        logger.error("统一回调企业微信配置解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        message = ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误")
        return _callback_error_with_redirect(
            ErrorCode.INTERNAL_ERROR, message, 500,
            redirect_with_error(state_record, ErrorCode.INTERNAL_ERROR, message).url,
        )
    except WeChatWorkConfigError:
        message = ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误")
        return _callback_error_with_redirect(
            ErrorCode.INTERNAL_ERROR, message, 500,
            redirect_with_error(state_record, ErrorCode.INTERNAL_ERROR, message).url,
        )

    if body.get("error"):
        message = body.get("error_description") or "用户已拒绝授权"
        return _callback_error_with_redirect(
            ErrorCode.PARAM_INVALID, message, 400,
            redirect_with_error(state_record, ErrorCode.PARAM_INVALID, message).url,
        )
    code = (body.get("code") or "").strip()
    if not code:
        message = "缺少授权码"
        return _callback_error_with_redirect(
            ErrorCode.PARAM_INVALID, message, 400,
            redirect_with_error(state_record, ErrorCode.PARAM_INVALID, message).url,
        )

    try:
        result = wework_views._complete_self_hosted_login(
            app, tenant, code, state_record, bind_browser=False,
            browser_token_hash=state_record.browser_token_hash,
        )
    except WeChatWorkLoginError as exc:
        write_login_failure_audit(
            tenant, app, wework_views._failure_reason(exc.code), login_mode
        )
        return _callback_error_with_redirect(
            exc.code, exc.message, exc.http_status,
            redirect_with_error(state_record, exc.code, exc.message).url,
        )
    except WeChatWorkAPIException as exc:
        write_login_failure_audit(
            tenant, app, wework_views._failure_reason(exc.code), login_mode
        )
        return _callback_error_with_redirect(
            exc.code, exc.message, exc.http_status,
            redirect_with_error(
                state_record, exc.code, exc.message, detail=exc.detail_data()
            ).url,
            detail=exc.detail_data(),
        )
    except SecretDecryptionError:
        logger.error("统一回调企业微信授权码核验密钥解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        message = ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误")
        return _callback_error_with_redirect(
            ErrorCode.INTERNAL_ERROR, message, 500,
            redirect_with_error(state_record, ErrorCode.INTERNAL_ERROR, message).url,
        )
    except Exception as exc:
        logger.error(
            "统一回调企业微信登录异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        message = ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误")
        return _callback_error_with_redirect(
            ErrorCode.INTERNAL_ERROR, message, 500,
            redirect_with_error(state_record, ErrorCode.INTERNAL_ERROR, message).url,
        )

    if result.get("needs_account_choice"):
        debug_log(
            logger,
            "[企微调试] 服务端登录回调结果 app_key=%s outcome=need_account_choice",
            app.app_key,
        )
        token = result["pending_token"]
        choice_url = request.build_absolute_uri(
            "/wecom-login/choice?token={}".format(token)
        )
        return wework_views._success_response({
            "status": "need_account_choice",
            "pending_token": token,
            "choice_url": choice_url,
            "redirect_url": choice_url,
            "expires_in": result.get("expires_in", PENDING_LOGIN_TTL_SECONDS),
        })
    data = dict(result)
    data.setdefault("status", "success")
    data["redirect_url"] = _login_result_redirect_url(app, tenant, state_record, result)
    debug_log(
        logger,
        "[企微调试] 服务端登录回调结果 app_key=%s outcome=success",
        app.app_key,
    )
    return wework_views._success_response(data)


def _clear_bind_cookie(response):
    response.delete_cookie(SELF_HOSTED_BIND_COOKIE_NAME, path="/")
    return response


def _handle_bind_callback_json(request, app, tenant, state_record, user, body):
    """服务端 POST 转发模式：绑定回调直接返回 JSON（需带当前用户 Bearer）"""
    debug_log(
        logger,
        "[企微调试] 服务端绑定回调处理开始 app_key=%s bind_user_id=%s mode=%s "
        "redirect_uri=%s",
        app.app_key, user.id if user else None, state_record.mode,
        state_record.redirect_uri,
    )

    def _error(code, message, status, detail=None):
        debug_log(
            logger,
            "[企微调试] 服务端绑定回调错误 app_key=%s bind_user_id=%s code=%s message=%s",
            app.app_key, user.id if user else None, code, message,
        )
        return _clear_bind_cookie(_callback_error_with_redirect(
            code, message, status,
            _bind_error_page_url(request, message),
            detail=detail,
        ))

    try:
        if not app_config_complete(app):
            return _error(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", 400
            )
    except SecretDecryptionError:
        logger.error("统一回调企业微信绑定配置解密失败: app_id=%s", app.id)
        return _error(ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试", 500)
    except WeChatWorkConfigError:
        return _error(ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试", 500)

    if body.get("error"):
        message = body.get("error_description") or "用户已拒绝授权"
        return _error(ErrorCode.PARAM_INVALID, message, 400)
    code = (body.get("code") or "").strip()
    if not code:
        return _error(ErrorCode.PARAM_INVALID, "缺少授权码", 400)

    try:
        identity, access_token = get_identity_with_retry(app, code)
        conflict = _bind_account_conflict(app, tenant, user, identity)
        if conflict is not None:
            return _error(conflict[0], conflict[1], 409)
        corp_name = get_wechat_work_corp_name(app, access_token)
        if corp_name:
            identity = dict(identity)
            identity["corp_name"] = corp_name
        if not (user.phone or "").strip():
            identity = attach_wechat_work_mobile(identity, access_token)
        _pending_bind, raw_token = _create_pending_bind(
            app, tenant, user, state_record, identity
        )
    except WeChatWorkLoginError as exc:
        return _error(exc.code, exc.message, exc.http_status)
    except WeChatWorkAPIException as exc:
        return _error(
            exc.code, exc.message, exc.http_status, detail=exc.detail_data()
        )
    except SecretDecryptionError:
        logger.error("统一回调企业微信绑定密钥解密失败: app_id=%s", app.id)
        return _error(ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试", 500)
    except Exception as exc:
        logger.error(
            "统一回调企业微信绑定异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        return _error(ErrorCode.INTERNAL_ERROR, "绑定失败，请稍后重试", 500)

    debug_log(
        logger,
        "[企微调试] 服务端绑定回调处理完成 app_key=%s bind_user_id=%s next=confirm",
        app.app_key, user.id if user else None,
    )
    return _clear_bind_cookie(wework_views._success_response({
        "status": "need_confirmation",
        "confirm_token": raw_token,
        "confirm_url": _bind_confirm_url(request, raw_token),
        "expires_in": PENDING_BIND_TTL_SECONDS,
    }))


def _self_hosted_callback_post(request):
    try:
        body = wework_views._parse_json_body(request.body)
    except ValueError as exc:
        return wework_views._error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)
    debug_log(
        logger,
        "[企微调试] POST 统一回调收到参数 path=%s params=%s",
        request.path, body,
    )

    if "state" not in body or body.get("state") is None:
        return wework_views._error_response(
            ErrorCode.PARAM_MISSING, "缺少必要参数: state", status=400
        )
    state_value = body.get("state")
    if not isinstance(state_value, str) or not state_value.strip():
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: state", status=400
        )
    state_value = state_value.strip()
    if len(state_value) > 128:
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )
    if not body.get("error"):
        if "code" not in body or body.get("code") is None:
            return wework_views._error_response(
                ErrorCode.PARAM_MISSING, "缺少必要参数: code", status=400
            )
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            return wework_views._error_response(
                ErrorCode.PARAM_INVALID, "参数格式错误: code", status=400
            )

    state_record = WeChatWorkAuthState.objects.filter(
        state=state_value, mode__in=SELF_HOSTED_ALL_MODES
    ).first()
    if (
        state_record is None
        or state_record.used_at is not None
        or state_record.expires_at <= timezone.now()
    ):
        debug_log(
            logger,
            "[企微调试] POST 统一回调 state 无效或已过期 state_prefix=%s",
            state_value[:12],
        )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    debug_log(
        logger,
        "[企微调试] POST 统一回调 state 命中 app_key=%s mode=%s redirect_uri=%s "
        "bind_user_id=%s",
        state_record.app_key, state_record.mode, state_record.redirect_uri,
        state_record.bind_user_id,
    )
    app = Application.objects.filter(app_key=state_record.app_key).first()
    if app is None:
        return wework_views._error_response(ErrorCode.APP_KEY_INVALID, status=400)
    if not app.status:
        return wework_views._error_response(ErrorCode.APP_DISABLED, status=403)
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        return wework_views._error_response(ErrorCode.TENANT_DISABLED, status=403)
    if not app.wechat_work_login_enabled:
        return wework_views._error_response(
            ErrorCode.WECHAT_WORK_LOGIN_DISABLED, status=403
        )
    is_bind = state_record.mode in SELF_HOSTED_BIND_MODES
    debug_log(
        logger,
        "[企微调试] POST 统一回调模式判定 app_key=%s is_bind=%s mode=%s",
        app.app_key, is_bind, state_record.mode,
    )
    redirect_error = validate_wechat_work_callback_redirect_uri(
        app, "bind" if is_bind else "login", state_record.redirect_uri
    )
    if redirect_error:
        debug_log(
            logger,
            "[企微调试] POST 统一回调 redirect_uri 校验失败 app_key=%s purpose=%s error=%s",
            app.app_key, "bind" if is_bind else "login", redirect_error,
        )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, redirect_error, status=400
        )

    user = None
    if is_bind:
        user, error = wework_views._authenticate_bearer_user(request, app)
        if error is not None:
            return error
        if user.id != state_record.bind_user_id:
            debug_log(
                logger,
                "[企微调试] POST 统一回调绑定用户不匹配 app_key=%s state_user_id=%s "
                "request_user_id=%s",
                app.app_key, state_record.bind_user_id, user.id,
            )
            return wework_views._error_response(
                ErrorCode.USER_ACCESS_DENIED,
                "绑定发起用户与当前登录用户不一致",
                status=403,
            )

    if is_bind:
        state_record = consume_state_bound(
            state_value,
            state_record.app_key,
            redirect_uri=state_record.redirect_uri,
            modes=SELF_HOSTED_BIND_MODES,
            bind_user_id=user.id,
        )
    else:
        state_record = consume_state_bound(
            state_value,
            state_record.app_key,
            redirect_uri=state_record.redirect_uri,
            modes=SELF_HOSTED_MODES,
        )
    if state_record is None:
        debug_log(
            logger,
            "[企微调试] POST 统一回调 state 消费失败 app_key=%s is_bind=%s",
            app.app_key, is_bind,
        )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    debug_log(
        logger,
        "[企微调试] POST 统一回调分发处理 app_key=%s is_bind=%s",
        app.app_key, is_bind,
    )
    if is_bind:
        return _handle_bind_callback_json(request, app, tenant, state_record, user, body)
    return _handle_login_callback_json(request, app, tenant, state_record, body)


@_public_json_view
def self_hosted_callback(request):
    """企业微信统一回调：GET 302 转发（默认），POST JSON 变体（服务端转发模式）"""
    if request.method == "POST":
        return _self_hosted_callback_post(request)
    if request.method != "GET":
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "仅支持 GET/POST 请求", status=405
        )
    return _self_hosted_callback_get(request)


def _self_hosted_callback_get(request):
    """GET 统一回调：按 state 模式完成登录或绑定，并 302 回应用 redirect_uri"""
    debug_log(
        logger,
        "[企微调试] GET 统一回调收到参数 path=%s params=%s",
        request.path, request.GET.dict(),
    )
    state_value = (request.GET.get("state") or "").strip()
    state_record = None
    if state_value and len(state_value) <= 128:
        state_record = WeChatWorkAuthState.objects.filter(
            state=state_value, mode__in=SELF_HOSTED_ALL_MODES
        ).first()
    if (
        state_record is None
        or state_record.used_at is not None
        or state_record.expires_at <= timezone.now()
    ):
        debug_log(
            logger,
            "[企微调试] GET 统一回调 state 无效或已过期 state_prefix=%s",
            state_value[:12] if state_value else "",
        )
        if state_record is not None and state_record.mode in SELF_HOSTED_BIND_MODES:
            return _bind_error_page(
                request, state_record, ErrorCode.PARAM_INVALID,
                "绑定请求已失效，请返回应用重新发起绑定",
            )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    is_bind = state_record.mode in SELF_HOSTED_BIND_MODES
    debug_log(
        logger,
        "[企微调试] GET 统一回调 state 命中 app_key=%s mode=%s is_bind=%s "
        "redirect_uri=%s bind_user_id=%s cookie_required=%s",
        state_record.app_key, state_record.mode, is_bind,
        state_record.redirect_uri, state_record.bind_user_id,
        bool(state_record.browser_token_hash),
    )
    if state_record.browser_token_hash:
        cookie_name = (
            SELF_HOSTED_BIND_COOKIE_NAME if is_bind else SELF_HOSTED_LOGIN_COOKIE_NAME
        )
        if not _browser_cookie_matches(request, cookie_name, state_record):
            debug_log(
                logger,
                "[企微调试] GET 统一回调浏览器 Cookie 校验失败 app_key=%s is_bind=%s "
                "cookie_name=%s",
                state_record.app_key, is_bind, cookie_name,
            )
            message = (
                "请在发起绑定的同一浏览器中完成绑定，或重新发起绑定"
                if is_bind
                else "请在发起登录的同一浏览器中完成登录，或重新发起登录"
            )
            if is_bind:
                return _bind_error_page(
                    request, state_record, ErrorCode.PARAM_INVALID, message
                )
            return wework_views._error_response(
                ErrorCode.PARAM_INVALID, message, status=403
            )

    state_record = consume_state_bound(
        state_value,
        state_record.app_key,
        redirect_uri=state_record.redirect_uri,
        modes=SELF_HOSTED_ALL_MODES,
    )
    if state_record is None:
        debug_log(
            logger,
            "[企微调试] GET 统一回调 state 消费失败 is_bind=%s",
            is_bind,
        )
        if is_bind:
            return _bind_error_page(
                request, None, ErrorCode.PARAM_INVALID,
                "绑定请求已失效，请返回应用重新发起绑定",
            )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    app = Application.objects.filter(app_key=state_record.app_key).first()
    if app is None:
        if is_bind:
            return _bind_error_page(
                request, state_record, ErrorCode.APP_KEY_INVALID,
                "应用不存在或已失效，请返回应用重新发起绑定",
            )
        return wework_views._error_response(ErrorCode.APP_KEY_INVALID, status=400)
    if not app.status:
        if is_bind:
            return _bind_error_page(
                request, state_record, ErrorCode.APP_DISABLED,
                "应用已被禁用，无法完成绑定，请联系管理员",
            )
        return wework_views._error_response(ErrorCode.APP_DISABLED, status=403)
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        if is_bind:
            return _bind_error_page(
                request, state_record, ErrorCode.TENANT_DISABLED,
                "租户不可用，无法完成绑定，请联系管理员",
            )
        return wework_views._error_response(ErrorCode.TENANT_DISABLED, status=403)
    if not app.wechat_work_login_enabled:
        if is_bind:
            return _bind_error_page(
                request, state_record, ErrorCode.WECHAT_WORK_LOGIN_DISABLED,
                "企业微信登录/绑定未启用，请联系管理员",
            )
        return wework_views._error_response(
            ErrorCode.WECHAT_WORK_LOGIN_DISABLED, status=403
        )
    redirect_error = validate_wechat_work_callback_redirect_uri(
        app, "bind" if is_bind else "login", state_record.redirect_uri
    )
    if redirect_error:
        debug_log(
            logger,
            "[企微调试] GET 统一回调 redirect_uri 校验失败 app_key=%s purpose=%s error=%s",
            app.app_key, "bind" if is_bind else "login", redirect_error,
        )
        if is_bind:
            return _bind_error_page(
                request, state_record, ErrorCode.PARAM_INVALID,
                "绑定回调地址配置异常，请联系管理员",
            )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, redirect_error, status=400
        )

    debug_log(
        logger,
        "[企微调试] GET 统一回调分发处理 app_key=%s is_bind=%s",
        app.app_key, is_bind,
    )
    if is_bind:
        return _handle_bind_callback(request, app, tenant, state_record)
    return _handle_login_callback(request, app, tenant, state_record)


def _mask_display(value):
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 2:
        return text[0] + "*"
    return text[:2] + "***" + text[-2:]


def _mask_phone(value):
    phone = str(value or "").strip()
    if not phone:
        return ""
    if len(phone) >= 7:
        return f"{phone[:3]}****{phone[-4:]}"
    return "****"


def _pending_bind_identity_display(identity):
    identity = identity or {}
    for key in ("userid", "open_userid", "openid"):
        if identity.get(key):
            return "企业微信成员" if key != "openid" else "企业微信用户", _mask_display(identity[key])
    return "企业微信身份", ""


def _get_valid_pending_bind(raw_token):
    if not raw_token:
        return None
    return (
        WeChatWorkPendingBind.objects.select_related("app", "tenant", "user")
        .filter(
            token_hash=hash_browser_token(raw_token),
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .first()
    )


def _consume_pending_bind(raw_token):
    if not raw_token:
        return None
    now = timezone.now()
    updated = WeChatWorkPendingBind.objects.filter(
        token_hash=hash_browser_token(raw_token),
        used_at__isnull=True,
        expires_at__gt=now,
    ).update(used_at=now)
    if updated != 1:
        return None
    return (
        WeChatWorkPendingBind.objects.select_related("app", "tenant", "user")
        .filter(token_hash=hash_browser_token(raw_token))
        .first()
    )


def _pending_bind_active(record):
    return bool(
        record
        and record.app
        and record.app.status
        and record.app.wechat_work_login_enabled
        and record.tenant
        and record.tenant.status
        and record.user
        and record.user.status == 1
        and record.user.tenant_id == record.tenant_id
        and record.app.tenant_id == record.tenant_id
    )


def _pending_bind_inactive_error(record):
    """确认阶段记录失效的具体原因，返回 (code, message)。"""
    if record.app is None or not record.app.status:
        return ErrorCode.APP_DISABLED, "应用已被禁用，无法完成绑定"
    if not record.app.wechat_work_login_enabled:
        return ErrorCode.WECHAT_WORK_LOGIN_DISABLED, "企业微信登录已关闭，无法完成绑定"
    if record.tenant is None or not record.tenant.status:
        return ErrorCode.TENANT_DISABLED, "租户已停用，无法完成绑定"
    if record.user is None:
        return ErrorCode.USER_ACCESS_DENIED, "绑定账号不存在，请返回应用重新发起绑定"
    if (
        record.user.tenant_id != record.tenant_id
        or record.app.tenant_id != record.tenant_id
    ):
        return ErrorCode.USER_ACCESS_DENIED, "绑定账号不属于当前应用租户，无法完成绑定"
    if record.user.status != 1:
        return ErrorCode.USER_DISABLED, "账号已被禁用，无法完成绑定"
    return ErrorCode.USER_DISABLED, "账号或应用状态异常，无法完成绑定"


def _render_pending_bind_page(request, context, status=200):
    response = render(
        request, "accounts/wecom_bind_confirm.html", context, status=status
    )
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def bind_confirm_page(request):
    """自助绑定扫码后的身份确认页（仅 GET）"""
    if request.method != "GET":
        return _render_pending_bind_page(
            request, {"error_message": "仅支持 GET 请求", "token": ""}, status=405
        )
    token = (request.GET.get("token") or "").strip()
    debug_log(
        logger,
        "[企微调试] 访问绑定确认页 path=%s params=%s",
        request.path, request.GET.dict(),
    )
    record = _get_valid_pending_bind(token)
    if record is None:
        debug_log(
            logger,
            "[企微调试] 绑定确认页记录无效或已过期 app_key=%s user_id=%s",
            None, None,
        )
        return _render_pending_bind_page(
            request,
            {
                "error_message": "确认链接无效或已过期，请重新发起绑定",
                "token": "",
            },
            status=400,
        )
    if not _pending_bind_active(record):
        _inactive_code, inactive_message = _pending_bind_inactive_error(record)
        debug_log(
            logger,
            "[企微调试] 绑定确认页记录状态异常 app_key=%s user_id=%s reason=%s",
            record.app.app_key if record.app else None,
            record.user_id, inactive_message,
        )
        return _render_pending_bind_page(
            request,
            {"error_message": inactive_message, "token": ""},
            status=403,
        )
    debug_log(
        logger,
        "[企微调试] 绑定确认页展示确认信息 app_key=%s user_id=%s pending_bind_id=%s",
        record.app.app_key, record.user_id, record.id,
    )
    identity_label, identity_display = _pending_bind_identity_display(record.identity)
    account_display = _mask_display(
        record.user.username or getattr(record.user, "nickname", "") or record.user_id
    )
    wecom_mobile = str((record.identity or {}).get("mobile") or "").strip()
    can_import_phone = bool(
        not (record.user.phone or "").strip() and wecom_mobile
    )
    context = {
        "token": token,
        "error_message": "",
        "app_name": record.app.name or record.app.app_key,
        "tenant_name": record.tenant.name or "",
        "identity_label": identity_label,
        "identity_display": identity_display or "（未知身份）",
        "corp_name": (record.identity or {}).get("corp_name") or "",
        "account_display": account_display,
        "can_import_phone": can_import_phone,
        "wecom_phone_masked": _mask_phone(wecom_mobile),
    }
    return _render_pending_bind_page(request, context)


def bind_error_page(request):
    """自助/服务端绑定回调中断后的 UAIS 错误提示页"""
    if request.method != "GET":
        return _render_pending_bind_page(
            request, {"error_message": "仅支持 GET 请求", "token": ""}, status=405
        )
    token = (request.GET.get("token") or "").strip()
    message = "绑定请求已失效，请返回原页面重新发起绑定"
    status = 400
    if token:
        try:
            payload = signing.loads(
                token,
                salt=BIND_ERROR_PAGE_SALT,
                max_age=BIND_ERROR_PAGE_TTL_SECONDS,
            )
        except signing.BadSignature:
            payload = None
        if isinstance(payload, dict) and payload.get("message"):
            message = str(payload["message"])
            status = 200
    response = _render_pending_bind_page(
        request, {"error_message": message, "token": ""}, status=status
    )
    response.delete_cookie(SELF_HOSTED_BIND_COOKIE_NAME, path="/")
    return response


@_public_json_view
def public_bind_confirm(request):
    """自助绑定身份确认/取消接口：一次性确认凭证"""
    if request.method != "POST":
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "仅支持 POST 请求", status=405
        )
    try:
        body = wework_views._parse_json_body(request.body)
    except ValueError as exc:
        return wework_views._error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)
    token = body.get("token")
    action = body.get("action") or "confirm"
    debug_log(
        logger,
        "[企微调试] 绑定确认接口收到参数 path=%s params=%s",
        request.path, body,
    )
    if not isinstance(token, str) or not token.strip():
        return wework_views._error_response(
            ErrorCode.PARAM_MISSING, "缺少必要参数: token", status=400
        )
    if action not in ("confirm", "cancel"):
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: action", status=400
        )
    import_phone = body.get("import_phone", True)
    if not isinstance(import_phone, bool):
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: import_phone", status=400
        )
    record = _consume_pending_bind(token.strip())
    if record is None:
        debug_log(
            logger,
            "[企微调试] 绑定确认失败 token 无效或已过期 action=%s",
            action,
        )
        return wework_views._error_response(
            ErrorCode.PARAM_INVALID, "确认链接无效或已过期，请重新发起绑定", status=400
        )
    debug_log(
        logger,
        "[企微调试] 绑定确认记录已消费 app_key=%s user_id=%s pending_bind_id=%s action=%s "
        "active=%s",
        record.app.app_key, record.user_id, record.id, action,
        _pending_bind_active(record),
    )
    if action == "cancel":
        debug_log(
            logger,
            "[企微调试] 用户取消绑定 app_key=%s user_id=%s pending_bind_id=%s",
            record.app.app_key, record.user_id, record.id,
        )
        return wework_views._success_response({
            "status": "cancelled",
            "message": "已取消绑定，请返回应用重新发起绑定",
        })
    if not _pending_bind_active(record):
        inactive_code, inactive_message = _pending_bind_inactive_error(record)
        debug_log(
            logger,
            "[企微调试] 绑定确认被拒绝 app_key=%s user_id=%s pending_bind_id=%s "
            "reason=%s",
            record.app.app_key, record.user_id, record.id, inactive_message,
        )
        return wework_views._error_response(
            inactive_code,
            inactive_message,
            status=403,
        )
    try:
        result = complete_wechat_work_bind(
            record.app, record.tenant, record.user,
            record.identity or {}, record.scope, record.login_mode,
            import_phone=import_phone,
        )
    except WeChatWorkLoginError as exc:
        debug_log(
            logger,
            "[企微调试] 绑定确认失败 app_key=%s user_id=%s pending_bind_id=%s "
            "code=%s message=%s",
            record.app.app_key, record.user_id, record.id, exc.code, exc.message,
        )
        return wework_views._error_response(
            exc.code, exc.message, exc.http_status,
        )
    except WeChatWorkAPIException as exc:
        debug_log(
            logger,
            "[企微调试] 绑定确认失败 app_key=%s user_id=%s pending_bind_id=%s "
            "code=%s message=%s",
            record.app.app_key, record.user_id, record.id, exc.code, exc.message,
        )
        return wework_views._error_response(
            exc.code, exc.message, exc.http_status,
            data=exc.detail_data(),
        )
    except SecretDecryptionError:
        logger.error("自助绑定确认密钥解密失败: app_id=%s", record.app_id)
        message = "绑定失败，请稍后重试"
        return wework_views._error_response(
            ErrorCode.INTERNAL_ERROR, message, 500,
        )
    except Exception as exc:
        logger.error(
            "自助绑定确认异常: app_id=%s, exception=%s",
            record.app_id, type(exc).__name__,
        )
        message = "绑定失败，请稍后重试"
        return wework_views._error_response(
            ErrorCode.INTERNAL_ERROR, message, 500,
        )
    data = dict(result)
    data["status"] = "bound"
    data["wework_bind"] = "success"
    data["redirect_url"] = _bind_result_url(record, {
        "wework_bind": "success",
        "already_bound": "true" if result.get("already_bound") else "false",
    })
    debug_log(
        logger,
        "[企微调试] 绑定确认成功 app_key=%s user_id=%s pending_bind_id=%s "
        "already_bound=%s",
        record.app.app_key, record.user_id, record.id,
        bool(result.get("already_bound")),
    )
    return wework_views._success_response(data)
