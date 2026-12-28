import os
import pymysql
from pathlib import Path
from dotenv import load_dotenv

pymysql.version_info = (1, 4, 6)
pymysql.install_as_MySQLdb()

load_dotenv()

if os.getenv('DB_ENGINE', '').startswith('django.db.backends.mysql'):
    from django.db.backends.mysql.base import DatabaseWrapper
    DatabaseWrapper.data_types['DateTimeField'] = 'datetime'
    DatabaseWrapper.data_types['TimeField'] = 'time'
    DatabaseWrapper.data_types['JSONField'] = 'longtext'

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'dev-secret-key-change-in-production')
DEBUG = os.getenv('DJANGO_DEBUG', 'True').lower() == 'true'
ALLOWED_HOSTS = os.getenv('ALLOWED_HOSTS', '*').split(',')

MOCK_ENABLED = os.getenv('MOCK_ENABLED', 'False').lower() == 'true'

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'corsheaders',
    'apps.accounts',
    'apps.users',
    'apps.applications',
    'apps.rbac',
    'apps.audit',
    'apps.openapi',
    'apps.admin_panel',
    'apps.oauth2',
    'apps.tags',
    'apps.invites',
    'apps.saas',
]

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

MIDDLEWARE = [
    'middlewares.dynamic_cors.DynamicCorsMiddleware',
    'middlewares.api_exception.ApiExceptionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'middlewares.rate_limit.RateLimitMiddleware',
    'middlewares.app_auth.AppAuthenticationMiddleware',
    'middlewares.token_auth.TokenAuthenticationMiddleware',
    'middlewares.admin_auth.AdminAuthenticationMiddleware',
    'middlewares.permission.PermissionMiddleware',
    'middlewares.audit_log.AuditLogMiddleware',
    'middlewares.api_stat.ApiStatMiddleware',
]

ROOT_URLCONF = 'config.urls'

DATABASES = {
    'default': {
        'ENGINE': os.getenv('DB_ENGINE', 'django.db.backends.mysql'),
        'NAME': os.getenv('DB_NAME', 'unified_auth'),
        'USER': os.getenv('DB_USER', 'root'),
        'PASSWORD': os.getenv('DB_PASSWORD', ''),
        'HOST': os.getenv('DB_HOST', '127.0.0.1'),
        'PORT': os.getenv('DB_PORT', '3306'),
        'OPTIONS': {
            'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
            'charset': 'utf8',
        },
    }
}

if os.getenv('DB_ENGINE', 'mysql') == 'sqlite':
    DATABASES['default'] = {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': os.getenv('DB_NAME', ':memory:'),
    }

REDIS_URL = os.getenv('REDIS_URL', '')
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        }
    }

# 企业微信登录回调地址（企业微信后台可信域名/授权回调域需与此一致）
WECHAT_WORK_CALLBACK_URL = os.getenv('WECHAT_WORK_CALLBACK_URL', '')
# 企业微信托管绑定通道回调地址（留空时自动取 WECHAT_WORK_CALLBACK_URL 同域或当前站点地址）
WECHAT_WORK_BIND_CALLBACK_URL = os.getenv('WECHAT_WORK_BIND_CALLBACK_URL', '')

REST_FRAMEWORK = {
    'DEFAULT_RENDERER_CLASSES': ['rest_framework.renderers.JSONRenderer'],
    'DEFAULT_PARSER_CLASSES': ['rest_framework.parsers.JSONParser'],
    'DEFAULT_AUTHENTICATION_CLASSES': ['common.auth.MiddlewareUserAuthentication'],
    'EXCEPTION_HANDLER': 'common.response.exception_handler',
    'UNAUTHENTICATED_USER': None,
}

CORS_ALLOW_ALL_ORIGINS = DEBUG
# 允许跨域请求携带 Cookie/凭据：DEBUG 下 CORS_ALLOW_ALL_ORIGINS 会输出 "*"，
# 若同时缺少 Access-Control-Allow-Credentials，浏览器会拦截带 credentials 的跨域请求（表现为 request:fail）
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOWED_ORIGINS = (
    [origin.strip() for origin in os.getenv('CORS_ALLOWED_ORIGINS', '').split(',') if origin.strip()]
    if not DEBUG else []
)

AUTH_USER_MODEL = 'accounts.User'

# username 仅租户内唯一，使用多租户认证后端（同名用户按租户区分）
AUTHENTICATION_BACKENDS = ['common.auth_backends.TenantModelBackend']

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'static'

STATICFILES_DIRS = [
    BASE_DIR / 'apps/admin_panel/static',
]

# 生产环境 DEBUG=False 时由 WhiteNoise 直接提供 /static/ 静态文件，
# 不依赖 Nginx 静态目录配置；开启 finders 兼容未执行 collectstatic 的部署包。
WHITENOISE_USE_FINDERS = True

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

USE_TZ = False

JWT_ACCESS_TOKEN_EXPIRE_MINUTES = 120
JWT_REFRESH_TOKEN_EXPIRE_DAYS = 30

JWT_SECRET_KEY = os.getenv('JWT_SECRET_KEY')
if not JWT_SECRET_KEY:
    if not DEBUG:
        raise ValueError("JWT_SECRET_KEY environment variable must be set in production")
    import secrets
    JWT_SECRET_KEY = secrets.token_urlsafe(64)

# ==================== 敏感字段加密与 Token 安全 ====================
FIELD_ENCRYPTION_KEY = os.getenv('FIELD_ENCRYPTION_KEY', '')
if not FIELD_ENCRYPTION_KEY:
    if not DEBUG:
        raise ValueError("FIELD_ENCRYPTION_KEY environment variable must be set in production")
    # 仅开发/测试环境使用的固定测试密钥（64 位 hex，32 字节）
    FIELD_ENCRYPTION_KEY = '5a' * 32

# 旧 Token（无 token_type/jti）宽限秒数，默认 0 表示严格失效
TOKEN_LEGACY_GRACE_SECONDS = int(os.getenv('TOKEN_LEGACY_GRACE_SECONDS', '0'))
# 是否允许本地缓存承载撤销/重放等安全状态（生产环境必须为 False）
ALLOW_LOCAL_SECURITY_CACHE = os.getenv(
    'ALLOW_LOCAL_SECURITY_CACHE', 'true' if DEBUG else 'false'
).lower() == 'true'

# ==================== 企业微信自托管二维码登录 ====================
WECHAT_WORK_JS_SDK_URL = os.getenv(
    'WECHAT_WORK_JS_SDK_URL',
    'https://wwcdn.weixin.qq.com/node/wework/wwopen/js/wwLogin-1.2.4.js',
)
# 仅允许企业微信官方 JS SDK 地址，防止加载外域脚本
import re as _re
if not _re.match(
    r'^https://wwcdn\.weixin\.qq\.com/node/wework/wwopen/js/wwLogin-[0-9A-Za-z.\-]+\.js$',
    WECHAT_WORK_JS_SDK_URL,
):
    raise ValueError("WECHAT_WORK_JS_SDK_URL 必须是企业微信官方 HTTPS JS SDK 地址")
WECHAT_WORK_TRANSIENT_REFRESH_TOKEN_EXPIRE_SECONDS = int(
    os.getenv('WECHAT_WORK_TRANSIENT_REFRESH_TOKEN_EXPIRE_SECONDS', '7200')
)
WECHAT_WORK_REQUEST_NONCE_TTL_SECONDS = 600
WECHAT_WORK_RATE_LIMIT_WINDOW_SECONDS = 60
WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT = int(os.getenv('WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT', '60'))
WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT = int(os.getenv('WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT', '30'))
WECHAT_WORK_BIND_TICKET_RATE_LIMIT = int(os.getenv('WECHAT_WORK_BIND_TICKET_RATE_LIMIT', '30'))

# 统一日志脱敏，避免 Secret/Token 进入日志
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'redaction': {'()': 'common.logging_filters.RedactionFilter'},
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'filters': ['redaction'],
        },
    },
    'root': {
        'handlers': ['console'],
        'level': os.getenv('LOG_LEVEL', 'INFO'),
    },
    'loggers': {
        'apps': {
            'level': 'DEBUG' if DEBUG else os.getenv('LOG_LEVEL', 'INFO'),
            'propagate': True,
        },
    },
}

# ==================== 短信限频策略 ====================
SMS_PHONE_COOLDOWN_SECONDS = int(os.getenv('SMS_PHONE_COOLDOWN_SECONDS', '60'))
SMS_PHONE_DAILY_LIMIT = int(os.getenv('SMS_PHONE_DAILY_LIMIT', '50'))
SMS_IP_RATE_PER_MINUTE = int(os.getenv('SMS_IP_RATE_PER_MINUTE', '10'))

# ==================== API限流策略 ====================
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv('RATE_LIMIT_WINDOW_SECONDS', '60'))
RATE_LIMIT_IP_DEFAULT = int(os.getenv('RATE_LIMIT_IP_DEFAULT', '60'))
RATE_LIMIT_APP_DEFAULT = int(os.getenv('RATE_LIMIT_APP_DEFAULT', '1000'))

# 邀请码注册防刷（V_1.7）：单 IP 每分钟注册尝试上限 / 单码每日成功注册上限
INVITE_REGISTER_IP_LIMIT_PER_MINUTE = int(os.getenv('INVITE_REGISTER_IP_LIMIT_PER_MINUTE', '3'))
INVITE_REGISTER_CODE_DAILY_LIMIT = int(os.getenv('INVITE_REGISTER_CODE_DAILY_LIMIT', '20'))


def _env_bool(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('true', '1', 'yes', 'on')


def _env_list(name, default):
    raw = os.getenv(name)
    if raw is None:
        return list(default)
    return [item.strip() for item in raw.split(',') if item.strip()]


# ==================== 开放注册免费 SaaS ====================
# 开放注册总开关（私有部署默认关闭，保持既有行为不变）
SAAS_SIGNUP_ENABLED = _env_bool('SAAS_SIGNUP_ENABLED', False)
# 可用通道：email 恒启用；sms 仅在平台短信配置可用时生效
SAAS_SIGNUP_CHANNELS = _env_list('SAAS_SIGNUP_CHANNELS', ['email', 'sms'])
SAAS_SIGNUP_CAPTCHA_ENABLED = _env_bool('SAAS_SIGNUP_CAPTCHA_ENABLED', False)

# 注册验证码与限频
SAAS_SIGNUP_CODE_TTL_SECONDS = int(os.getenv('SAAS_SIGNUP_CODE_TTL_SECONDS', '600'))
SAAS_SIGNUP_CODE_COOLDOWN_SECONDS = int(os.getenv('SAAS_SIGNUP_CODE_COOLDOWN_SECONDS', '60'))
SAAS_SIGNUP_CODE_DAILY_LIMIT = int(os.getenv('SAAS_SIGNUP_CODE_DAILY_LIMIT', '10'))
SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT = int(os.getenv('SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT', '10'))
SAAS_SIGNUP_CODE_MAX_ATTEMPTS = int(os.getenv('SAAS_SIGNUP_CODE_MAX_ATTEMPTS', '5'))
SAAS_SIGNUP_IP_DAILY_LIMIT = int(os.getenv('SAAS_SIGNUP_IP_DAILY_LIMIT', '3'))
SAAS_SIGNUP_DAILY_SMS_TOTAL = int(os.getenv('SAAS_SIGNUP_DAILY_SMS_TOTAL', '1000'))

# 保留 slug
SAAS_RESERVED_SLUGS = _env_list('SAAS_RESERVED_SLUGS', [
    'platform', 'default', 'admin', 'www', 'api', 'oauth',
    'superadmin', 'system', 'root', 'support', 'mail', 'static', 'media',
])

# 免费版租户配额（均可在 .env 覆盖；API 调用量与租户日短信量一期仅统计展示）
SAAS_FREE_MAX_APPS = int(os.getenv('SAAS_FREE_MAX_APPS', '3'))
SAAS_FREE_MAX_USERS = int(os.getenv('SAAS_FREE_MAX_USERS', '100'))
SAAS_FREE_DAILY_API_CALLS = int(os.getenv('SAAS_FREE_DAILY_API_CALLS', '100000'))
SAAS_FREE_DAILY_SMS = int(os.getenv('SAAS_FREE_DAILY_SMS', '20'))

# 平台协议与隐私政策
PLATFORM_TERMS_VERSION = os.getenv('PLATFORM_TERMS_VERSION', 'v1.0')
PLATFORM_TERMS_URL = os.getenv('PLATFORM_TERMS_URL', '/terms')
PLATFORM_PRIVACY_URL = os.getenv('PLATFORM_PRIVACY_URL', '/privacy')

# 平台邮件（注册邮箱确认必需）
EMAIL_HOST = os.getenv('EMAIL_HOST', '')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '25'))
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = _env_bool('EMAIL_USE_TLS', False)
EMAIL_FROM_NAME = os.getenv('EMAIL_FROM_NAME', 'UAIS')
