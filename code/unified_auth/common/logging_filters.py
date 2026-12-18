import logging

from common.redaction import redact_text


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
