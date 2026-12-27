import time

from django.conf import settings
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from common.response import api_response
from common.errors import ErrorCode
from common.utils import decode_access_token
from common.token_security import (
    CacheUnavailableError,
    is_token_revoked,
)
from apps.accounts.models import Tenant, User


PUBLIC_PATHS = [
    "/api/v1/auth/login",
    "/api/v1/auth/sms/send",
    "/api/v1/auth/sms/verify",
    "/api/v1/auth/sms/login",
    "/api/v1/auth/social/login",
    "/api/v1/auth/wechat/login",
    "/api/v1/auth/token/refresh",
    "/api/v1/auth/wechat_work/authorize",
    "/api/v1/auth/wechat_work/callback",
]


# 临时身份 Token 可访问的接口白名单（method + 去尾斜杠 path）
TRANSIENT_WHITELIST = {
    ("GET", "/api/v1/auth/me"),
    ("GET", "/api/v1/auth/me/profile"),
    ("POST", "/api/v1/auth/token/refresh"),
    ("POST", "/api/v1/auth/logout"),
}


# 强制改密状态下仍可访问的路径（改密闭环白名单）
PASSWORD_CHANGE_ALLOWED_PATHS = (
    "/api/v1/auth/me",
    "/api/v1/auth/me/password",
    "/api/v1/auth/me/password/entry",
    "/api/v1/auth/logout",
    "/api/v1/auth/token/refresh",
)


# 应用强制绑定企业微信时仍可访问的路径（绑定闭环白名单）
WECHAT_WORK_FORCE_BIND_ALLOWED_PATHS = (
    "/api/v1/auth/me",
    "/api/v1/auth/logout",
    "/api/v1/auth/token/refresh",
)
WECHAT_WORK_FORCE_BIND_ALLOWED_PREFIXES = (
    "/api/v1/auth/me/social-accounts",
    "/api/v1/auth/wechat_work/",
)


def _force_bind_path_allowed(path):
    normalized = path.rstrip("/") or "/"
    if normalized in WECHAT_WORK_FORCE_BIND_ALLOWED_PATHS:
        return True
    return any(
        normalized.startswith(prefix)
        for prefix in WECHAT_WORK_FORCE_BIND_ALLOWED_PREFIXES
    )


class TokenAuthenticationMiddleware(MiddlewareMixin):
    def process_request(self, request):
        if request.path.startswith("/admin/"):
            return None
        if request.path.startswith("/admin-panel/"):
            return None
        if request.path.startswith("/static/"):
            return None
        if request.path == "/favicon.ico":
            return None
        if request.method == "OPTIONS":
            return None
        # 自助凭证码：公开 API 与扫码页面/短链（无登录态，码即凭证）
        if request.path.startswith("/api/v1/public/"):
            return None
        if request.path.startswith("/invite/") or request.path.startswith("/profile-completion/"):
            return None
        if request.path.startswith("/wecom-bind/"):
            return None
        if request.path.startswith("/wecom-login/"):
            return None
        if request.path.rstrip("/") == "/password-change":
            return None
        # 平台开放注册公开页面（无需登录）
        if request.path.rstrip("/") in ("/signup", "/terms", "/privacy"):
            return None
        if request.path.startswith("/appearance-preview/"):
            return None
        if request.path.startswith("/s/"):
            return None
        for p in PUBLIC_PATHS:
            if request.path == p or request.path == p + "/":
                return None
        if request.path.startswith("/api/v1/open/"):
            return None
        # UAIS 托管绑定页：票据 + 绑定会话 Cookie 鉴权，不依赖用户 Token
        if request.path == "/wework/bind" or request.path.startswith("/wework/bind/"):
            return None
        # 自托管企业微信接口使用应用服务端签名鉴权，不依赖用户 Token，也不加入 PUBLIC_PATHS
        if request.path.startswith("/api/v1/wework/"):
            return None
        if request.path.startswith("/api/v1/superadmin/"):
            return None
        if request.path.startswith("/api/v1/admin/"):
            return None
        if request.path.startswith("/oauth/"):
            return None

        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return JsonResponse(
                api_response(ErrorCode.TOKEN_INVALID, message="缺少 Token"),
                status=401,
            )

        token = auth_header[7:]
        payload = decode_access_token(token)
        if payload is None:
            return JsonResponse(api_response(ErrorCode.TOKEN_EXPIRED), status=401)

        token_error = self._validate_token_type_and_claims(payload)
        if token_error:
            return token_error

        try:
            if self._is_revoked(payload):
                return JsonResponse(
                    api_response(ErrorCode.TOKEN_INVALID, message="Token 已失效"),
                    status=401,
                )
        except CacheUnavailableError:
            return JsonResponse(api_response(ErrorCode.INTERNAL_ERROR), status=503)

        request.token_payload = payload
        request.token_sid = payload.get("sid")
        request.token_jti = payload.get("jti")

        # 临时身份 Token（未落库用户）：必须在任何 User 查询之前分流
        if payload.get("transient") is True:
            return self._handle_transient(request, payload)

        # URL 应用上下文与用户 Token 应用归属必须一致
        app_error = self._validate_url_app_binding(request, payload)
        if app_error:
            return app_error

        app = None
        try:
            user = User.objects.get(id=payload["user_id"], status=1)
            if payload.get("tenant_id") and user.tenant_id != payload.get("tenant_id"):
                return JsonResponse(
                    api_response(ErrorCode.TOKEN_INVALID, message="Token 租户不匹配"),
                    status=401,
                )
            if not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
                return JsonResponse(
                    api_response(ErrorCode.TENANT_DISABLED, message="租户已停用"),
                    status=403,
                )
            if payload.get("app_id"):
                from apps.applications.models import Application
                from apps.users.access import evaluate_app_access

                app = Application.objects.filter(
                    id=payload["app_id"], status=True
                ).first()
                if app is None:
                    return JsonResponse(
                        api_response(ErrorCode.APP_KEY_INVALID, message="应用不存在或已停用"),
                        status=403,
                    )
                if payload.get("tenant_id") and app.tenant_id != payload.get("tenant_id"):
                    return JsonResponse(
                        api_response(ErrorCode.TOKEN_INVALID, message="Token 租户不匹配"),
                        status=401,
                    )
                allowed, _reason, _group_id = evaluate_app_access(user, app)
                if not allowed:
                    return JsonResponse(
                        api_response(ErrorCode.USER_ACCESS_DENIED), status=403
                    )
        except User.DoesNotExist:
            return JsonResponse(
                api_response(ErrorCode.USER_NOT_FOUND), status=401
            )
        except KeyError:
            return JsonResponse(api_response(ErrorCode.TOKEN_INVALID), status=401)
        except (ValueError, TypeError):
            return JsonResponse(api_response(ErrorCode.TOKEN_INVALID), status=401)

        request.user = user
        request.user_id = user.id
        request.tenant_id = user.tenant_id
        request.app_id = payload.get("app_id")

        # 强制改密全量拦截：密码被管理员重置后，仅放行改密闭环白名单路径
        # 以数据库实时值为准，改密成功清除标志后立即放行
        if getattr(user, "must_change_password", False):
            if request.path.rstrip("/") not in PASSWORD_CHANGE_ALLOWED_PATHS:
                return JsonResponse(
                    api_response(ErrorCode.PASSWORD_CHANGE_REQUIRED),
                    status=403,
                )

        # 应用强制绑定企业微信：未绑定当前应用 CorpID 时仅放行绑定闭环白名单路径
        if app is not None:
            from apps.accounts.wechat_work_service import (
                is_wechat_work_force_bind_required,
            )

            if is_wechat_work_force_bind_required(app, user.tenant_id, user.id):
                if not _force_bind_path_allowed(request.path):
                    return JsonResponse(
                        api_response(
                            ErrorCode.WECHAT_WORK_BINDING_REQUIRED,
                            message="当前应用要求绑定企业微信后才能继续访问",
                            data={"wechat_work_bind_required": True},
                        ),
                        status=403,
                    )
        return None

    def _validate_token_type_and_claims(self, payload):
        token_type = payload.get("token_type")
        if not token_type:
            # 旧 Token 无 token_type：仅在显式宽限窗口内允许
            grace = int(getattr(settings, "TOKEN_LEGACY_GRACE_SECONDS", 0) or 0)
            issued_at = payload.get("iat")
            if grace <= 0 or not issued_at:
                return JsonResponse(
                    api_response(ErrorCode.TOKEN_INVALID, message="Token 类型无效"),
                    status=401,
                )
            try:
                if int(time.time()) - int(issued_at) > grace:
                    return JsonResponse(
                        api_response(ErrorCode.TOKEN_INVALID, message="Token 版本已失效"),
                        status=401,
                    )
            except (TypeError, ValueError):
                return JsonResponse(api_response(ErrorCode.TOKEN_INVALID), status=401)
            return None
        if token_type != "access":
            return JsonResponse(
                api_response(ErrorCode.TOKEN_INVALID, message="Token 类型无效"),
                status=401,
            )
        if not payload.get("jti"):
            return JsonResponse(api_response(ErrorCode.TOKEN_INVALID), status=401)
        return None

    def _is_revoked(self, payload):
        if not payload.get("token_type"):
            return False
        return is_token_revoked(jti=payload.get("jti"), sid=payload.get("sid"))

    def _validate_url_app_binding(self, request, payload):
        url_app = getattr(request, "app", None)
        if url_app is None:
            return None
        payload_app_id = payload.get("app_id")
        payload_tenant_id = payload.get("tenant_id")
        if not payload_app_id:
            return JsonResponse(
                api_response(ErrorCode.TOKEN_INVALID, message="Token 缺少应用归属"),
                status=401,
            )
        if str(payload_app_id) != str(url_app.id) or (
            payload_tenant_id and payload_tenant_id != url_app.tenant_id
        ):
            return JsonResponse(
                api_response(ErrorCode.USER_ACCESS_DENIED, message="Token 与应用不匹配"),
                status=403,
            )
        return None

    def _handle_transient(self, request, payload):
        from apps.accounts.models import Tenant
        from apps.applications.models import Application

        # (1) 载荷完整性校验与冲突声明拒绝
        if any(payload.get(k) in (None, "") for k in ("tenant_id", "app_id", "provider", "open_id")):
            return JsonResponse(api_response(ErrorCode.TOKEN_INVALID), status=401)
        if payload.get("is_superadmin") or payload.get("is_staff"):
            return JsonResponse(api_response(ErrorCode.TOKEN_INVALID), status=401)

        # (2) 租户校验
        tenant = Tenant.objects.filter(id=payload["tenant_id"], status=True).first()
        if tenant is None:
            return JsonResponse(api_response(ErrorCode.TENANT_DISABLED), status=403)

        # (3) 应用校验（存在、同租户、启用）
        app = Application.objects.filter(id=payload["app_id"]).first()
        if app is None or app.tenant_id != tenant.id:
            return JsonResponse(api_response(ErrorCode.APP_KEY_INVALID), status=403)
        if not app.status:
            return JsonResponse(api_response(ErrorCode.APP_DISABLED), status=403)

        # (3.1) URL 应用上下文与临时 Token 应用归属必须一致
        app_error = self._validate_url_app_binding(request, payload)
        if app_error:
            return app_error

        # (4) 准入策略实时校验
        if app.unpersisted_user_policy != "pass_without_persist" or \
                "external" not in (app.default_access_user_types or []):
            return JsonResponse(api_response(ErrorCode.USER_ACCESS_DENIED), status=403)

        # (5) 跳过 DB User 查询、evaluate_app_access、must_change_password
        request.user = None
        request.user_id = None
        request.tenant_id = payload["tenant_id"]
        request.app_id = payload["app_id"]
        request.is_transient = True
        request.transient_claims = payload

        # (6) method + path 白名单（默认拒绝）
        path = request.path.rstrip("/") or "/"
        if (request.method.upper(), path) not in TRANSIENT_WHITELIST:
            return JsonResponse(api_response(ErrorCode.TRANSIENT_USER_UNSUPPORTED), status=403)

        return None
