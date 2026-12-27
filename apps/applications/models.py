import uuid

from django.db import models
from common.fields import CompatibleJSONField, EncryptedCharField


class Application(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, editable=False, verbose_name="UUID")
    tenant = models.ForeignKey("accounts.Tenant", on_delete=models.CASCADE)
    name = models.CharField(max_length=128, verbose_name="应用名称")
    app_key = models.CharField(max_length=64, unique=True, verbose_name="AppKey")
    app_secret = EncryptedCharField(max_length=512, verbose_name="AppSecret")
    # OAuth2 redirect_uri 白名单（精确 URL 匹配），仅供授权码流程使用
    callback_urls = CompatibleJSONField(null=True, blank=True, verbose_name="授权回调地址列表")
    # CORS 与页面对接信任基准（origin 级）：动态跨域放行、注册页/成功页/Webhook 同源校验
    cors_origins = CompatibleJSONField(null=True, blank=True, verbose_name="跨域/页面对接域列表")
    # 邀请注册页接入：三个地址的 origin 必须命中 cors_origins 白名单
    registration_page_url = models.URLField(max_length=512, blank=True, default="", verbose_name="邀请注册页地址")
    registration_success_url = models.URLField(max_length=512, blank=True, default="", verbose_name="注册成功跳转地址")
    webhook_url = models.URLField(max_length=512, blank=True, default="", verbose_name="注册事件回调地址")
    # 用户密码修改页接入：平台自带页 / 应用自定义页（地址 origin 同样须命中 cors_origins）
    password_change_mode = models.CharField(
        max_length=16,
        choices=(("builtin", "平台自带"), ("custom", "应用自定义")),
        default="builtin",
        verbose_name="密码修改页模式",
    )
    password_change_page_url = models.URLField(
        max_length=512, blank=True, default="", verbose_name="应用自定义密码修改页地址"
    )
    default_access_user_types = CompatibleJSONField(
        null=True, blank=True, default=list,
        verbose_name="默认允许访问的用户类型",
        help_text='例如: ["internal", "external"]',
    )

    # 微信登录配置
    wechat_mp_app_id = models.CharField(max_length=64, null=True, blank=True, verbose_name="微信小程序AppID")
    wechat_mp_app_secret = EncryptedCharField(max_length=512, null=True, blank=True, verbose_name="微信小程序AppSecret")
    wechat_web_app_id = models.CharField(max_length=64, null=True, blank=True, verbose_name="微信网页AppID")
    wechat_web_app_secret = EncryptedCharField(max_length=512, null=True, blank=True, verbose_name="微信网页AppSecret")

    # 企业微信登录配置
    wechat_work_corpid = models.CharField(max_length=64, null=True, blank=True, verbose_name="企业微信CorpID")
    wechat_work_agentid = models.CharField(max_length=64, null=True, blank=True, verbose_name="企业微信AgentId")
    wechat_work_secret = EncryptedCharField(max_length=512, null=True, blank=True, verbose_name="企业微信Secret")
    # 企业微信扫码登录/绑定授权的 redirect_uri（配置后取代接入方传参与 callback_urls 白名单）
    wechat_work_login_redirect_uri = models.URLField(
        max_length=512, blank=True, default="", verbose_name="企业微信扫码登录 redirect_uri"
    )
    wechat_work_bind_redirect_uri = models.URLField(
        max_length=512, blank=True, default="", verbose_name="企业微信扫码绑定 redirect_uri"
    )
    wechat_work_login_enabled = models.BooleanField(default=True, verbose_name="企业微信登录启用")
    wechat_work_force_bind = models.BooleanField(default=False, verbose_name="企业微信强制绑定")

    UNPERSISTED_USER_POLICY_CHOICES = (
        ("auto_create", "自动创建本地用户"),
        ("pass_without_persist", "登录放行不落库"),
    )
    unpersisted_user_policy = models.CharField(
        max_length=32,
        choices=UNPERSISTED_USER_POLICY_CHOICES,
        default="auto_create",
        verbose_name="未落库用户处理方式",
    )
    wechat_work_auto_group_ids = CompatibleJSONField(
        null=True, blank=True, default=list,
        verbose_name="企业微信自动落库用户组ID列表",
        help_text="企业微信登录自动创建新用户时自动加入的用户组ID列表",
    )

    status = models.BooleanField(default=True, verbose_name="状态")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "application"
        verbose_name = "接入应用"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "wechat_work_corpid", "wechat_work_agentid"],
                name="uniq_application_tenant_wechat_work_config",
            ),
        ]

    def save(self, *args, **kwargs):
        # 空字符串统一规范化为 NULL，避免唯一约束把多个未配置应用视为冲突
        if isinstance(self.wechat_work_corpid, str):
            self.wechat_work_corpid = self.wechat_work_corpid.strip() or None
        if isinstance(self.wechat_work_agentid, str):
            self.wechat_work_agentid = self.wechat_work_agentid.strip() or None
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class WebhookDelivery(models.Model):
    """Webhook 投递记录：每次尝试落库，便于排查与后续重放。"""
    STATUS_CHOICES = (
        ("pending", "待投递"),
        ("success", "成功"),
        ("failed", "失败"),
    )

    app = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="webhook_deliveries")
    tenant = models.ForeignKey("accounts.Tenant", on_delete=models.CASCADE)
    event = models.CharField(max_length=64, verbose_name="事件类型")
    event_id = models.UUIDField(unique=True, verbose_name="事件ID（幂等键）")
    url = models.URLField(max_length=512, verbose_name="回调地址")
    payload = CompatibleJSONField(null=True, blank=True, verbose_name="载荷")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="pending", verbose_name="状态")
    attempts = models.PositiveIntegerField(default=0, verbose_name="尝试次数")
    last_status_code = models.IntegerField(null=True, blank=True, verbose_name="最近状态码")
    last_error = models.TextField(null=True, blank=True, verbose_name="最近错误")
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "webhook_delivery"
        verbose_name = "Webhook 投递记录"
        ordering = ["-created_at"]


class AppApiCallStat(models.Model):
    app = models.ForeignKey(Application, on_delete=models.CASCADE, db_index=True)
    tenant = models.ForeignKey("accounts.Tenant", on_delete=models.CASCADE, db_index=True)
    api_path = models.CharField(max_length=255, db_index=True)
    call_date = models.DateField(db_index=True)
    call_count = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "app_api_call_stat"
        unique_together = ("app", "api_path", "call_date")
        verbose_name = "应用API调用统计"


class TenantApiCallStat(models.Model):
    tenant = models.ForeignKey("accounts.Tenant", on_delete=models.CASCADE, db_index=True)
    api_path = models.CharField(max_length=255, db_index=True)
    call_date = models.DateField(db_index=True)
    call_count = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "tenant_api_call_stat"
        unique_together = ("tenant", "api_path", "call_date")
        verbose_name = "租户API调用统计"
