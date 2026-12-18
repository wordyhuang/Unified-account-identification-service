import logging
import secrets

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone

from apps.applications.models import Application
from common.errors import ErrorCode, ERROR_MESSAGES
from common.response import api_response
from common.utils import create_access_token, generate_refresh_token, new_session_id
from .models import SocialAccount, Tenant, User, WeChatWorkAuthState
from .wechat_work_utils import (
    WeChatWorkAPIException,
    build_authorize_url,
    consume_state,
    get_user_detail,
    get_user_identity,
    get_wechat_work_token,
    issue_state,
    redirect_with_error,
    redirect_with_tokens,
)

logger = logging.getLogger(__name__)

ALLOWED_MODES = ("oauth", "qr")
ALLOWED_SCOPES = ("snsapi_base", "snsapi_privateinfo")
PASS_WITHOUT_PERSIST_HINT = "开启登录放行不落库前请先开放外部用户"


def _error_response(code, message=None, status=400):
    return JsonResponse(api_response(code, message=message), status=status)


def _app_config_complete(app):
    return bool(
        (app.wechat_work_corpid or "").strip()
        and (app.wechat_work_agentid or "").strip()
        and (app.wechat_work_secret or "").strip()
    )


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

    if not _app_config_complete(app):
        return _error_response(
            ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员", status=400
        )

    if redirect_uri not in (app.callback_urls or []):
        return _error_response(ErrorCode.PARAM_INVALID, status=400)

    if app.unpersisted_user_policy == "pass_without_persist" and \
            "external" not in (app.default_access_user_types or []):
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


def _unique_username_in_tenant(tenant_id, base_username):
    max_length = 64
    if len(base_username) <= max_length and \
            not User.objects.filter(tenant_id=tenant_id, username=base_username).exists():
        return base_username
    while True:
        suffix = "_" + secrets.token_hex(2)
        candidate = base_username[: max_length - len(suffix)] + suffix
        if not User.objects.filter(tenant_id=tenant_id, username=candidate).exists():
            return candidate


def _get_identity_with_retry(app, code):
    access_token = get_wechat_work_token(
        app.id, app.wechat_work_corpid, app.wechat_work_secret
    )
    try:
        identity = get_user_identity(access_token, code)
    except WeChatWorkAPIException as exc:
        if exc.errcode in (40001, 42001):
            cache.delete(f"wechat_work:access_token:{app.id}")
            access_token = get_wechat_work_token(
                app.id, app.wechat_work_corpid, app.wechat_work_secret
            )
            identity = get_user_identity(access_token, code)
        else:
            raise
    return identity, access_token


def _build_social_extra(corpid, identity, identity_type, scope):
    return {
        "corpid": corpid,
        "userid": identity.get("userid") or "",
        "openid": identity.get("openid") or "",
        "identity_type": identity_type,
        "scope": scope or "snsapi_base",
    }


def _find_existing_user(tenant, corpid, identity, identity_type, identity_value,
                        scope, mobile):
    social_open_id = f"{corpid}:{identity_value}"
    social = SocialAccount.objects.filter(
        provider="wechat_work",
        open_id=social_open_id,
        user__tenant_id=tenant.id,
    ).select_related("user").first()
    if social:
        return social.user

    if mobile:
        user = User.objects.filter(tenant_id=tenant.id, phone=mobile, status=1).first()
        if user:
            try:
                with transaction.atomic():
                    SocialAccount.objects.get_or_create(
                        provider="wechat_work",
                        open_id=social_open_id,
                        defaults={
                            "user": user,
                            "extra_data": _build_social_extra(
                                corpid, identity, identity_type, scope
                            ),
                        },
                    )
            except IntegrityError:
                logger.warning("企业微信 SocialAccount 已存在（其他租户），跳过创建: %s", social_open_id)
            return user
    return None


def _create_local_user(tenant, corpid, identity, identity_type, identity_value,
                       detail, scope, mobile):
    social_open_id = f"{corpid}:{identity_value}"
    username = _unique_username_in_tenant(
        tenant.id, f"wechat_work_{corpid}_{identity_value}"
    )
    user = User.objects.create(
        tenant_id=tenant.id,
        username=username,
        nickname=detail.get("name") or "企业微信用户",
        avatar=detail.get("avatar") or "",
        department=detail.get("department_name") or "",
        email=detail.get("email") or None,
        phone=mobile,
        user_type="internal" if identity_type == "internal" else "external",
    )
    try:
        with transaction.atomic():
            SocialAccount.objects.create(
                user=user,
                provider="wechat_work",
                open_id=social_open_id,
                extra_data=_build_social_extra(corpid, identity, identity_type, scope),
            )
    except IntegrityError:
        logger.warning("企业微信 SocialAccount 已存在（其他租户），跳过创建: %s", social_open_id)
    return user


def _write_login_audit(tenant, user, identity_type, persisted):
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
            },
        )
    except Exception as exc:
        logger.warning("写入企业微信登录审计日志失败: %s", exc)


def _handle_callback(request, state_record):
    app = Application.objects.filter(app_key=state_record.app_key).first()
    if app is None:
        raise _CallbackError(ErrorCode.APP_KEY_INVALID)
    if not app.status:
        raise _CallbackError(ErrorCode.APP_DISABLED)
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        raise _CallbackError(ErrorCode.TENANT_DISABLED)
    if not _app_config_complete(app):
        raise _CallbackError(
            ErrorCode.WECHAT_NOT_CONFIGURED, "企业微信应用未配置，请联系管理员"
        )
    if app.unpersisted_user_policy == "pass_without_persist" and \
            "external" not in (app.default_access_user_types or []):
        raise _CallbackError(ErrorCode.PARAM_INVALID, PASS_WITHOUT_PERSIST_HINT)

    if request.GET.get("error"):
        message = request.GET.get("error_description") or "用户已拒绝授权"
        raise _CallbackError(ErrorCode.PARAM_INVALID, message)
    code = request.GET.get("code")
    if not code:
        raise _CallbackError(ErrorCode.PARAM_INVALID, "缺少授权码")

    corpid = app.wechat_work_corpid
    identity, access_token = _get_identity_with_retry(app, code)
    userid = identity.get("userid")
    openid = identity.get("openid")
    if userid:
        identity_type = "internal"
        identity_value = userid
    elif openid:
        identity_type = "external"
        identity_value = openid
    else:
        raise WeChatWorkAPIException(
            ErrorCode.WECHAT_API_ERROR, "企业微信API调用失败", http_status=502
        )

    detail = {}
    mobile = None
    if identity_type == "internal":
        detail = get_user_detail(access_token, userid, identity.get("user_ticket"))
        if detail:
            mobile = detail.get("mobile") or None

    user = _find_existing_user(
        tenant, corpid, identity, identity_type, identity_value,
        state_record.scope, mobile,
    )
    if user is None:
        if app.unpersisted_user_policy == "pass_without_persist":
            return _handle_transient_login(
                state_record, app, tenant, identity_type, identity_value,
                detail, mobile
            )
        user = _create_local_user(
            tenant, corpid, identity, identity_type, identity_value,
            detail, state_record.scope, mobile,
        )

    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at"])

    claims = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "user_type": user.user_type,
        "app_id": app.id,
        "app_key": app.app_key,
        "provider": "wechat_work",
        "login_mode": "oauth",
        "sid": new_session_id(),
    }
    access_token_jwt = create_access_token(claims)
    refresh_token_jwt = generate_refresh_token(claims)
    _write_login_audit(tenant, user, identity_type, True)
    return redirect_with_tokens(
        state_record, access_token_jwt, refresh_token_jwt, True
    )


class _CallbackError(Exception):
    def __init__(self, code, message=None):
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "unknown")
        super().__init__(self.message)


def _handle_transient_login(state_record, app, tenant, identity_type, identity_value,
                            detail, mobile):
    claims = {
        "user_id": None,
        "transient": True,
        "tenant_id": tenant.id,
        "app_id": app.id,
        "app_key": app.app_key,
        "provider": "wechat_work",
        "login_mode": "qr",
        "sid": new_session_id(),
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
    refresh_token_jwt = generate_refresh_token(claims)
    _write_login_audit(tenant, None, identity_type, False)
    return redirect_with_tokens(
        state_record, access_token_jwt, refresh_token_jwt, False
    )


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
        return redirect_with_error(state_record, exc.code, exc.message)
    except WeChatWorkAPIException as exc:
        return redirect_with_error(state_record, exc.code, exc.message)
    except Exception as exc:
        logger.exception("企业微信登录回调处理异常: %s", exc)
        return redirect_with_error(
            state_record, ErrorCode.INTERNAL_ERROR,
            ERROR_MESSAGES.get(ErrorCode.INTERNAL_ERROR, "服务内部错误"),
        )
