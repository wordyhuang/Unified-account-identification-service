import hashlib
import hmac
import logging
import re
import time
from functools import wraps

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from apps.accounts.models import Tenant
from apps.applications.models import Application
from common.errors import ErrorCode
from common.field_crypto import SecretDecryptionError
from common.request_security import check_rate_limit, consume_request_nonce
from common.response import api_response, apply_no_store
from common.token_security import CacheUnavailableError

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 16384
TIMESTAMP_SKEW_SECONDS = 300
APP_KEY_PATTERN = re.compile(r"[A-Za-z0-9]{1,64}")
TIMESTAMP_PATTERN = re.compile(r"[0-9]{10}")
NONCE_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,64}")
SIGNATURE_PATTERN = re.compile(r"[0-9a-f]{64}")
DUMMY_SECRET = "invalid-app-secret-placeholder"


def _error_response(code, message=None, status=400):
    response = JsonResponse(
        api_response(code, message=message),
        status=status,
        json_dumps_params={"ensure_ascii": False},
    )
    return apply_no_store(response)


def _content_type_valid(content_type):
    if not content_type:
        return False
    parts = [part.strip().lower() for part in content_type.split(";") if part.strip()]
    if not parts or parts[0] != "application/json":
        return False
    if len(parts) == 1:
        return True
    return len(parts) == 2 and parts[1] in ("charset=utf-8", 'charset="utf-8"')


def _signature_source(path, app_key, timestamp, nonce, raw_body):
    body_hash = hashlib.sha256(raw_body).hexdigest()
    return "\n".join(["POST", path, app_key, timestamp, nonce, body_hash])


def _compute_signature(secret, source):
    return hmac.new(
        secret.encode("utf-8"), source.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _read_raw_body(request):
    try:
        raw_body = request.read(MAX_BODY_BYTES + 1)
    except RequestDataTooBig:
        return None
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")
    if len(raw_body) > MAX_BODY_BYTES:
        return None
    return raw_body


def signed_app_view(endpoint, rate_limit_setting):
    """应用服务端签名鉴权装饰器（仅允许租户后端调用）"""

    def decorator(view_func):
        @csrf_exempt
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            try:
                return _handle_signed_request(
                    request, endpoint, rate_limit_setting, view_func, args, kwargs
                )
            except CacheUnavailableError:
                logger.error("自托管企业微信接口安全缓存不可用，已拒绝请求")
                return _error_response(
                    ErrorCode.INTERNAL_ERROR, "服务暂时不可用，请稍后再试", status=503
                )
            except SecretDecryptionError:
                logger.error("自托管企业微信接口应用密钥解密失败，已拒绝请求")
                return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
            except Exception as exc:
                logger.error(
                    "自托管企业微信接口发生未预期异常: endpoint=%s, exception=%s",
                    endpoint,
                    type(exc).__name__,
                )
                return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

        return wrapped

    return decorator


def _handle_signed_request(request, endpoint, rate_limit_setting, view_func, args, kwargs):
    if request.method != "POST":
        return _error_response(ErrorCode.PARAM_INVALID, "仅支持 POST 请求", status=405)
    if request.META.get("QUERY_STRING"):
        return _error_response(ErrorCode.PARAM_INVALID, "接口不接受查询参数", status=400)

    raw_body = _read_raw_body(request)
    if raw_body is None:
        return _error_response(ErrorCode.PARAM_INVALID, "请求体不能超过 16384 字节", status=400)

    app_key = request.headers.get("X-App-Key", "")
    timestamp = request.headers.get("X-Timestamp", "")
    nonce = request.headers.get("X-Nonce", "")
    signature = request.headers.get("X-Signature", "")
    if not (
        APP_KEY_PATTERN.fullmatch(app_key)
        and TIMESTAMP_PATTERN.fullmatch(timestamp)
        and NONCE_PATTERN.fullmatch(nonce)
        and SIGNATURE_PATTERN.fullmatch(signature)
    ):
        return _error_response(ErrorCode.SIGNATURE_INVALID, status=401)

    if not _content_type_valid(request.headers.get("Content-Type", "")):
        return _error_response(ErrorCode.SIGNATURE_INVALID, "Content-Type 必须为 application/json", status=401)

    try:
        timestamp_value = int(timestamp)
    except (TypeError, ValueError):
        return _error_response(ErrorCode.SIGNATURE_INVALID, status=401)
    if abs(int(time.time()) - timestamp_value) > TIMESTAMP_SKEW_SECONDS:
        return _error_response(ErrorCode.SIGNATURE_INVALID, "请求已过期", status=401)

    source = _signature_source(request.path, app_key, timestamp, nonce, raw_body)
    app = Application.objects.filter(app_key=app_key).first()
    if app is None:
        # 不存在的应用也执行一次等价 HMAC，降低时序差异
        _compute_signature(DUMMY_SECRET, source)
        return _error_response(ErrorCode.SIGNATURE_INVALID, status=401)

    try:
        secret = app.app_secret
    except SecretDecryptionError:
        logger.error(
            "应用 Secret 解密失败，拒绝自托管企业微信请求: app_key=%s, exception=%s",
            app_key, "SecretDecryptionError",
        )
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)
    if not isinstance(secret, str) or not secret:
        logger.error("应用 Secret 为空，拒绝自托管企业微信请求: app_key=%s", app_key)
        return _error_response(ErrorCode.INTERNAL_ERROR, status=500)

    expected_signature = _compute_signature(secret, source)
    if not hmac.compare_digest(expected_signature, signature):
        return _error_response(ErrorCode.SIGNATURE_INVALID, status=401)

    if not app.status:
        return _error_response(ErrorCode.APP_DISABLED, status=403)
    tenant = Tenant.objects.filter(id=app.tenant_id).first()
    if tenant is None or not tenant.status:
        return _error_response(ErrorCode.TENANT_DISABLED, status=403)
    if not app.wechat_work_login_enabled:
        return _error_response(ErrorCode.WECHAT_WORK_LOGIN_DISABLED, status=403)

    nonce_ttl = int(getattr(settings, "WECHAT_WORK_REQUEST_NONCE_TTL_SECONDS", 600))
    if not consume_request_nonce(app_key, nonce, nonce_ttl):
        return _error_response(ErrorCode.SIGNATURE_INVALID, "请求已过期", status=401)

    rate_limit = getattr(settings, rate_limit_setting, None)
    window_seconds = int(getattr(settings, "WECHAT_WORK_RATE_LIMIT_WINDOW_SECONDS", 60))
    if not check_rate_limit(app.id, endpoint, rate_limit, window_seconds):
        return _error_response(ErrorCode.RATE_LIMIT_EXCEEDED, status=429)

    request.raw_body = raw_body
    request.signed_app = app
    request.signed_tenant = tenant
    request.signed_headers = {
        "app_key": app_key,
        "timestamp": timestamp,
        "nonce": nonce,
    }
    return view_func(request, *args, **kwargs)
