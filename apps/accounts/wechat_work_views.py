import logging

from django.conf import settings
from django.http import JsonResponse

from apps.applications.models import Application
from common.errors import ErrorCode, ERROR_MESSAGES
from common.field_crypto import SecretDecryptionError
from common.response import api_response
from .models import Tenant
from .wechat_work_service import (
    ALLOWED_MODES,
    ALLOWED_SCOPES,
    PASS_WITHOUT_PERSIST_HINT,
    WeChatWorkLoginError,
    app_config_complete,
    complete_wechat_work_login,
    get_identity_with_retry,
    policy_valid,
    write_login_failure_audit,
)
from .wechat_work_utils import (
    WeChatWorkAPIException,
    build_authorize_url,
    consume_state,
    issue_state,
    redirect_with_error,
    redirect_with_tokens,
)

logger = logging.getLogger(__name__)


def _error_response(code, message=None, status=400):
    return JsonResponse(api_response(code, message=message), status=status)


def authorize(request):
    app_key = request.GET.get("app_key")
    redirect_uri = request.GET.get("redirect_uri")
    if not app_key or not redirect_uri:
        return _error_response(ErrorCode.PARAM_MISSING, status=400)

    app = Application.objects.filter(app_key=app_key).first()
    if app is None:
        return _error_response(ErrorCode.APP_KEY_INVALID, status=401)
    if not app.status:
        return _error_response(ErrorCode.APP_DISABLED, status=403)

    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        return _error_response(ErrorCode.TENANT_DISABLED, status=403)
    if not app.wechat_work_login_enabled:
        return _error_response(ErrorCode.WECHAT_WORK_LOGIN_DISABLED, status=403)

    try:
        if not app_config_complete(app):
            return _error_response(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
            )
    except SecretDecryptionError:
        logger.error("企业微信应用密钥解密失败: app_id=%s", app.id)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    if redirect_uri not in (app.callback_urls or []):
        return _error_response(ErrorCode.PARAM_INVALID, status=400)

    if not policy_valid(app):
        return _error_response(
            ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT, status=400
        )

    mode = request.GET.get("mode") or "oauth"
    if mode not in ALLOWED_MODES:
        return _error_response(ErrorCode.PARAM_INVALID, status=400)

    scope = ""
    if mode == "oauth":
        scope = request.GET.get("scope") or "snsapi_base"
        if scope not in ALLOWED_SCOPES:
            return _error_response(ErrorCode.PARAM_INVALID, status=400)

    client_state = request.GET.get("state")
    if client_state is not None and len(client_state) > 256:
        return _error_response(ErrorCode.PARAM_INVALID, status=400)

    callback_url = getattr(settings, "WECHAT_WORK_CALLBACK_URL", "") or \
        request.build_absolute_uri("/api/v1/auth/wechat_work/callback")

    state_record = issue_state(
        app_key=app.app_key,
        redirect_uri=redirect_uri,
        scope=scope,
        mode=mode,
        client_state=client_state,
    )
    authorize_url = build_authorize_url(
        mode=mode,
        corpid=app.wechat_work_corpid,
        agentid=app.wechat_work_agentid,
        callback_url=callback_url,
        scope=scope,
        state=state_record.state,
    )
    return JsonResponse(api_response(
        ErrorCode.SUCCESS,
        {"mode": mode, "authorize_url": authorize_url, "expires_in": 600},
    ))


def _handle_callback(request, state_record):
    app = Application.objects.filter(app_key=state_record.app_key).first()
    if app is None:
        raise _CallbackError(ErrorCode.APP_KEY_INVALID)
    if not app.status:
        raise _CallbackError(ErrorCode.APP_DISABLED)
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        raise _CallbackError(ErrorCode.TENANT_DISABLED)
    if not app.wechat_work_login_enabled:
        raise _CallbackError(ErrorCode.WECHAT_WORK_LOGIN_DISABLED)
    try:
        if not app_config_complete(app):
            raise _CallbackError(
                ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员"
            )
    except SecretDecryptionError:
        write_login_failure_audit(
            tenant, app, "internal_error", state_record.mode
        )
        raise _CallbackError(ErrorCode.INTERNAL_ERROR)
    if not policy_valid(app):
        raise _CallbackError(ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT)

    if request.GET.get("error"):
        message = request.GET.get("error_description") or "用户已拒绝授权"
        raise _CallbackError(ErrorCode.PARAM_INVALID, message)
    code = request.GET.get("code")
    if not code:
        raise _CallbackError(ErrorCode.PARAM_INVALID, "缺少授权码")

    try:
        identity, access_token = get_identity_with_retry(app, code)
    except WeChatWorkAPIException as exc:
        write_login_failure_audit(
            tenant, app, _failure_reason(exc.code), state_record.mode
        )
        raise _CallbackError(exc.code, exc.message, detail=exc.detail_data())
    except SecretDecryptionError:
        write_login_failure_audit(tenant, app, "internal_error", state_record.mode)
        raise _CallbackError(ErrorCode.INTERNAL_ERROR)

    try:
        result = complete_wechat_work_login(
            app, tenant, identity, None, access_token,
            state_record.scope, state_record.mode,
        )
    except WeChatWorkLoginError as exc:
        write_login_failure_audit(
            tenant, app, _failure_reason(exc.code), state_record.mode
        )
        raise _CallbackError(exc.code, exc.message)
    except WeChatWorkAPIException as exc:
        write_login_failure_audit(
            tenant, app, _failure_reason(exc.code), state_record.mode
        )
        raise _CallbackError(exc.code, exc.message, detail=exc.detail_data())

    return redirect_with_tokens(
        state_record, result["access_token"], result["refresh_token"], result["persisted"],
        created_new_user=result.get("created_new_user", False),
        mismatched_fields=result.get("mismatched_fields"),
        must_change_password=result.get("must_change_password", False),
    )


class _CallbackError(Exception):
    def __init__(self, code, message=None, detail=None):
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "unknown")
        self.detail = detail or {}
        super().__init__(self.message)


def _failure_reason(code):
    return {
        ErrorCode.WECHAT_WORK_BINDING_REQUIRED: "binding_required",
        ErrorCode.WECHAT_WORK_AUTH_EXPIRED: "wechat_auth_expired",
        ErrorCode.WECHAT_API_ERROR: "wechat_api_error",
        ErrorCode.WECHAT_NOT_CONFIGURED: "wechat_not_configured",
        ErrorCode.INTERNAL_ERROR: "internal_error",
    }.get(code, str(code))


def callback(request):
    state_value = request.GET.get("state")
    state_record = consume_state(state_value)
    if state_record is None:
        return _error_response(
            ErrorCode.PARAM_INVALID, "state 无效或已过期", status=400
        )

    try:
        return _handle_callback(request, state_record)
    except _CallbackError as exc:
        return redirect_with_error(
            state_record, exc.code, exc.message, detail=exc.detail
        )
    except WeChatWorkAPIException as exc:
        return redirect_with_error(
            state_record, exc.code, exc.message, detail=exc.detail_data()
        )
    except Exception as exc:
        logger.error("企业微信登录回调处理异常: %s", type(exc).__name__)
        return redirect_with_error(
            state_record, ErrorCode.INTERNAL_ERROR,
            ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误"),
        )
