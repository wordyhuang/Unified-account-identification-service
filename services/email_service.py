import logging

from django.conf import settings
from django.core.mail import send_mail

from common.errors import BusinessError, ErrorCode

logger = logging.getLogger(__name__)


def is_email_configured() -> bool:
    """平台邮件通道是否配置齐全（EMAIL_HOST/EMAIL_PORT/EMAIL_HOST_USER）"""
    return bool(
        str(getattr(settings, "EMAIL_HOST", "") or "").strip()
        and getattr(settings, "EMAIL_PORT", None)
        and str(getattr(settings, "EMAIL_HOST_USER", "") or "").strip()
    )


def send_verification_email(email: str, code: str) -> None:
    """发送平台注册邮箱验证码；发送失败统一抛出 -11004，不泄露内部错误"""
    if not is_email_configured():
        logger.warning("平台邮件通道未配置，无法发送注册验证码邮件")
        raise BusinessError(ErrorCode.SIGNUP_SEND_FAILED, message="邮件通道未配置")

    brand = str(getattr(settings, "EMAIL_FROM_NAME", "") or "UAIS")
    ttl_minutes = max(1, int(settings.SAAS_SIGNUP_CODE_TTL_SECONDS) // 60)
    subject = f"【{brand}】注册验证码"
    content = (
        "您好：\n\n"
        f"您的注册验证码为：{code}\n"
        f"验证码 {ttl_minutes} 分钟内有效，请勿泄露给他人。\n\n"
        "如非本人操作，请忽略本邮件。\n"
    )
    from_email = f"{brand} <{settings.EMAIL_HOST_USER}>"
    try:
        send_mail(subject, content, from_email, [email], fail_silently=False)
    except Exception as exc:
        logger.error("注册验证码邮件发送失败: %s", exc)
        raise BusinessError(ErrorCode.SIGNUP_SEND_FAILED)
