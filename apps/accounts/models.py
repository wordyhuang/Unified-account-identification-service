import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from common.fields import CompatibleJSONField


class Tenant(models.Model):
    SOURCE_CHOICES = (
        ("manual", "手工创建"),
        ("self_service", "自助注册"),
    )

    uuid = models.UUIDField(default=uuid.uuid4, editable=False, verbose_name="UUID")
    name = models.CharField(max_length=128, verbose_name="企业名称")
    slug = models.SlugField(max_length=64, unique=True, verbose_name="唯一标识")
    status = models.BooleanField(default=True, verbose_name="状态")

    # 开放注册 SaaS 扩展字段
    source = models.CharField(
        max_length=16, choices=SOURCE_CHOICES, default="manual", verbose_name="租户来源"
    )
    contact_email = models.EmailField(max_length=128, null=True, blank=True, verbose_name="联系邮箱")
    contact_phone = models.CharField(max_length=20, null=True, blank=True, verbose_name="联系手机号")
    suspend_reason = models.CharField(max_length=255, blank=True, default="", verbose_name="停用原因")
    terms_version = models.CharField(max_length=16, blank=True, default="", verbose_name="协议版本")
    terms_accepted_at = models.DateTimeField(null=True, blank=True, verbose_name="协议同意时间")
    registered_ip = models.CharField(max_length=64, blank=True, default="", verbose_name="注册来源IP")
    quota_overrides = CompatibleJSONField(
        null=True, blank=True, verbose_name="配额覆盖",
        help_text='如 {"max_apps": 10}，null 表示使用平台默认配额',
    )

    # 自定义短信渠道配置
    sms_provider = models.CharField(max_length=32, null=True, blank=True, verbose_name="短信服务商")
    sms_access_key_id = models.CharField(max_length=256, null=True, blank=True, verbose_name="短信AccessKey")
    sms_access_key_secret = models.CharField(max_length=512, null=True, blank=True, verbose_name="短信AccessSecret")
    sms_sign_name = models.CharField(max_length=64, null=True, blank=True, verbose_name="短信签名")
    sms_template_code = models.CharField(max_length=64, null=True, blank=True, verbose_name="短信模板编码")

    # 邀请注册页品牌自定义（留空则使用默认样式与企业名称）
    invite_brand_name = models.CharField(max_length=128, blank=True, default="", verbose_name="邀请页品牌名称")
    invite_welcome = models.CharField(max_length=255, blank=True, default="", verbose_name="邀请页欢迎语")
    invite_theme_color = models.CharField(max_length=16, blank=True, default="", verbose_name="邀请页主题色")
    invite_logo = models.TextField(blank=True, default="", verbose_name="邀请页 Logo（图片 URL 或 data URI）")
    invite_background = models.TextField(blank=True, default="", verbose_name="邀请页背景（图片 URL/data URI 或 #RRGGBB）")
    invite_footer_text = models.CharField(max_length=100, blank=True, default="", verbose_name="邀请页页脚文案")

    # 邀请注册页字段与文案配置（null 表示使用系统默认）
    invite_fields = CompatibleJSONField(
        null=True, blank=True, verbose_name="邀请注册默认字段",
        help_text='形如 [{"key": "real_name", "required": true}]，null 表示使用系统默认',
    )
    invite_submit_text = models.CharField(max_length=32, blank=True, default="", verbose_name="注册按钮文案")
    invite_success_text = models.CharField(max_length=255, blank=True, default="", verbose_name="注册成功提示")
    invite_agreement = models.CharField(max_length=255, blank=True, default="", verbose_name="协议勾选文案")

    # 资料补全页租户级默认外观（null/空表示逐项回退邀请品牌字段与系统默认）
    completion_appearance = CompatibleJSONField(
        null=True, blank=True, verbose_name="资料补全页默认外观",
        help_text="仅存显式配置项，合法键见 invites.appearance.APPEARANCE_KEYS",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenant"
        verbose_name = "企业租户"

    def __str__(self):
        return self.name


class Department(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, editable=False, verbose_name="UUID")
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, verbose_name="所属企业")
    name = models.CharField(max_length=128, verbose_name="部门名称")
    code = models.CharField(max_length=64, null=True, blank=True, verbose_name="部门编码")
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True,
        related_name="children", verbose_name="上级部门",
    )
    sort_order = models.IntegerField(default=0, verbose_name="排序")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "department"
        unique_together = [("tenant", "name")]
        verbose_name = "部门"
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name


class UserManager(BaseUserManager):
    def create_user(self, tenant, username, password=None, **extra_fields):
        if not username:
            raise ValueError("用户名不能为空")
        user = self.model(tenant=tenant, username=username, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, username, password=None, **extra_fields):
        tenant, _ = Tenant.objects.get_or_create(
            slug="platform",
            defaults={"name": "平台管理"},
        )
        user = self.create_user(tenant, username, password, **extra_fields)
        user.is_staff = True
        user.is_superuser = True
        user.save(using=self._db)
        return user


class User(AbstractBaseUser, PermissionsMixin):
    uuid = models.UUIDField(default=uuid.uuid4, editable=False, verbose_name="UUID")
    USER_TYPE_CHOICES = (
        ("internal", "内部用户"),
        ("external", "外部游客"),
    )
    STATUS_CHOICES = (
        (1, "正常"),
        (0, "禁用"),
    )

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, verbose_name="所属企业")
    user_type = models.CharField(max_length=20, choices=USER_TYPE_CHOICES, default="internal")
    # 用户名仅租户内唯一（unique_together 见 Meta），不同租户允许重复用户名/手机号
    username = models.CharField(max_length=64, verbose_name="用户名")
    email = models.EmailField(max_length=128, null=True, blank=True, verbose_name="邮箱")
    phone = models.CharField(max_length=20, null=True, blank=True, verbose_name="手机号")
    nickname = models.CharField(max_length=128, null=True, blank=True, verbose_name="昵称")
    avatar = models.URLField(max_length=512, null=True, blank=True, verbose_name="头像")
    department = models.CharField(max_length=128, null=True, blank=True, verbose_name="部门")
    dept = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True,
        verbose_name="所属部门",
    )
    roles = models.ManyToManyField(
        "rbac.Role", through="rbac.UserRole", related_name="users",
        verbose_name="角色",
    )
    status = models.SmallIntegerField(choices=STATUS_CHOICES, default=1, verbose_name="状态")
    must_change_password = models.BooleanField(default=False, verbose_name="须强制修改密码")
    last_login_at = models.DateTimeField(null=True, blank=True)
    is_staff = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "user"
        unique_together = [
            ("tenant", "username"),
            ("tenant", "email"),
            ("tenant", "phone"),
        ]
        verbose_name = "用户"

    def __str__(self):
        return f"{self.username}({self.get_user_type_display()})"


class SocialAccount(models.Model):
    PROVIDER_CHOICES = (
        ("wechat_mp", "微信小程序"),
        ("wechat_web", "微信网页"),
        ("dingtalk", "钉钉"),
        ("feishu", "飞书"),
        ("wechat_work", "企业微信"),
    )

    IDENTITY_TYPE_CHOICES = (
        ("internal", "企业内部成员"),
        ("external", "企业外部联系人"),
    )

    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="social_accounts",
        verbose_name="所属租户",
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="social_accounts")
    provider = models.CharField(max_length=32, choices=PROVIDER_CHOICES)
    open_id = models.CharField(max_length=128)
    union_id = models.CharField(max_length=128, null=True, blank=True)
    identity_type = models.CharField(
        max_length=16, null=True, blank=True, choices=IDENTITY_TYPE_CHOICES,
        verbose_name="第三方身份类型",
    )
    extra_data = CompatibleJSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "social_account"
        unique_together = [("tenant", "provider", "open_id")]
        verbose_name = "社交账号"

    def save(self, *args, **kwargs):
        if self.tenant_id is None and self.user_id:
            self.tenant_id = self.user.tenant_id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.get_provider_display()}:{self.open_id}"


class UserProfile(models.Model):
    GENDER_CHOICES = (
        ("male", "男"),
        ("female", "女"),
        ("other", "其他"),
    )

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="profile", verbose_name="关联用户"
    )

    # 基本信息
    avatar = models.URLField(max_length=512, null=True, blank=True, verbose_name="头像")
    real_name = models.CharField(max_length=64, null=True, blank=True, verbose_name="真实姓名")
    gender = models.CharField(
        max_length=10, choices=GENDER_CHOICES, null=True, blank=True, verbose_name="性别"
    )
    birthday = models.DateField(null=True, blank=True, verbose_name="出生日期")
    id_card = models.CharField(max_length=32, null=True, blank=True, verbose_name="身份证号")
    nationality = models.CharField(max_length=64, null=True, blank=True, verbose_name="国籍")

    # 联系信息
    address = models.CharField(max_length=512, null=True, blank=True, verbose_name="联系地址")
    zip_code = models.CharField(max_length=20, null=True, blank=True, verbose_name="邮政编码")
    emergency_contact = models.CharField(max_length=64, null=True, blank=True, verbose_name="紧急联系人")
    emergency_phone = models.CharField(max_length=20, null=True, blank=True, verbose_name="紧急联系电话")

    # 工作信息
    job_title = models.CharField(max_length=128, null=True, blank=True, verbose_name="职位")
    company = models.CharField(max_length=256, null=True, blank=True, verbose_name="公司")
    employee_id = models.CharField(max_length=64, null=True, blank=True, verbose_name="员工编号")
    hire_date = models.DateField(null=True, blank=True, verbose_name="入职日期")
    work_email = models.EmailField(max_length=128, null=True, blank=True, verbose_name="工作邮箱")
    work_phone = models.CharField(max_length=32, null=True, blank=True, verbose_name="工作电话")

    # 社交信息
    wechat = models.CharField(max_length=64, null=True, blank=True, verbose_name="微信号")
    qq = models.CharField(max_length=32, null=True, blank=True, verbose_name="QQ号")
    weibo = models.CharField(max_length=128, null=True, blank=True, verbose_name="微博账号")

    # 扩展信息
    bio = models.TextField(null=True, blank=True, verbose_name="个人简介")
    interests = models.CharField(max_length=512, null=True, blank=True, verbose_name="兴趣爱好")
    tags = CompatibleJSONField(null=True, blank=True, verbose_name="标签")
    extra_data = CompatibleJSONField(null=True, blank=True, verbose_name="扩展数据")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "user_profile"
        verbose_name = "用户资料"

    def __str__(self):
        return f"Profile of {self.user.username}"


class WeChatWorkAuthState(models.Model):
    """企业微信登录授权 state（一次性、带 TTL）"""
    state = models.CharField(max_length=64, unique=True, verbose_name="内部state")
    app_key = models.CharField(max_length=128, db_index=True, verbose_name="应用AppKey")
    redirect_uri = models.CharField(max_length=512, verbose_name="应用回调地址")
    scope = models.CharField(max_length=64, blank=True, default="", verbose_name="授权scope")
    mode = models.CharField(max_length=32, default="oauth", verbose_name="授权入口 oauth/qr")
    client_state = models.CharField(max_length=256, null=True, blank=True, verbose_name="应用自定义state")
    bind_user_id = models.IntegerField(null=True, blank=True, verbose_name="绑定目标用户ID")
    browser_token_hash = models.CharField(
        max_length=64, null=True, blank=True, verbose_name="浏览器绑定令牌哈希"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    expires_at = models.DateTimeField(db_index=True, verbose_name="过期时间")
    used_at = models.DateTimeField(null=True, blank=True, verbose_name="消费时间")

    class Meta:
        db_table = "accounts_wechat_work_auth_state"
        indexes = [models.Index(fields=["expires_at", "used_at"])]


class WeChatWorkBindTicket(models.Model):
    """UAIS 托管绑定通道票据/会话（一次性、带 TTL、强制二次验证）"""
    VERIFICATION_CHOICES = (
        ("", "未验证"),
        ("password", "密码验证"),
        ("sms", "短信验证"),
        ("degraded", "降级免验证"),
    )

    ticket_hash = models.CharField(max_length=64, unique=True, verbose_name="票据哈希")
    session_hash = models.CharField(
        max_length=64, null=True, blank=True, unique=True, verbose_name="绑定会话哈希"
    )
    app = models.ForeignKey(
        "applications.Application",
        on_delete=models.CASCADE,
        related_name="wechat_work_bind_tickets",
        verbose_name="应用",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="wechat_work_bind_tickets",
        verbose_name="租户",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="wechat_work_bind_tickets",
        verbose_name="用户",
    )
    redirect_uri = models.CharField(max_length=512, verbose_name="应用结果回跳地址")
    bind_code_id = models.IntegerField(
        null=True, blank=True, db_index=True, verbose_name="企业微信绑定码ID"
    )
    scene = models.CharField(max_length=16, default="qr", verbose_name="绑定场景")
    scope = models.CharField(max_length=64, blank=True, default="", verbose_name="授权scope")
    import_phone = models.BooleanField(default=True, verbose_name="导入企业微信手机号")
    client_state = models.CharField(
        max_length=256, null=True, blank=True, verbose_name="应用自定义state"
    )
    verification_method = models.CharField(
        max_length=16,
        choices=VERIFICATION_CHOICES,
        blank=True,
        default="",
        verbose_name="二次验证方式",
    )
    verification_attempts = models.IntegerField(default=0, verbose_name="验证失败次数")
    verified_at = models.DateTimeField(null=True, blank=True, verbose_name="二次验证通过时间")
    auth_state = models.CharField(
        max_length=64, null=True, blank=True, db_index=True, verbose_name="企业微信授权state"
    )
    ticket_used_at = models.DateTimeField(null=True, blank=True, verbose_name="票据换取会话时间")
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name="完成时间")
    result_status = models.CharField(
        max_length=16, blank=True, default="", verbose_name="绑定结果"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    expires_at = models.DateTimeField(db_index=True, verbose_name="过期时间")

    class Meta:
        db_table = "accounts_wechat_work_bind_ticket"
        indexes = [models.Index(fields=["expires_at", "completed_at"])]
        verbose_name = "企业微信托管绑定票据"


class WeChatWorkPendingLogin(models.Model):
    """企业微信登录未绑定账号时的临时凭证（一次性、短 TTL）"""
    token_hash = models.CharField(max_length=64, unique=True, verbose_name="临时凭证哈希")
    browser_token_hash = models.CharField(
        max_length=64, null=True, blank=True, verbose_name="浏览器绑定令牌哈希"
    )
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE,
        related_name="wechat_work_pending_logins", verbose_name="租户",
    )
    app = models.ForeignKey(
        "applications.Application", on_delete=models.CASCADE,
        related_name="wechat_work_pending_logins", verbose_name="应用",
    )
    identity_type = models.CharField(max_length=16, verbose_name="身份类型")
    identity_value = models.CharField(max_length=128, verbose_name="身份值")
    corpid = models.CharField(max_length=64, blank=True, default="", verbose_name="企业ID")
    scope = models.CharField(max_length=64, blank=True, default="", verbose_name="授权scope")
    login_mode = models.CharField(max_length=32, blank=True, default="", verbose_name="登录模式")
    detail = CompatibleJSONField(null=True, blank=True, default=dict, verbose_name="企微用户详情")
    mobile = models.CharField(max_length=32, null=True, blank=True, verbose_name="手机号")
    redirect_uri = models.CharField(max_length=512, verbose_name="业务回跳地址")
    client_state = models.CharField(
        max_length=256, null=True, blank=True, verbose_name="应用自定义state"
    )
    flow = models.CharField(max_length=16, default="hosted", verbose_name="登录流程来源")
    expires_at = models.DateTimeField(db_index=True, verbose_name="过期时间")
    used_at = models.DateTimeField(null=True, blank=True, verbose_name="使用时间")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        db_table = "accounts_wechat_work_pending_login"
        indexes = [models.Index(fields=["expires_at", "used_at"])]
        verbose_name = "企业微信登录待选择账号凭证"


class WeChatWorkPendingBind(models.Model):
    """企业微信自助绑定待确认凭证（一次性、短 TTL）"""
    token_hash = models.CharField(max_length=64, unique=True, verbose_name="确认凭证哈希")
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE,
        related_name="wechat_work_pending_binds", verbose_name="租户",
    )
    app = models.ForeignKey(
        "applications.Application", on_delete=models.CASCADE,
        related_name="wechat_work_pending_binds", verbose_name="应用",
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE,
        related_name="wechat_work_pending_binds", verbose_name="用户",
    )
    identity = CompatibleJSONField(default=dict, verbose_name="企微身份信息")
    scope = models.CharField(max_length=64, blank=True, default="", verbose_name="授权scope")
    login_mode = models.CharField(max_length=32, blank=True, default="", verbose_name="授权模式")
    redirect_uri = models.CharField(max_length=512, verbose_name="业务回跳地址")
    client_state = models.CharField(
        max_length=256, null=True, blank=True, verbose_name="应用自定义state"
    )
    expires_at = models.DateTimeField(db_index=True, verbose_name="过期时间")
    used_at = models.DateTimeField(null=True, blank=True, verbose_name="使用时间")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        db_table = "accounts_wechat_work_pending_bind"
        indexes = [models.Index(fields=["expires_at", "used_at"])]
        verbose_name = "企业微信自助绑定待确认凭证"


class WeChatWorkTokenExchange(models.Model):
    """企业微信登录一次性交换码（短 TTL，结果加密存储）"""
    code_hash = models.CharField(max_length=64, unique=True, verbose_name="交换码哈希")
    app = models.ForeignKey(
        "applications.Application", on_delete=models.CASCADE,
        related_name="wechat_work_token_exchanges", verbose_name="应用",
    )
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE,
        related_name="wechat_work_token_exchanges", verbose_name="租户",
    )
    result_cipher = models.TextField(verbose_name="加密登录结果")
    expires_at = models.DateTimeField(db_index=True, verbose_name="过期时间")
    used_at = models.DateTimeField(null=True, blank=True, verbose_name="使用时间")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        db_table = "accounts_wechat_work_token_exchange"
        indexes = [models.Index(fields=["expires_at", "used_at"])]
        verbose_name = "企业微信登录交换码"
