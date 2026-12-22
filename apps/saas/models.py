from django.db import models


class PlatformVerificationCode(models.Model):
    """平台级验证码（注册邮箱/手机号确认，仅存哈希）"""

    CHANNEL_CHOICES = (
        ("email", "邮箱"),
        ("sms", "短信"),
    )

    target = models.CharField(max_length=128, db_index=True, verbose_name="验证目标")
    channel = models.CharField(max_length=8, choices=CHANNEL_CHOICES, verbose_name="发送通道")
    purpose = models.CharField(max_length=16, default="signup", verbose_name="用途")
    code_hash = models.CharField(max_length=128, verbose_name="验证码摘要")
    expires_at = models.DateTimeField(verbose_name="过期时间")
    used_at = models.DateTimeField(null=True, blank=True, verbose_name="使用时间")
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name="校验失败次数")
    ip_address = models.CharField(max_length=64, blank=True, default="", verbose_name="请求IP")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        db_table = "platform_verification_code"
        verbose_name = "平台验证码"
        indexes = [
            models.Index(fields=["target", "channel", "purpose", "created_at"]),
            models.Index(fields=["ip_address", "created_at"]),
        ]

    def __str__(self):
        return f"{self.channel}:{self.target}"
