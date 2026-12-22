import time

from django.conf import settings
from django.core.cache import cache


class CacheUnavailableError(Exception):
    """共享缓存不可用，安全校验必须 fail-closed"""


_LOCAL_CACHE_MARKERS = ("LocMemCache", "DummyCache", "LocMem")


def _ensure_shared_cache():
    backend = getattr(settings, "CACHES", {}).get("default", {}).get("BACKEND", "")
    if any(marker in backend for marker in _LOCAL_CACHE_MARKERS):
        if not getattr(settings, "ALLOW_LOCAL_SECURITY_CACHE", False):
            raise CacheUnavailableError("安全状态依赖共享缓存，当前缓存配置不可用")


def _cache_call(func, *args, **kwargs):
    _ensure_shared_cache()
    try:
        return func(*args, **kwargs)
    except CacheUnavailableError:
        raise
    except Exception as exc:
        raise CacheUnavailableError("共享缓存访问失败") from exc


def revoked_jti_key(jti):
    return f"auth:revoked:jti:{jti}"


def revoked_sid_key(sid):
    return f"auth:revoked:sid:{sid}"


def used_refresh_key(jti):
    return f"auth:used_refresh:{jti}"


def token_remaining_ttl(payload, buffer_seconds=60):
    exp = payload.get("exp")
    if not exp:
        return int(settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    try:
        remaining = int(exp) - int(time.time()) + buffer_seconds
    except (TypeError, ValueError):
        remaining = 0
    return max(1, remaining)


def _session_ttl(payload):
    ttl = token_remaining_ttl(payload)
    refresh_ttl = int(settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS) * 86400
    return max(ttl, refresh_ttl)


def revoke_jti(jti, ttl):
    if not jti:
        return
    _cache_call(cache.set, revoked_jti_key(jti), 1, timeout=max(1, int(ttl)))


def revoke_sid(sid, ttl):
    if not sid:
        return
    _cache_call(cache.set, revoked_sid_key(sid), 1, timeout=max(1, int(ttl)))


def revoke_token_claims(payload):
    """撤销当前 Token 所属会话（sid）及当前 Token 本身（jti）"""
    if not payload:
        return
    sid = payload.get("sid")
    jti = payload.get("jti")
    if sid:
        revoke_sid(sid, _session_ttl(payload))
    if jti:
        revoke_jti(jti, token_remaining_ttl(payload))


def is_valid_access_payload(payload):
    if not isinstance(payload, dict):
        return False
    token_type = payload.get("token_type")
    if not token_type:
        grace = int(getattr(settings, "TOKEN_LEGACY_GRACE_SECONDS", 0) or 0)
        issued_at = payload.get("iat")
        if grace <= 0 or not issued_at:
            return False
        try:
            return int(time.time()) - int(issued_at) <= grace
        except (TypeError, ValueError):
            return False
    if token_type != "access":
        return False
    return bool(payload.get("jti"))


def assert_not_revoked(payload):
    """校验 Token 未被撤销；缓存不可用时抛出 CacheUnavailableError"""
    if not payload or not payload.get("token_type"):
        return False
    return is_token_revoked(jti=payload.get("jti"), sid=payload.get("sid"))


def is_token_revoked(jti=None, sid=None):
    if jti and _cache_call(cache.get, revoked_jti_key(jti)):
        return True
    if sid and _cache_call(cache.get, revoked_sid_key(sid)):
        return True
    return False


def consume_refresh_jti(jti, ttl=None):
    """原子标记 refresh jti 已使用；首次返回 True，重复使用返回 False"""
    if not jti:
        return False
    timeout = max(1, int(ttl or int(settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS) * 86400))
    return bool(_cache_call(cache.add, used_refresh_key(jti), 1, timeout=timeout))


def tenant_sessions_key(tenant_id):
    return f"auth:tenant:sessions:{tenant_id}"


def _tenant_session_ttl():
    return max(3600, int(settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS) * 86400 + 3600)


def register_tenant_session(tenant_id, sid, ttl=None):
    """登记租户活跃会话 sid，租户停用时按 sid 统一撤销"""
    if not tenant_id or not sid:
        return
    key = tenant_sessions_key(tenant_id)
    timeout = max(1, int(ttl or _tenant_session_ttl()))
    sessions = _cache_call(cache.get, key) or []
    if not isinstance(sessions, list):
        sessions = list(sessions)
    sid_text = str(sid)
    if sid_text not in sessions:
        sessions.append(sid_text)
    _cache_call(cache.set, key, sessions, timeout=timeout)


def revoke_tenant_sessions(tenant_id, ttl=None):
    """撤销租户全部活跃会话（按登记的 sid 逐个撤销），返回撤销数量"""
    if not tenant_id:
        return 0
    key = tenant_sessions_key(tenant_id)
    sessions = _cache_call(cache.get, key) or []
    if not isinstance(sessions, list):
        sessions = list(sessions)
    timeout = max(1, int(ttl or _tenant_session_ttl()))
    for sid in sessions:
        _cache_call(cache.set, revoked_sid_key(sid), 1, timeout=timeout)
    if sessions:
        _cache_call(cache.delete, key)
    return len(sessions)


def cache_add_nonce(key, ttl):
    """原子占位（nonce/防重放），已存在返回 False"""
    return bool(_cache_call(cache.add, key, 1, timeout=max(1, int(ttl))))
