import json
import logging

from django.http import JsonResponse

from apps.accounts.models import Tenant, User
from apps.accounts.wechat_work_service import (
    ALLOWED_SCOPES,
    PASS_WITHOUT_PERSIST_HINT,
    WeChatWorkConfigError,
    WeChatWorkLoginError,
    app_config_complete,
    attach_wechat_work_mobile,
    complete_wechat_work_bind,
    complete_wechat_work_login,
    get_identity_with_retry,
    hash_browser_token,
    policy_valid,
    resolve_js_sdk_url,
    resolve_wechat_work_redirect_uri,
    write_login_failure_audit,
)
from apps.accounts.wechat_work_utils import (
    SELF_HOSTED_BIND_MODES,
    SELF_HOSTED_BIND_OAUTH_MODE,
    SELF_HOSTED_BIND_QR_MODE,
    SELF_HOSTED_MODES,
    SELF_HOSTED_OAUTH_MODE,
    SELF_HOSTED_QR_MODE,
    WeChatWorkAPIException,
    build_authorize_url,
    consume_state_bound,
    issue_state,
)
from common.errors import ErrorCode
from common.field_crypto import SecretDecryptionError
from common.logging_filters import debug_log
from common.response import api_response, apply_no_store
from common.token_security import CacheUnavailableError, is_token_revoked
from common.utils import decode_access_token
from .auth import signed_app_view
from .bind_channel import (
    BIND_TICKET_TTL_SECONDS,
    build_bind_url,
    issue_bind_ticket,
)

logger = logging.getLogger(__name__)

SELF_HOSTED_STATE_TTL_SECONDS = 600
SELF_HOSTED_SCENES = ("qr", "oauth")
SELF_HOSTED_GENERIC_MODE = "self_hosted"


def _error_response(code, message=None, status=400, data=None):
    response = JsonResponse(
        api_response(code, message=message, data=data),
        status=status,
        json_dumps_params={"ensure_ascii": False},
    )
    return apply_no_store(response)


def _success_response(data):
    response = JsonResponse(
        api_response(ErrorCode.SUCCESS, data),
        json_dumps_params={"ensure_ascii": False},
    )
    return apply_no_store(response)


def _parse_json_body(raw_body):
    if not raw_body:
        raise ValueError("请求体不能为空")
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("请求体必须是合法的 JSON")
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return data


def _failure_reason(code):
    return {
        ErrorCode.PARAM_INVALID: "state_invalid",
        ErrorCode.USER_DISABLED: "user_disabled",
        ErrorCode.WECHAT_WORK_BINDING_REQUIRED: "binding_required",
        ErrorCode.WECHAT_WORK_AUTH_EXPIRED: "wechat_auth_expired",
        ErrorCode.WECHAT_API_ERROR: "wechat_api_error",
        ErrorCode.WECHAT_NOT_CONFIGURED: "wechat_not_configured",
        ErrorCode.INTERNAL_ERROR: "internal_error",
    }.get(code, str(code))


def _resolve_scene(body, forced_scene=None):
    scene = body.get("scene")
    if scene is None or scene == "":
        return forced_scene or "qr", None
    if not isinstance(scene, str) or scene not in SELF_HOSTED_SCENES:
        return None, _error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: scene", status=400
        )
    if forced_scene is not None and scene != forced_scene:
        return None, _error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: scene", status=400
        )
    return scene, None


def _resolve_scope(body, scene):
    raw_scope = body.get("scope")
    if scene == "oauth":
        if raw_scope in (None, ""):
            return "snsapi_base", None
    else:
        if raw_scope in (None, ""):
            return "", None
    if not isinstance(raw_scope, str) or raw_scope not in ALLOWED_SCOPES:
        return None, _error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: scope", status=400
        )
    return (raw_scope if scene == "oauth" else ""), None


def _authenticate_bearer_user(request, app):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, _error_response(ErrorCode.TOKEN_INVALID, "缺少 Token", status=401)
    payload = decode_access_token(auth_header[7:])
    if payload is None:
        return None, _error_response(ErrorCode.TOKEN_EXPIRED, status=401)
    if payload.get("token_type") != "access" or not payload.get("jti"):
        return None, _error_response(ErrorCode.TOKEN_INVALID, "Token 类型无效", status=401)
    if payload.get("transient") is True:
        return None, _error_response(ErrorCode.TOKEN_INVALID, "临时身份不可绑定", status=401)
    try:
        if is_token_revoked(jti=payload.get("jti"), sid=payload.get("sid")):
            return None, _error_response(ErrorCode.TOKEN_INVALID, "Token 已失效", status=401)
    except CacheUnavailableError:
        return None, _error_response(ErrorCode.INTERNAL_ERROR, status=503)
    user_id = payload.get("user_id")
    if not user_id:
        return None, _error_response(ErrorCode.TOKEN_INVALID, status=401)
    if payload.get("tenant_id") != app.tenant_id:
        return None, _error_response(
            ErrorCode.USER_ACCESS_DENIED, "Token 与当前应用租户不匹配", status=403
        )
    user = User.objects.filter(id=user_id, status=1).first()
    if user is None:
        return None, _error_response(ErrorCode.USER_NOT_FOUND, status=401)
    if user.tenant_id != app.tenant_id:
        return None, _error_response(
            ErrorCode.USER_ACCESS_DENIED, "Token 与当前应用租户不匹配", status=403
        )
    if not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
        return None, _error_response(ErrorCode.TENANT_DISABLED, "租户已停用", status=403)
    return user, None


def _create_login_session(
    app, body, forced_scene=None, bind_user=None, client_state=None,
    browser_token=None,
):
    """构造自托管登录/绑定会话数据；成功返回 (data, None)，失败返回 (None, error_response)"""
    purpose = "login" if bind_user is None else "bind"
    debug_log(
        logger,
        "[企微调试] 创建%s会话 app_key=%s bind_user_id=%s params=%s",
        "绑定" if purpose == "bind" else "登录",
        app.app_key,
        bind_user.id if bind_user is not None else None,
        body,
    )
    redirect_uri, redirect_error, redirect_from_config = resolve_wechat_work_redirect_uri(
        app, purpose, body.get("redirect_uri")
    )
    if redirect_error:
        debug_log(
            logger,
            "[企微调试] redirect_uri 解析失败 purpose=%s app_key=%s error=%s",
            purpose, app.app_key, redirect_error,
        )
        error_code = (
            ErrorCode.PARAM_MISSING
            if redirect_error.startswith("缺少必要参数")
            else ErrorCode.PARAM_INVALID
        )
        return None, _error_response(error_code, redirect_error, status=400)

    scene, error = _resolve_scene(body, forced_scene)
    if error is not None:
        debug_log(
            logger,
            "[企微调试] scene 校验失败 purpose=%s app_key=%s scene_input=%s",
            purpose, app.app_key, body.get("scene"),
        )
        return None, error
    scope, error = _resolve_scope(body, scene)
    if error is not None:
        debug_log(
            logger,
            "[企微调试] scope 校验失败 purpose=%s app_key=%s scene=%s scope_input=%s",
            purpose, app.app_key, scene, body.get("scope"),
        )
        return None, error

    try:
        if not app_config_complete(app):
            debug_log(
                logger,
                "[企微调试] 企业微信应用配置不完整 purpose=%s app_id=%s app_key=%s",
                purpose, app.id, app.app_key,
            )
            return None, _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
        js_sdk_url = resolve_js_sdk_url() if scene == "qr" else None
    except SecretDecryptionError:
        logger.error("自托管企业微信登录配置解密失败: app_id=%s", app.id)
        return None, _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except WeChatWorkConfigError:
        return None, _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if not redirect_from_config and redirect_uri not in (app.callback_urls or []):
        debug_log(
            logger,
            "[企微调试] redirect_uri 不在白名单 purpose=%s app_key=%s redirect_uri=%s",
            purpose, app.app_key, redirect_uri,
        )
        return None, _error_response(ErrorCode.PARAM_INVALID, "回调地址不在白名单内", status=400)

    if bind_user is None and not policy_valid(app):
        debug_log(
            logger,
            "[企微调试] 未绑定策略不允许通过 purpose=%s app_key=%s policy=%s",
            purpose, app.app_key, app.unpersisted_user_policy,
        )
        return None, _error_response(ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT, status=400)

    corpid = (app.wechat_work_corpid or "").strip()
    agentid = (app.wechat_work_agentid or "").strip()
    if bind_user is None:
        mode = SELF_HOSTED_OAUTH_MODE if scene == "oauth" else SELF_HOSTED_QR_MODE
        bind_user_id = None
    else:
        mode = SELF_HOSTED_BIND_OAUTH_MODE if scene == "oauth" else SELF_HOSTED_BIND_QR_MODE
        bind_user_id = bind_user.id
    state_record = issue_state(
        app_key=app.app_key,
        redirect_uri=redirect_uri,
        scope=scope,
        mode=mode,
        client_state=client_state,
        bind_user_id=bind_user_id,
        browser_token_hash=(
            hash_browser_token(browser_token) if browser_token else None
        ),
    )
    debug_log(
        logger,
        "[企微调试] %s会话已创建 app_key=%s mode=%s redirect_uri=%s redirect_source=%s "
        "state_prefix=%s bind_user_id=%s",
        "绑定" if purpose == "bind" else "登录",
        app.app_key, mode, redirect_uri,
        "config" if redirect_from_config else "request",
        state_record.state[:12], bind_user_id,
    )
    data = {
        "scene": scene,
        "appid": corpid,
        "agentid": agentid,
        "redirect_uri": redirect_uri,
        "state": state_record.state,
        "expires_in": SELF_HOSTED_STATE_TTL_SECONDS,
    }
    if bind_user is not None:
        data["purpose"] = "bind"
        data["user_id"] = bind_user.id
    if scene == "qr":
        data["qr_login_url"] = build_authorize_url(
            mode="qr",
            corpid=corpid,
            agentid=agentid,
            callback_url=redirect_uri,
            scope="",
            state=state_record.state,
        )
        data["js_sdk_url"] = js_sdk_url
    else:
        data["scope"] = scope
        data["authorize_url"] = build_authorize_url(
            mode="oauth",
            corpid=corpid,
            agentid=agentid,
            callback_url=redirect_uri,
            scope=scope,
            state=state_record.state,
        )
    return data, None


def _login_sessions_impl(request, forced_scene=None, bind_user=None):
    app = request.signed_app
    try:
        body = _parse_json_body(request.raw_body)
    except ValueError as exc:
        return _error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)
    data, error = _create_login_session(
        app, body, forced_scene=forced_scene, bind_user=bind_user
    )
    if error is not None:
        return error
    return _success_response(data)


def _complete_self_hosted_login(
    app, tenant, code, state_record, bind_browser=False, browser_token_hash=None,
):
    """自托管授权码换取 Token 共享核心：取企业微信身份并完成登录"""
    identity, access_token = get_identity_with_retry(app, code)
    return complete_wechat_work_login(
        app, tenant, identity, None, access_token,
        state_record.scope or "", state_record.mode,
        redirect_uri=state_record.redirect_uri,
        client_state=state_record.client_state,
        flow="self_hosted",
        bind_browser=bind_browser,
        browser_token_hash=browser_token_hash,
    )


def _token_exchanges_impl(request):
    app = request.signed_app
    tenant = request.signed_tenant
    try:
        body = _parse_json_body(request.raw_body)
    except ValueError as exc:
        return _error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    for field in ("code", "state"):
        if field not in body or body.get(field) is None:
            return _error_response(ErrorCode.PARAM_MISSING, "缺少必要参数: {}".format(field), status=400)
        if not isinstance(body.get(field), str) or not body.get(field).strip():
            return _error_response(ErrorCode.PARAM_INVALID, "参数格式错误: {}".format(field), status=400)

    code = body["code"]
    state = body["state"]
    debug_log(
        logger,
        "[企微调试] 自托管登录换取收到参数 app_key=%s params=%s",
        app.app_key, body,
    )
    redirect_uri, redirect_error, redirect_from_config = resolve_wechat_work_redirect_uri(
        app, "login", body.get("redirect_uri")
    )
    if redirect_error:
        debug_log(
            logger,
            "[企微调试] 自托管登录换取 redirect_uri 解析失败 app_key=%s error=%s",
            app.app_key, redirect_error,
        )
        error_code = (
            ErrorCode.PARAM_MISSING
            if redirect_error.startswith("缺少必要参数")
            else ErrorCode.PARAM_INVALID
        )
        return _error_response(error_code, redirect_error, status=400)

    try:
        if not app_config_complete(app):
            write_login_failure_audit(tenant, app, "wechat_not_configured", SELF_HOSTED_GENERIC_MODE)
            return _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
        if not policy_valid(app):
            return _error_response(ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT, status=400)
    except SecretDecryptionError:
        logger.error("自托管企业微信授权码核验配置解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", SELF_HOSTED_GENERIC_MODE)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if not redirect_from_config and redirect_uri not in (app.callback_urls or []):
        debug_log(
            logger,
            "[企微调试] 自托管登录换取 redirect_uri 不在白名单 app_key=%s redirect_uri=%s",
            app.app_key, redirect_uri,
        )
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址不在白名单内", status=400)

    state_record = consume_state_bound(
        state,
        app.app_key,
        redirect_uri=redirect_uri,
        modes=SELF_HOSTED_MODES,
    )
    if state_record is None:
        debug_log(
            logger,
            "[企微调试] 自托管登录换取 state 无效或已过期 app_key=%s state_prefix=%s",
            app.app_key, state[:12],
        )
        write_login_failure_audit(tenant, app, "state_invalid", SELF_HOSTED_GENERIC_MODE)
        return _error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    login_mode = state_record.mode
    debug_log(
        logger,
        "[企微调试] 自托管登录换取 state 已消费 app_key=%s mode=%s redirect_uri=%s",
        app.app_key, login_mode, state_record.redirect_uri,
    )
    try:
        result = _complete_self_hosted_login(
            app, tenant, code, state_record,
            browser_token_hash=state_record.browser_token_hash,
        )
    except WeChatWorkLoginError as exc:
        debug_log(
            logger,
            "[企微调试] 自托管登录换取失败 app_key=%s code=%s message=%s",
            app.app_key, exc.code, exc.message,
        )
        write_login_failure_audit(tenant, app, _failure_reason(exc.code), login_mode)
        return _error_response(exc.code, exc.message, status=exc.http_status)
    except WeChatWorkAPIException as exc:
        debug_log(
            logger,
            "[企微调试] 自托管登录换取企业微信接口失败 app_key=%s code=%s message=%s",
            app.app_key, exc.code, exc.message,
        )
        write_login_failure_audit(tenant, app, _failure_reason(exc.code), login_mode)
        return _error_response(
            exc.code, exc.message, status=exc.http_status, data=exc.detail_data()
        )
    except SecretDecryptionError:
        logger.error("自托管企业微信授权码核验密钥解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except Exception as exc:
        logger.error(
            "自托管企业微信授权码核验异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        write_login_failure_audit(tenant, app, "internal_error", login_mode)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if result.get("needs_account_choice"):
        debug_log(
            logger,
            "[企微调试] 自托管登录换取结果 app_key=%s outcome=need_account_choice",
            app.app_key,
        )
        token = result["pending_token"]
        return _success_response({
            "status": "need_account_choice",
            "pending_token": token,
            "choice_url": request.build_absolute_uri(
                "/wecom-login/choice?token={}".format(token)
            ),
            "expires_in": result.get("expires_in", 600),
        })
    debug_log(
        logger,
        "[企微调试] 自托管登录换取结果 app_key=%s outcome=success",
        app.app_key,
    )
    return _success_response(result)


@signed_app_view("login_sessions", "WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT")
def login_sessions(request):
    """兼容旧版自托管二维码登录会话接口（固定 qr 场景）"""
    return _login_sessions_impl(request, forced_scene="qr")


@signed_app_view("token_exchanges", "WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT")
def token_exchanges(request):
    """兼容旧版自托管二维码换取接口（同时支持 qr 与 oauth 场景 state）"""
    return _token_exchanges_impl(request)


@signed_app_view("login_sessions", "WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT")
def self_hosted_login_sessions(request):
    """自托管登录物料接口，按 scene 下发二维码或网页授权物料"""
    return _login_sessions_impl(request)


@signed_app_view("token_exchanges", "WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT")
def self_hosted_token_exchanges(request):
    """自托管授权码换取 UAIS Token 统一接口"""
    return _token_exchanges_impl(request)


def _bind_sessions_impl(request):
    app = request.signed_app
    user, error = _authenticate_bearer_user(request, app)
    if error is not None:
        return error
    return _login_sessions_impl(request, bind_user=user)


def _bindings_impl(request):
    app = request.signed_app
    tenant = request.signed_tenant
    user, error = _authenticate_bearer_user(request, app)
    if error is not None:
        return error
    try:
        body = _parse_json_body(request.raw_body)
    except ValueError as exc:
        return _error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    for field in ("code", "state"):
        if field not in body or body.get(field) is None:
            return _error_response(ErrorCode.PARAM_MISSING, "缺少必要参数: {}".format(field), status=400)
        if not isinstance(body.get(field), str) or not body.get(field).strip():
            return _error_response(ErrorCode.PARAM_INVALID, "参数格式错误: {}".format(field), status=400)

    code = body["code"]
    state = body["state"]
    import_phone = body.get("import_phone", True)
    if not isinstance(import_phone, bool):
        return _error_response(
            ErrorCode.PARAM_INVALID, "参数格式错误: import_phone", status=400
        )
    debug_log(
        logger,
        "[企微调试] 自托管绑定换取收到参数 app_key=%s user_id=%s params=%s",
        app.app_key, user.id, body,
    )
    redirect_uri, redirect_error, redirect_from_config = resolve_wechat_work_redirect_uri(
        app, "bind", body.get("redirect_uri")
    )
    if redirect_error:
        debug_log(
            logger,
            "[企微调试] 自托管绑定 redirect_uri 解析失败 app_key=%s user_id=%s error=%s",
            app.app_key, user.id, redirect_error,
        )
        error_code = (
            ErrorCode.PARAM_MISSING
            if redirect_error.startswith("缺少必要参数")
            else ErrorCode.PARAM_INVALID
        )
        return _error_response(error_code, redirect_error, status=400)

    try:
        if not app_config_complete(app):
            debug_log(
                logger,
                "[企微调试] 自托管绑定配置不完整 app_key=%s user_id=%s",
                app.app_key, user.id,
            )
            return _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
    except SecretDecryptionError:
        logger.error("自托管企业微信绑定配置解密失败: app_id=%s", app.id)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except WeChatWorkConfigError:
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if not redirect_from_config and redirect_uri not in (app.callback_urls or []):
        debug_log(
            logger,
            "[企微调试] 自托管绑定 redirect_uri 不在白名单 app_key=%s redirect_uri=%s",
            app.app_key, redirect_uri,
        )
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址不在白名单内", status=400)

    state_record = consume_state_bound(
        state,
        app.app_key,
        redirect_uri=redirect_uri,
        modes=SELF_HOSTED_BIND_MODES,
        bind_user_id=user.id,
    )
    if state_record is None or state_record.bind_user_id != user.id:
        debug_log(
            logger,
            "[企微调试] 自托管绑定 state 无效或用户不匹配 app_key=%s user_id=%s state_prefix=%s",
            app.app_key, user.id, state[:12],
        )
        return _error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    login_mode = state_record.mode
    scope = state_record.scope or ""
    debug_log(
        logger,
        "[企微调试] 自托管绑定 state 已消费 app_key=%s user_id=%s mode=%s redirect_uri=%s",
        app.app_key, user.id, login_mode, state_record.redirect_uri,
    )
    try:
        identity, access_token = get_identity_with_retry(app, code)
        if import_phone and not (user.phone or "").strip():
            identity = attach_wechat_work_mobile(identity, access_token)
        result = complete_wechat_work_bind(
            app, tenant, user, identity, scope, login_mode,
            import_phone=import_phone,
        )
    except WeChatWorkLoginError as exc:
        debug_log(
            logger,
            "[企微调试] 自托管绑定失败 app_key=%s user_id=%s code=%s message=%s",
            app.app_key, user.id, exc.code, exc.message,
        )
        return _error_response(exc.code, exc.message, status=exc.http_status)
    except WeChatWorkAPIException as exc:
        debug_log(
            logger,
            "[企微调试] 自托管绑定企业微信接口失败 app_key=%s user_id=%s code=%s message=%s",
            app.app_key, user.id, exc.code, exc.message,
        )
        return _error_response(
            exc.code, exc.message, status=exc.http_status, data=exc.detail_data()
        )
    except SecretDecryptionError:
        logger.error("自托管企业微信绑定密钥解密失败: app_id=%s", app.id)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except Exception as exc:
        logger.error(
            "自托管企业微信绑定异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    debug_log(
        logger,
        "[企微调试] 自托管绑定完成 app_key=%s user_id=%s already_bound=%s",
        app.app_key, user.id, bool(result.get("already_bound")),
    )
    return _success_response(result)


@signed_app_view("bind_sessions", "WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT")
def self_hosted_bind_sessions(request):
    """自托管绑定物料接口，需同时携带已登录用户 Bearer Token"""
    return _bind_sessions_impl(request)


@signed_app_view("bindings", "WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT")
def self_hosted_bindings(request):
    """自托管显式绑定完成接口，需同时携带已登录用户 Bearer Token"""
    return _bindings_impl(request)


def _bind_tickets_impl(request):
    app = request.signed_app
    tenant = request.signed_tenant
    user, error = _authenticate_bearer_user(request, app)
    if error is not None:
        return error
    try:
        body = _parse_json_body(request.raw_body)
    except ValueError as exc:
        return _error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    debug_log(
        logger,
        "[企微调试] 创建托管绑定票据收到参数 app_key=%s user_id=%s params=%s",
        app.app_key, user.id, body,
    )
    redirect_uri, redirect_error, redirect_from_config = resolve_wechat_work_redirect_uri(
        app, "bind", body.get("redirect_uri")
    )
    if redirect_error:
        debug_log(
            logger,
            "[企微调试] 托管绑定票据 redirect_uri 解析失败 app_key=%s user_id=%s error=%s",
            app.app_key, user.id, redirect_error,
        )
        error_code = (
            ErrorCode.PARAM_MISSING
            if redirect_error.startswith("缺少必要参数")
            else ErrorCode.PARAM_INVALID
        )
        return _error_response(error_code, redirect_error, status=400)

    scene, error = _resolve_scene(body)
    if error is not None:
        return error
    scope, error = _resolve_scope(body, scene)
    if error is not None:
        return error

    client_state = body.get("state")
    if client_state is not None:
        if not isinstance(client_state, str) or len(client_state) > 256:
            return _error_response(ErrorCode.PARAM_INVALID, "参数格式错误: state", status=400)
        client_state = client_state or None

    try:
        if not app_config_complete(app):
            return _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
    except SecretDecryptionError:
        logger.error("托管绑定票据配置解密失败: app_id=%s", app.id)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except WeChatWorkConfigError:
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if not redirect_from_config and redirect_uri not in (app.callback_urls or []):
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址不在白名单内", status=400)

    _ticket, raw_ticket = issue_bind_ticket(
        app,
        tenant,
        user,
        redirect_uri,
        scene=scene,
        scope=scope,
        client_state=client_state,
    )
    debug_log(
        logger,
        "[企微调试] 托管绑定票据已创建 app_key=%s user_id=%s scene=%s redirect_uri=%s "
        "redirect_source=%s",
        app.app_key, user.id, scene, redirect_uri,
        "config" if redirect_from_config else "request",
    )
    return _success_response(
        {
            "bind_url": build_bind_url(request, raw_ticket),
            "scene": scene,
            "expires_in": BIND_TICKET_TTL_SECONDS,
        }
    )


@signed_app_view("bind_tickets", "WECHAT_WORK_BIND_TICKET_RATE_LIMIT")
def self_hosted_bind_tickets(request):
    """托管绑定通道：签发一次性绑定票据并返回整页跳转地址"""
    return _bind_tickets_impl(request)
