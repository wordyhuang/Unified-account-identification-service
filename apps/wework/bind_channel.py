"""UAIS 托管绑定通道公共逻辑：票据签发、令牌哈希、回调地址解析。"""
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from django.conf import settings
from django.utils import timezone

from apps.accounts.models import WeChatWorkBindTicket

BIND_TICKET_PREFIX = "ww_bind_"
BIND_TICKET_TTL_SECONDS = 900
BIND_COOKIE_NAME = "uais_wework_bind"
BIND_COOKIE_PATH = "/wework"
MAX_VERIFICATION_ATTEMPTS = 5
SMS_CODE_KEY_PREFIX = "wework:bind:sms:"
SMS_CODE_TTL_SECONDS = 300
SMS_FAIL_KEY_PREFIX = "wework:bind:sms:fail:"


def hash_token(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def issue_bind_ticket(
    app, tenant, user, redirect_uri, scene="qr", scope="", client_state=None, bind_code_id=None
):
    """签发一次性绑定票据，仅返回原始票据，库中只存哈希。"""
    raw_ticket = f"{BIND_TICKET_PREFIX}{secrets.token_urlsafe(32)}"
    now = timezone.now()
    ticket = WeChatWorkBindTicket.objects.create(
        ticket_hash=hash_token(raw_ticket),
        app=app,
        tenant=tenant,
        user=user,
        redirect_uri=redirect_uri,
        bind_code_id=bind_code_id,
        scene=scene,
        scope=scope or "",
        client_state=client_state or None,
        expires_at=now + timedelta(seconds=BIND_TICKET_TTL_SECONDS),
    )
    return ticket, raw_ticket


def build_bind_url(request, raw_ticket):
    base = request.build_absolute_uri("/wework/bind")
    return f"{base}?{urlencode({'ticket': raw_ticket})}"


def resolve_bind_callback_url(request):
    configured = (getattr(settings, "WECHAT_WORK_BIND_CALLBACK_URL", "") or "").strip()
    if configured:
        return configured
    login_callback = (getattr(settings, "WECHAT_WORK_CALLBACK_URL", "") or "").strip()
    if login_callback:
        parsed = urlparse(login_callback)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/wework/bind/callback"
    return request.build_absolute_uri("/wework/bind/callback")
