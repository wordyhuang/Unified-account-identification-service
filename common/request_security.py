import time

from django.core.cache import cache

from common.token_security import _cache_call, cache_add_nonce


def nonce_key(app_key, nonce):
    return f"wework:nonce:{app_key}:{nonce}"


def consume_request_nonce(app_key, nonce, ttl=600):
    """原子占位请求 nonce，返回 True 表示首次使用；缓存不可用时抛出 CacheUnavailableError"""
    return cache_add_nonce(nonce_key(app_key, nonce), ttl)


def rate_limit_key(app_id, endpoint, window_start):
    return f"wework:rate:{app_id}:{endpoint}:{window_start}"


def increment_rate_counter(app_id, endpoint, window_seconds):
    """固定窗口计数的原子自增，缓存不可用时 fail-closed"""
    now = int(time.time())
    window_start = now // window_seconds
    key = rate_limit_key(app_id, endpoint, window_start)
    ttl = window_seconds - (now % window_seconds) + 1

    def _do():
        try:
            return int(cache.incr(key))
        except ValueError:
            if cache.add(key, 1, timeout=ttl):
                return 1
            return int(cache.incr(key))

    return _cache_call(_do)


def check_rate_limit(app_id, endpoint, limit, window_seconds=60):
    """返回 True 表示本次请求在限流阈值内"""
    if limit is None or limit <= 0:
        return True
    return increment_rate_counter(app_id, endpoint, window_seconds) <= limit
