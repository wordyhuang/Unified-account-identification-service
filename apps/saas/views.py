from django.conf import settings
from django.shortcuts import render
from rest_framework.decorators import api_view
from rest_framework.response import Response

from common.errors import BusinessError, ErrorCode
from common.response import apply_no_store, error, success

from . import services
from .serializers import SignupCodeSerializer, SignupSerializer

# 业务错误码 → HTTP 状态码（未列出的统一 400）
ERROR_STATUS_MAP = {
    ErrorCode.SIGNUP_DISABLED: 403,
    ErrorCode.RATE_LIMIT_EXCEEDED: 429,
}


def _client_ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "") or ""


def _business_error_response(exc: BusinessError) -> Response:
    status_code = ERROR_STATUS_MAP.get(exc.code, 400)
    return Response(error(exc.code, message=exc.message, data=exc.data or None), status=status_code)


# ==================== 公开接口 ====================


@api_view(["GET"])
def signup_config(request):
    return Response(success(services.get_signup_config()))


@api_view(["GET"])
def signup_check_slug(request):
    slug = request.query_params.get("slug", "")
    return Response(success(services.check_slug_available(slug)))


@api_view(["POST"])
def signup_send_code(request):
    serializer = SignupCodeSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        result = services.send_signup_code(
            data["channel"],
            data["target"],
            ip_address=_client_ip(request),
            captcha_token=data.get("captcha_token") or "",
        )
    except BusinessError as exc:
        return _business_error_response(exc)
    return Response(success(result))


@api_view(["POST"])
def signup_create(request):
    serializer = SignupSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        result = services.register_tenant(
            serializer.validated_data,
            ip_address=_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    except BusinessError as exc:
        return _business_error_response(exc)
    return apply_no_store(Response(success(result), status=201))


# ==================== 公开页面 ====================


def signup_page(request):
    return render(request, "saas/signup.html")


def terms_page(request):
    return render(
        request,
        "saas/terms.html",
        {"terms_version": settings.PLATFORM_TERMS_VERSION},
    )


def privacy_page(request):
    return render(
        request,
        "saas/privacy.html",
        {"terms_version": settings.PLATFORM_TERMS_VERSION},
    )
