import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


SENSITIVE_KEYS = {
    "access_token", "refresh_token", "token", "id_token", "session_token",
    "app_secret", "secret", "corpsecret", "password", "old_password",
    "new_password", "authorization", "api_key", "apikey", "code", "ticket",
    "session", "cookie", "set-cookie", "phone", "mobile", "id_card",
}

_KEY_PATTERN = re.compile(
    r"(?i)(access_token|refresh_token|token|app_secret|secret|corpsecret|"
    r"password|old_password|new_password|api_key|apikey|authorization|"
    r"ticket|session_token)=([^&\s\"',;]+)"
)
_BEARER_PATTERN = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9\-_\.]+)")
_JWT_PATTERN = re.compile(r"\beyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\b")


def redact_text(value):
    if value is None:
        return value
    text = str(value)
    text = _BEARER_PATTERN.sub(lambda m: f"{m.group(1)}***", text)
    text = _JWT_PATTERN.sub("***", text)
    text = _KEY_PATTERN.sub(lambda m: f"{m.group(1)}=***", text)
    return text


def redact_url(url):
    if not url:
        return url
    try:
        parts = urlsplit(str(url))
        if not parts.query:
            return redact_text(url)
        redacted_query = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in SENSITIVE_KEYS:
                redacted_query.append((key, "***"))
            else:
                redacted_query.append((key, value))
        query = urlencode(redacted_query, doseq=True)
        rebuilt = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
        return redact_text(rebuilt)
    except Exception:
        return redact_text(url)


def redact_mapping(data):
    if not isinstance(data, dict):
        return data
    result = {}
    for key, value in data.items():
        if str(key).lower() in SENSITIVE_KEYS:
            result[key] = "***"
        elif isinstance(value, dict):
            result[key] = redact_mapping(value)
        elif isinstance(value, list):
            result[key] = [redact_mapping(v) if isinstance(v, dict) else v for v in value]
        elif isinstance(value, str):
            result[key] = redact_text(value)
        else:
            result[key] = value
    return result
