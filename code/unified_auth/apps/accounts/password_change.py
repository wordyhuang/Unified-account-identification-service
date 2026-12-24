"""用户密码修改页服务：一次性改密票据、短时会话、跳转路由与签名。

安全要点：
- 票据（ticket）为不可预测随机串，仅存服务端缓存，5 分钟 TTL，一次性消费；
- URL 中不携带用户 Token / 密码等敏感数据；
- 自定义页跳转地址仅允许命中应用 cors_origins 白名单且非内网地址，否则回退平台自带页；
- 会话凭证（session_token）同样只存服务端缓存，5 分钟 TTL，提交成功后立即销毁；
- 同一会话原密码错误达到上限即作废，防止暴力尝试。
"""

import hashlib
import hmac
import secrets
import time
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from django.core.cache import cache
from django.urls import reverse

from apps.applications.models import Application
from apps.accounts.models import User
from apps.invites.services import url_allowed_for_app, url_allowed_for_origins
from common.errors import ErrorCode

TICKET_PREFIX = "password_change:ticket:"
SESSION_PREFIX = "password_change:session:"
TICKET_TTL = 300
SESSION_TTL = 300
MAX_SUBMIT_ATTEMPTS = 5


def sign_password_change_jump(app_secret, ticket, ts):
    """自定义页跳转签名：HMAC_SHA256(app_secret, "{ticket}.{ts}") 取前 32 位。"""
    message = f"{ticket}.{ts}".encode("utf-8")
    return hmac.new(app_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()[:32]


def _append_params(url, params):
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query))
    query.update({k: str(v) for k, v in params.items() if v is not None})
    return urlunparse(parsed._replace(query=urlencode(query)))


def _invalidate_session_error(message=None):
    return (
        ErrorCode.PASSWORD_CHANGE_SESSION_INVALID,
        message or "改密链接无效或已过期，请重新发起修改密码",
        401,
    )


def sanitize_return_url(return_url, app=None, request=None):
    """校验改密成功后返回地址，防止开放重定向。

    允许站内相对路径（以单个 / 开头），或绝对 http(s) 地址：
    - 应用场景：origin 须命中应用 cors_origins 白名单；
    - 管理后台场景：须与当前站点同源。
    非法地址统一丢弃返回空串。
    """
    url = str(return_url or "").strip()
    if not url or len(url) > 512:
        return ""
    if any(ch in url for ch in ("\r", "\n", "\t")) or url.startswith("//") or url.startswith("/\\"):
        return ""
    if url.startswith("/"):
        return url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    if app is not None:
        return url if url_allowed_for_origins(app.cors_origins or [], url) else ""
    if request is not None:
        current = urlparse(request.build_absolute_uri("/"))
        if parsed.scheme == current.scheme and parsed.netloc.lower() == current.netloc.lower():
            return url
    return ""


def create_password_change_entry(request, user, app=None, return_url=None):
    """签发一次性改密票据并按应用配置返回跳转地址（builtin / custom）。

    app 为 None 时用于管理后台改密，固定跳转平台自带页。
    return_url 为用户修改成功后可返回的原页面地址，经校验后存入服务端票据。
    """
    ticket = secrets.token_urlsafe(32)
    payload = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "app_id": app.id if app is not None else None,
        "return_url": sanitize_return_url(return_url, app=app, request=request),
        "issued_at": int(time.time()),
    }
    cache.set(f"{TICKET_PREFIX}{ticket}", payload, timeout=TICKET_TTL)

    if (
        app is not None
        and app.password_change_mode == "custom"
        and app.password_change_page_url
        and url_allowed_for_app(app, app.password_change_page_url)
    ):
        ts = int(time.time())
        url = _append_params(app.password_change_page_url, {
            "ticket": ticket,
            "ts": ts,
            "sign": sign_password_change_jump(app.app_secret, ticket, ts),
        })
        return {"mode": "custom", "url": url, "expires_in": TICKET_TTL}, None

    # 平台自带页 or 自定义地址校验不通过时自动回退
    builtin_url = request.build_absolute_uri(reverse("password-change-page"))
    return {
        "mode": "builtin",
        "url": _append_params(builtin_url, {"ticket": ticket}),
        "expires_in": TICKET_TTL,
    }, None


def exchange_password_change_ticket(ticket):
    """一次性消费票据并签发短时改密会话凭证。"""
    ticket = str(ticket or "").strip()
    if not ticket:
        return None, (ErrorCode.PARAM_INVALID, "缺少改密票据", 400)

    ticket_key = f"{TICKET_PREFIX}{ticket}"
    payload = cache.get(ticket_key)
    if not payload:
        return None, (ErrorCode.PARAM_INVALID, "改密链接无效或已过期，请重新发起修改密码", 400)
    # 无论后续校验是否通过，票据均立即作废，防止重放
    cache.delete(ticket_key)

    user = User.objects.filter(
        id=payload.get("user_id"),
        tenant_id=payload.get("tenant_id"),
        status=1,
    ).first()
    app = None
    if payload.get("app_id"):
        app = Application.objects.filter(
            id=payload.get("app_id"),
            tenant_id=payload.get("tenant_id"),
            status=True,
        ).first()
        if app is None:
            return None, (ErrorCode.PARAM_INVALID, "改密链接无效或已过期，请重新发起修改密码", 400)
    if user is None:
        return None, (ErrorCode.PARAM_INVALID, "改密链接无效或已过期，请重新发起修改密码", 400)

    session_token = secrets.token_urlsafe(32)
    return_url = payload.get("return_url") or ""
    cache.set(f"{SESSION_PREFIX}{session_token}", {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "app_id": app.id if app is not None else None,
        "return_url": return_url,
        "attempts": 0,
    }, timeout=SESSION_TTL)

    return {
        "session_token": session_token,
        "expires_in": SESSION_TTL,
        "username": user.username,
        "nickname": user.nickname or "",
        "app_name": app.name if app is not None else "管理后台",
        "must_change_password": bool(getattr(user, "must_change_password", False)),
        "return_url": return_url,
    }, None


def submit_password_change(session_token, old_password, new_password):
    """校验改密会话并提交新密码；成功后清除强制改密标志。"""
    token = str(session_token or "").strip()
    if not token:
        return None, _invalidate_session_error()

    session_key = f"{SESSION_PREFIX}{token}"
    session_data = cache.get(session_key)
    if not session_data:
        return None, _invalidate_session_error()

    user = User.objects.filter(
        id=session_data.get("user_id"),
        tenant_id=session_data.get("tenant_id"),
        status=1,
    ).first()
    app = None
    if session_data.get("app_id"):
        app = Application.objects.filter(
            id=session_data.get("app_id"),
            tenant_id=session_data.get("tenant_id"),
            status=True,
        ).first()
        if app is None:
            cache.delete(session_key)
            return None, _invalidate_session_error()
    if user is None:
        cache.delete(session_key)
        return None, _invalidate_session_error()

    attempts = int(session_data.get("attempts", 0))
    if attempts >= MAX_SUBMIT_ATTEMPTS:
        cache.delete(session_key)
        return None, (ErrorCode.RATE_LIMIT_EXCEEDED, "原密码错误次数过多，请重新发起修改密码", 429)

    old_password = str(old_password or "")
    if old_password:
        if not user.check_password(old_password):
            session_data["attempts"] = attempts + 1
            if session_data["attempts"] >= MAX_SUBMIT_ATTEMPTS:
                cache.delete(session_key)
                return None, (ErrorCode.RATE_LIMIT_EXCEEDED, "原密码错误次数过多，请重新发起修改密码", 429)
            cache.set(session_key, session_data, timeout=SESSION_TTL)
            return None, (ErrorCode.PARAM_INVALID, "原密码错误", 400)
    elif not user.must_change_password:
        return None, (ErrorCode.PARAM_INVALID, "原密码错误", 400)

    user.set_password(new_password)
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password"])
    cache.delete(session_key)

    return {
        "user_id": user.id,
        "username": user.username,
        "tenant_id": user.tenant_id,
        "app_id": app.id if app is not None else None,
    }, None
