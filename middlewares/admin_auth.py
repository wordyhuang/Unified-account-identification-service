from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from common.response import api_response
from common.errors import ErrorCode
from common.utils import decode_access_token
from common.token_security import CacheUnavailableError, is_token_revoked
from apps.accounts.models import Tenant, User


class AdminAuthenticationMiddleware(MiddlewareMixin):
    ADMIN_API_PREFIX = "/api/v1/admin/"
    SUPERADMIN_API_PREFIX = "/api/v1/superadmin/"
    ADMIN_PAGE_PREFIX = "/admin-panel/"

    # 管理端不需要 token 认证的公开路径（如登录）
    PUBLIC_ADMIN_PATHS = {
        "/api/v1/admin/login",
    }

    # 强制改密状态下仍可访问的管理端接口（仅放行发起改密入口）
    PASSWORD_CHANGE_ALLOWED_PATHS = (
        "/api/v1/admin/me/password/entry",
    )

    def process_request(self, request):
        path = request.path
        is_admin_api = path.startswith(self.ADMIN_API_PREFIX)
        is_superadmin_api = path.startswith(self.SUPERADMIN_API_PREFIX)
        is_page = path.startswith(self.ADMIN_PAGE_PREFIX)
        is_api = is_admin_api or is_superadmin_api

        if not is_api and not is_page:
            return None
        if request.method == "OPTIONS":
            return None
        if is_page and path == self.ADMIN_PAGE_PREFIX.rstrip("/"):
            return None
        # 管理端公开路径跳过 token 校验（登录等）
        if is_admin_api and path.rstrip("/") in self.PUBLIC_ADMIN_PATHS:
            return None

        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            if is_page:
                return None
            return JsonResponse(
                api_response(ErrorCode.TOKEN_INVALID, message="缺少 Token"),
                status=401,
            )

        token = auth_header[7:]
        payload = decode_access_token(token)
        if payload is None:
            if is_page:
                return None
            return JsonResponse(api_response(ErrorCode.TOKEN_EXPIRED), status=401)

        if is_api:
            if payload.get("token_type") != "access" or not payload.get("jti"):
                return JsonResponse(
                    api_response(ErrorCode.TOKEN_INVALID, message="Token 类型无效"),
                    status=401,
                )
            try:
                if is_token_revoked(jti=payload.get("jti"), sid=payload.get("sid")):
                    return JsonResponse(
                        api_response(ErrorCode.TOKEN_INVALID, message="Token 已失效"),
                        status=401,
                    )
            except CacheUnavailableError:
                return JsonResponse(api_response(ErrorCode.INTERNAL_ERROR), status=503)

        if payload.get("is_superadmin"):
            request.is_superadmin = True
            request.superadmin_username = payload.get("username")
            is_impersonated = payload.get("impersonated")
            
            if is_impersonated:
                if is_superadmin_api and not path.startswith("/api/v1/superadmin/impersonate/exit"):
                    return JsonResponse(
                        api_response(ErrorCode.PERMISSION_DENIED, message="模拟模式下禁止访问超级管理员API"),
                        status=403,
                    )
                impersonated_tenant_id = payload.get("tenant_id")
                if impersonated_tenant_id and not Tenant.objects.filter(
                    id=impersonated_tenant_id, status=True
                ).exists():
                    if is_page:
                        return None
                    return JsonResponse(api_response(ErrorCode.TENANT_DISABLED), status=403)
                request.tenant_id = impersonated_tenant_id
                class _ImpersonatedUser:
                    username = payload.get("username", "superadmin")
                    id = None
                    is_authenticated = True
                request.user = _ImpersonatedUser()
                request.user_id = None
            else:
                request.tenant_id = None
                request.user = None
                request.user_id = None
                # 超管未模拟租户时没有租户上下文，直接拒绝租户级接口，避免空列表或写入 500
                if is_admin_api:
                    return JsonResponse(
                        api_response(
                            ErrorCode.PERMISSION_DENIED,
                            message="超级管理员请先在租户管理中模拟一个租户后再操作",
                        ),
                        status=403,
                    )
            return None

        user_id = payload.get("user_id")
        if not user_id:
            if is_page:
                return None
            return JsonResponse(api_response(ErrorCode.TOKEN_INVALID, message="Token 类型无效"), status=401)

        try:
            user = User.objects.get(id=user_id, status=1)
        except (User.DoesNotExist, ValueError, TypeError):
            if is_page:
                return None
            return JsonResponse(api_response(ErrorCode.USER_NOT_FOUND), status=401)

        if not Tenant.objects.filter(id=user.tenant_id, status=True).exists():
            if is_page:
                return None
            return JsonResponse(api_response(ErrorCode.TENANT_DISABLED), status=403)

        if is_superadmin_api:
            return JsonResponse(
                api_response(ErrorCode.PERMISSION_DENIED, message="仅超级管理员可访问"),
                status=403,
            )

        if is_admin_api and not user.is_superuser and not user.is_staff:
            return JsonResponse(
                api_response(ErrorCode.PERMISSION_DENIED, message="仅管理员可访问"),
                status=403,
            )

        # 强制改密拦截：管理员重置密码后，除发起改密入口外管理端接口一律拒绝
        # 页面请求不在此拦截，由前端守卫统一跳转改密页
        if is_admin_api and getattr(user, "must_change_password", False):
            if path.rstrip("/") not in self.PASSWORD_CHANGE_ALLOWED_PATHS:
                return JsonResponse(
                    api_response(ErrorCode.PASSWORD_CHANGE_REQUIRED),
                    status=403,
                )

        request.is_superadmin = False
        request.user = user
        request.user_id = user.id
        request.tenant_id = user.tenant_id
        return None
