import logging
import uuid
from rest_framework.views import exception_handler as drf_exception_handler
from rest_framework.response import Response
from rest_framework.exceptions import ParseError
from rest_framework.status import HTTP_400_BAD_REQUEST
from common.errors import BusinessError, ErrorCode, ERROR_MESSAGES
from common.field_crypto import SecretDecryptionError
from common.token_security import CacheUnavailableError

logger = logging.getLogger(__name__)


def is_api_path(path):
    """判断请求路径是否为 JSON API 端点（错误响应必须携带错误码）"""
    normalized = (path or "").rstrip("/")
    return (
        normalized == "/api"
        or normalized.startswith("/api/")
        or normalized == "/oauth/token"
        or normalized.startswith("/wework/bind/sms")
    )


def api_response(code=ErrorCode.SUCCESS, data=None, message=None):
    if message is None:
        message = ERROR_MESSAGES.get(code, "unknown")
    body = {
        "code": code,
        "message": message,
        "data": data if data is not None else {},
    }
    if code < 0 and "request_id" not in body.get("data", {}):
        if isinstance(body["data"], dict):
            body["data"]["request_id"] = f"req-{uuid.uuid4().hex[:16]}"
    return body


def success(data=None, message=None):
    return api_response(ErrorCode.SUCCESS, data, message)


def error(code, message=None, data=None):
    return api_response(code, data, message)


def apply_no_store(response):
    """Token/密钥等敏感响应禁止浏览器与代理缓存"""
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    return response


def _extract_error_message(detail):
    """从 DRF 错误详情中提取可读的错误消息"""
    if isinstance(detail, dict):
        msgs = []
        for field, errors in detail.items():
            if isinstance(errors, list):
                for e in errors:
                    msgs.append(f"{field}: {str(e)}" if field != "detail" else str(e))
            elif isinstance(errors, str):
                msgs.append(str(errors))
            else:
                msgs.append(str(errors))
        return "; ".join(msgs) if msgs else str(detail)
    if isinstance(detail, list):
        return "; ".join(str(e) for e in detail)
    return str(detail)


def exception_handler(exc, context):
    if isinstance(exc, SecretDecryptionError):
        logger.exception("敏感字段解密失败，请检查 FIELD_ENCRYPTION_KEY 是否与历史配置一致")
        return Response(
            api_response(
                ErrorCode.INTERNAL_ERROR,
                message="敏感字段解密失败，请确认 .env 中 FIELD_ENCRYPTION_KEY 未被更换（可从 .env.bak.* 恢复）",
            ),
            status=500,
        )
    try:
        from django.db import OperationalError

        if isinstance(exc, OperationalError) and (
            "Unknown column" in str(exc) or "no such column" in str(exc)
        ):
            logger.exception("数据库结构与代码版本不一致")
            return Response(
                api_response(
                    ErrorCode.INTERNAL_ERROR,
                    message="数据库结构与当前代码版本不一致，请执行安装脚本或 python manage.py migrate 后再重试",
                ),
                status=500,
            )
    except ImportError:
        pass
    if isinstance(exc, CacheUnavailableError):
        logger.error("安全缓存不可用: %s", exc)
        return Response(
            api_response(
                ErrorCode.INTERNAL_ERROR,
                message="安全缓存服务不可用，请检查 .env 中的 REDIS_URL 或 ALLOW_LOCAL_SECURITY_CACHE 配置",
            ),
            status=503,
        )
    if isinstance(exc, BusinessError):
        # 配额超限使用 403，其余业务错误沿用 400
        status_code = (
            403 if exc.code == ErrorCode.QUOTA_EXCEEDED else 400
        )
        return Response(
            api_response(exc.code, exc.data or None, exc.message), status=status_code
        )
    response = drf_exception_handler(exc, context)
    if response is not None:
        detail = response.data
        message = _extract_error_message(detail)
        if isinstance(exc, ParseError):
            message = "请求数据格式错误，请检查请求体是否为有效的JSON"
        code = ErrorCode.PARAM_INVALID
        if response.status_code == 429:
            code = ErrorCode.RATE_LIMIT_EXCEEDED
        elif response.status_code >= 500:
            code = ErrorCode.INTERNAL_ERROR
        body = api_response(
            code=code,
            message=message,
        )
        return Response(body, status=response.status_code)
    # 非 DRF 异常（未预期异常）：兜底返回 JSON 错误码，避免返回 HTML 500
    logger.error(
        "API 未处理异常: %s",
        exc,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return Response(api_response(ErrorCode.INTERNAL_ERROR), status=500)
