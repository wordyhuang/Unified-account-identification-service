import logging

from django.conf import settings

from common.redaction import redact_text


def debug_log(logger, message, *args):
    """仅在 DEBUG 模式输出调试日志，非 DEBUG 模式不记录"""
    if settings.DEBUG:
        logger.debug(message, *args)


class RedactionFilter(logging.Filter):
    """日志统一脱敏：URL 查询参数、Bearer Token、JWT、常见密钥字段"""

    def filter(self, record):
        try:
            if record.args:
                record.msg = redact_text(record.getMessage())
                record.args = ()
            elif isinstance(record.msg, str):
                record.msg = redact_text(record.msg)
        except Exception:
            pass
        return True
