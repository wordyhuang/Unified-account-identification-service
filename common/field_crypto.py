import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings


ENC_PREFIX = "enc:v1:"
_KEY_CACHE = {}


class SecretDecryptionError(ValueError):
    """密文无法按当前密钥解密"""


def _parse_key(raw_value):
    if not raw_value:
        raise ValueError("FIELD_ENCRYPTION_KEY 未配置")
    if isinstance(raw_value, bytes):
        raw_value = raw_value.decode("utf-8")
    value = raw_value.strip()
    if len(value) == 64:
        try:
            key = bytes.fromhex(value)
            if len(key) == 32:
                return key
        except ValueError:
            pass
    padded = value + "=" * (-len(value) % 4)
    try:
        key = base64.urlsafe_b64decode(padded.encode("ascii"))
        if len(key) == 32:
            return key
    except Exception:
        pass
    try:
        key = base64.b64decode(padded.encode("ascii"))
        if len(key) == 32:
            return key
    except Exception:
        pass
    raise ValueError("FIELD_ENCRYPTION_KEY 必须是 32 字节密钥（64 位 hex 或 Base64 编码）")


def get_encryption_key():
    raw_value = getattr(settings, "FIELD_ENCRYPTION_KEY", "")
    cache_key = str(raw_value)
    cached = _KEY_CACHE.get(cache_key)
    if cached is None:
        cached = _parse_key(raw_value)
        _KEY_CACHE[cache_key] = cached
    return cached


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def encrypt_value(plaintext):
    if plaintext is None:
        return None
    if is_encrypted(plaintext):
        return plaintext
    if not isinstance(plaintext, str):
        plaintext = str(plaintext)
    if plaintext == "":
        return plaintext
    nonce = os.urandom(12)
    ciphertext = AESGCM(get_encryption_key()).encrypt(
        nonce, plaintext.encode("utf-8"), None
    )
    token = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return ENC_PREFIX + token


def decrypt_value(value):
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    if not is_encrypted(value):
        return value
    token = value[len(ENC_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        nonce, ciphertext = raw[:12], raw[12:]
        return AESGCM(get_encryption_key()).decrypt(nonce, ciphertext, None).decode("utf-8")
    except Exception as exc:
        raise SecretDecryptionError("敏感字段解密失败") from exc
