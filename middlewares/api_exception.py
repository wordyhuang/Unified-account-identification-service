import logging

from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.utils.deprecation import MiddlewareMixin

from common.errors import BusinessError, ErrorCode
from common.response import api_response, is_api_path
from common.token_security import CacheUnavailableError

logger = logging.getLogger(__name__)


class ApiExceptionMiddleware(MiddlewareMixin):
    """兜底处理非 DRF 视图未捕获异常，确保 API 端点返回带错误码的 JSON"""

    def process_exception(self, request, exception):
        if not is_api_path(request.path):
            return None
        if isinstance(exception, BusinessError):
            status_code = 403 if exception.code == ErrorCode.QUOTA_EXCEEDED else 400
            return JsonResponse(
                api_response(exception.code, exception.data or None, exception.message),
                status=status_code,
            )
        if isinstance(exception, Http404):
            return JsonResponse(
                api_response(ErrorCode.PARAM_INVALID, message="资源不存在"), status=404
            )
        if isinstance(exception, PermissionDenied):
            return JsonResponse(api_response(ErrorCode.PERMISSION_DENIED), status=403)
        if isinstance(exception, CacheUnavailableError):
            logger.error("安全缓存不可用: %s %s", request.method, request.path)
            return JsonResponse(
                api_response(
                    ErrorCode.INTERNAL_ERROR,
                    message="安全缓存服务不可用，请检查 .env 中的 REDIS_URL 或 ALLOW_LOCAL_SECURITY_CACHE 配置",
                ),
                status=503,
            )
        logger.error(
            "API 未处理异常: %s %s",
            request.method,
            request.path,
            exc_info=(type(exception), exception, exception.__traceback__),
        )
        return JsonResponse(api_response(ErrorCode.INTERNAL_ERROR), status=500)
