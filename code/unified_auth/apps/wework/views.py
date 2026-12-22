import json
import logging

from django.http import JsonResponse

from apps.accounts.wechat_work_service import (
    PASS_WITHOUT_PERSIST_HINT,
    WeChatWorkConfigError,
    WeChatWorkLoginError,
    app_config_complete,
    complete_wechat_work_login,
    get_identity_with_retry,
    policy_valid,
    resolve_js_sdk_url,
    validate_redirect_uri_format,
    write_login_failure_audit,
)
from apps.accounts.wechat_work_utils import (
    SELF_HOSTED_QR_MODE,
    WeChatWorkAPIException,
    build_authorize_url,
    consume_state_bound,
    issue_state,
)
from common.errors import ErrorCode
from common.field_crypto import SecretDecryptionError
from common.response import api_response, apply_no_store
from .auth import signed_app_view

logger = logging.getLogger(__name__)

SELF_HOSTED_STATE_TTL_SECONDS = 600


def _error_response(code, message=None, status=400):
    response = JsonResponse(
        api_response(code, message=message),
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
        ErrorCode.WECHAT_WORK_BINDING_REQUIRED: "binding_required",
        ErrorCode.WECHAT_WORK_AUTH_EXPIRED: "wechat_auth_expired",
        ErrorCode.WECHAT_API_ERROR: "wechat_api_error",
        ErrorCode.WECHAT_NOT_CONFIGURED: "wechat_not_configured",
        ErrorCode.INTERNAL_ERROR: "internal_error",
    }.get(code, str(code))


@signed_app_view("login_sessions", "WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT")
def login_sessions(request):
    app = request.signed_app
    try:
        body = _parse_json_body(request.raw_body)
    except ValueError as exc:
        return _error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    if "redirect_uri" not in body or body.get("redirect_uri") is None:
        return _error_response(ErrorCode.PARAM_MISSING, "缺少必要参数: redirect_uri", status=400)
    redirect_uri = body.get("redirect_uri")
    if not validate_redirect_uri_format(redirect_uri):
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址必须是合法的 HTTPS 地址", status=400)

    try:
        if not app_config_complete(app):
            return _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
        js_sdk_url = resolve_js_sdk_url()
    except SecretDecryptionError:
        logger.error("自托管企业微信登录配置解密失败: app_id=%s", app.id)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except WeChatWorkConfigError:
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if redirect_uri not in (app.callback_urls or []):
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址不在白名单内", status=400)

    if not policy_valid(app):
        return _error_response(ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT, status=400)

    corpid = app.wechat_work_corpid.strip()
    agentid = app.wechat_work_agentid.strip()
    state_record = issue_state(
        app_key=app.app_key,
        redirect_uri=redirect_uri,
        scope="",
        mode=SELF_HOSTED_QR_MODE,
    )
    qr_login_url = build_authorize_url(
        mode="qr",
        corpid=corpid,
        agentid=agentid,
        callback_url=redirect_uri,
        scope="",
        state=state_record.state,
    )
    return _success_response({
        "appid": corpid,
        "agentid": agentid,
        "redirect_uri": redirect_uri,
        "state": state_record.state,
        "qr_login_url": qr_login_url,
        "js_sdk_url": js_sdk_url,
        "expires_in": SELF_HOSTED_STATE_TTL_SECONDS,
    })


@signed_app_view("token_exchanges", "WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT")
def token_exchanges(request):
    app = request.signed_app
    tenant = request.signed_tenant
    try:
        body = _parse_json_body(request.raw_body)
    except ValueError as exc:
        return _error_response(ErrorCode.PARAM_INVALID, str(exc), status=400)

    for field in ("code", "state", "redirect_uri"):
        if field not in body or body.get(field) is None:
            return _error_response(ErrorCode.PARAM_MISSING, "缺少必要参数: {}".format(field), status=400)
        if not isinstance(body.get(field), str) or not body.get(field).strip():
            return _error_response(ErrorCode.PARAM_INVALID, "参数格式错误: {}".format(field), status=400)

    code = body["code"]
    state = body["state"]
    redirect_uri = body["redirect_uri"]
    if not validate_redirect_uri_format(redirect_uri):
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址必须是合法的 HTTPS 地址", status=400)

    try:
        if not app_config_complete(app):
            write_login_failure_audit(tenant, app, "wechat_not_configured", SELF_HOSTED_QR_MODE)
            return _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
        if not policy_valid(app):
            return _error_response(ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT, status=400)
    except SecretDecryptionError:
        logger.error("自托管企业微信授权码核验配置解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", SELF_HOSTED_QR_MODE)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if redirect_uri not in (app.callback_urls or []):
        return _error_response(ErrorCode.PARAM_INVALID, "回调地址不在白名单内", status=400)

    if not consume_state_bound(
        state, app.app_key, redirect_uri=redirect_uri, mode=SELF_HOSTED_QR_MODE
    ):
        write_login_failure_audit(tenant, app, "state_invalid", SELF_HOSTED_QR_MODE)
        return _error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    try:
        identity, access_token = get_identity_with_retry(app, code)
        result = complete_wechat_work_login(
            app, tenant, identity, None, access_token, "", SELF_HOSTED_QR_MODE
        )
    except WeChatWorkLoginError as exc:
        write_login_failure_audit(tenant, app, _failure_reason(exc.code), SELF_HOSTED_QR_MODE)
        return _error_response(exc.code, exc.message, status=exc.http_status)
    except WeChatWorkAPIException as exc:
        write_login_failure_audit(tenant, app, _failure_reason(exc.code), SELF_HOSTED_QR_MODE)
        return _error_response(exc.code, exc.message, status=exc.http_status)
    except SecretDecryptionError:
        logger.error("自托管企业微信授权码核验密钥解密失败: app_id=%s", app.id)
        write_login_failure_audit(tenant, app, "internal_error", SELF_HOSTED_QR_MODE)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    except Exception as exc:
        logger.error(
            "自托管企业微信授权码核验异常: app_id=%s, exception=%s",
            app.id, type(exc).__name__,
        )
        write_login_failure_audit(tenant, app, "internal_error", SELF_HOSTED_QR_MODE)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    return _success_response(result)
