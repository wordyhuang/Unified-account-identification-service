from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from common.response import api_response
from common.errors import ErrorCode
from common.utils import decode_access_token
from apps.accounts.models import User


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
        if request.path.rstrip("/") == "/password-change":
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

        # 临时身份 Token（未落库用户）：必须在任何 User 查询之前分流
        if payload.get("transient") is True:
            return self._handle_transient(request, payload)

        try:
            user = User.objects.get(id=payload["user_id"], status=1)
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
                allowed, _reason, _group_id = evaluate_app_access(user, app)
                if not allowed:
                    return JsonResponse(
                        api_response(ErrorCode.USER_ACCESS_DENIED), status=403
                    )
        except User.DoesNotExist:
            return JsonResponse(
                api_response(ErrorCode.USER_NOT_FOUND), status=401
            )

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
