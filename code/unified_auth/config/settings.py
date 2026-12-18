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
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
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

REST_FRAMEWORK = {
    'DEFAULT_RENDERER_CLASSES': ['rest_framework.renderers.JSONRenderer'],
    'DEFAULT_PARSER_CLASSES': ['rest_framework.parsers.JSONParser'],
    'DEFAULT_AUTHENTICATION_CLASSES': ['common.auth.MiddlewareUserAuthentication'],
    'EXCEPTION_HANDLER': 'common.response.exception_handler',
    'UNAUTHENTICATED_USER': None,
}

CORS_ALLOW_ALL_ORIGINS = DEBUG
CORS_ALLOWED_ORIGINS = os.getenv('CORS_ALLOWED_ORIGINS', '').split(',') if not DEBUG else []

AUTH_USER_MODEL = 'accounts.User'

# username 仅租户内唯一，使用多租户认证后端（同名用户按租户区分）
AUTHENTICATION_BACKENDS = ['common.auth_backends.TenantModelBackend']

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'static'

STATICFILES_DIRS = [
    BASE_DIR / 'apps/admin_panel/static',
]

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
