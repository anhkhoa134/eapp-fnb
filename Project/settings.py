import os
import importlib.util
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env_file(env_file: Path):
    if not env_file.exists():
        return
    for raw_line in env_file.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env(key, default=None, cast=str):
    value = os.environ.get(key)
    if value is None:
        return default
    if cast is bool:
        return value.strip().lower() in {'1', 'true', 'yes', 'on'}
    if cast is int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    if cast is list:
        return [item.strip() for item in value.split(',') if item.strip()]
    return value


_load_env_file(BASE_DIR / 'Project' / '.env')

ENVIRONMENT = env('ENVIRONMENT', default='dev').strip().lower()
if ENVIRONMENT not in {'dev', 'prod'}:
    ENVIRONMENT = 'dev'

DEBUG = env('DEBUG', default=(ENVIRONMENT == 'dev'), cast=bool)
SECRET_KEY = env('SECRET_KEY', default='django-insecure-change-me')
ALLOWED_HOSTS = env('ALLOWED_HOSTS', default=['127.0.0.1', 'localhost'], cast=list)
CSRF_TRUSTED_ORIGINS = env('CSRF_TRUSTED_ORIGINS', default=[], cast=list)

REAL_ADMIN_PATH = env('REAL_ADMIN_PATH', default='admin').strip().strip('/')
if not REAL_ADMIN_PATH:
    REAL_ADMIN_PATH = 'admin'
REAL_ADMIN_PATH = f'{REAL_ADMIN_PATH}/'

# Mật khẩu đặt lại khi phục hồi tenant demo từ Jazzmin (App_Core.admin_views).
DEMO_SEED_DEFAULT_PASSWORD = env('DEMO_SEED_DEFAULT_PASSWORD', default='123456')
# Doanh nghiệp demo (tài khoản hiện ở trang đăng nhập); `manage.py reset_demo_data` xoá sạch và seed lại.
DEMO_TENANT_SLUG = 'demo'
# Site công khai có tenant demo (App_Core/demo.py): hiện tài khoản demo ở trang đăng nhập, khoá đổi mật khẩu/email/
# vai trò/trạng thái của các tài khoản dùng chung, không gửi email đặt lại mật khẩu cho chúng.
DEMO_MODE = env('DEMO_MODE', default=False, cast=bool)

# Số Zalo hiển thị ở trang Tài khoản để doanh nghiệp liên hệ nâng cấp gói.
SUBSCRIPTION_CONTACT_ZALO = env('SUBSCRIPTION_CONTACT_ZALO', default='0707080405')


def env_required(key):
    value = env(key, default='').strip()
    if not value:
        raise ImproperlyConfigured(f'Missing required environment variable: {key}')
    return value

INSTALLED_APPS = [
    'App_Billing.apps.BillingConfig',
    *(['jazzmin'] if importlib.util.find_spec('jazzmin') else []),
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'daphne',
    'django.contrib.staticfiles',
    'channels',
    'App_Core',
    'App_Accounts',
    'App_Tenant',
    'App_Catalog',
    'App_Sales',
    'App_Quanly',
    'App_Public',
    'App_Control',
]

JAZZMIN_SETTINGS = {
    'site_title': 'eApp FnB Admin',
    'site_header': 'eApp FnB Control Center',
    'site_brand': 'eApp FnB',
    'welcome_sign': 'Superadmin quản trị doanh nghiệp và hệ thống',
    'copyright': 'eApp FnB',
    'show_ui_builder': False,
    'order_with_respect_to': [
        'App_Tenant',
        'App_Accounts',
        'App_Catalog',
        'App_Sales',
        'App_Quanly',
        'App_Public',
    ],
    'topmenu_links': [
        {'name': 'POS', 'url': 'App_Sales:pos'},
        {'name': 'Dashboard quản lý', 'url': 'App_Quanly:dashboard'},
        {'name': 'Phục hồi dữ liệu demo', 'url': f'/{REAL_ADMIN_PATH}demo-seed-reset/'},
        {'app': 'App_Tenant'},
    ],
    'icons': {
        'auth': 'fas fa-users-cog',
        'App_Accounts.User': 'fas fa-user-shield',
        'App_Tenant.Tenant': 'fas fa-building',
        'App_Tenant.SubscriptionPlan': 'fas fa-layer-group',
        'App_Tenant.Store': 'fas fa-store',
        'App_Tenant.UserStoreAccess': 'fas fa-key',
        'App_Catalog.Category': 'fas fa-layer-group',
        'App_Catalog.Product': 'fas fa-mug-hot',
        'App_Catalog.Topping': 'fas fa-plus-circle',
        'App_Sales.Order': 'fas fa-receipt',
        'App_Sales.Customer': 'fas fa-user-tag',
        'App_Sales.Promotion': 'fas fa-tags',
        'App_Sales.DiningTable': 'fas fa-table',
    },
}

MIDDLEWARE = [
    'Project.health.HealthCheckMiddleware',
    'django.middleware.security.SecurityMiddleware',
    # CSP + Permissions-Policy (báo cáo QA 29/10/2026, BUG-20).
    'App_Core.security_headers.SecurityHeadersMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # Trước CommonMiddleware để APPEND_SLASH (404→301) chạy trước khi đổi 404→redirect.
    'App_Core.middleware.NotFoundRedirectMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    # Giữ request hiện tại cho nhật ký thao tác (App_Core.audit).
    'App_Core.audit.AuditContextMiddleware',
    # Chặn POS / quản lý khi doanh nghiệp bị tắt hoặc hết hạn gói.
    'App_Core.middleware.TenantAccessMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'Project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'App_Core.context_processors.core_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'Project.wsgi.application'
ASGI_APPLICATION = 'Project.asgi.application'

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            'hosts': [env('REDIS_URL', default='redis://127.0.0.1:6379')],
        },
    }
}

if ENVIRONMENT == 'prod':
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': env_required('POSTGRES_DB'),
            'USER': env_required('POSTGRES_USER'),
            'PASSWORD': env_required('POSTGRES_PASSWORD'),
            'HOST': env_required('POSTGRES_HOST'),
            'PORT': env_required('POSTGRES_PORT'),
            'CONN_MAX_AGE': env('POSTGRES_CONN_MAX_AGE', default=60, cast=int),
        }
    }
else:
    use_postgres_in_dev = bool(env('POSTGRES_DB', default='').strip())
    if use_postgres_in_dev:
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.postgresql',
                'NAME': env('POSTGRES_DB', default='project_db'),
                'USER': env('POSTGRES_USER', default='postgres'),
                'PASSWORD': env('POSTGRES_PASSWORD', default=''),
                'HOST': env('POSTGRES_HOST', default='127.0.0.1'),
                'PORT': env('POSTGRES_PORT', default='5432'),
                'CONN_MAX_AGE': env('POSTGRES_CONN_MAX_AGE', default=60, cast=int),
            }
        }
    else:
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': env('SQLITE_NAME', default=BASE_DIR / 'db.sqlite3'),
            }
        }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'vi'
TIME_ZONE = 'Asia/Ho_Chi_Minh'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    # not Manifest: PWA manifest/tests use the plain icon names (production served unhashed files)
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
}
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
AUTH_USER_MODEL = 'App_Accounts.User'

LOGIN_URL = 'App_Accounts:login'
LOGIN_REDIRECT_URL = 'App_Sales:pos'
LOGOUT_REDIRECT_URL = 'App_Accounts:login'

# Chống brute-force: sai LOGIN_FAILURE_LIMIT lần (cùng username + IP) thì khoá LOGIN_LOCKOUT_MINUTES phút.
LOGIN_FAILURE_LIMIT = env('LOGIN_FAILURE_LIMIT', default=5, cast=int)
LOGIN_LOCKOUT_MINUTES = env('LOGIN_LOCKOUT_MINUTES', default=15, cast=int)
# Chỉ bật khi chạy sau Nginx có `proxy_set_header X-Real-IP $remote_addr;` (xem docs/setup/6_production_env.md).
LOGIN_TRUST_X_REAL_IP = env('LOGIN_TRUST_X_REAL_IP', default=(ENVIRONMENT == 'prod'), cast=bool)
# Chống dò mật khẩu rải trên nhiều username: 1 IP sai quá số lần này trong LOGIN_LOCKOUT_MINUTES phút thì chặn IP.
LOGIN_IP_FAILURE_LIMIT = env('LOGIN_IP_FAILURE_LIMIT', default=30, cast=int)
# Chống spam đăng ký: tối đa SIGNUP_LIMIT_PER_IP tài khoản / IP trong SIGNUP_WINDOW_HOURS giờ.
SIGNUP_LIMIT_PER_IP = env('SIGNUP_LIMIT_PER_IP', default=5, cast=int)
SIGNUP_WINDOW_HOURS = env('SIGNUP_WINDOW_HOURS', default=24, cast=int)
# Quên mật khẩu: tối đa PASSWORD_RESET_LIMIT_PER_IP yêu cầu / IP / giờ.
PASSWORD_RESET_LIMIT_PER_IP = env('PASSWORD_RESET_LIMIT_PER_IP', default=5, cast=int)

# Email (dùng cho Quên mật khẩu). Không đặt EMAIL_HOST thì in email ra console
# và ẩn chức năng Quên mật khẩu ngoài môi trường dev.
EMAIL_HOST = env('EMAIL_HOST', default='')
EMAIL_PORT = env('EMAIL_PORT', default=587, cast=int)
EMAIL_HOST_USER = env('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = env('EMAIL_USE_TLS', default=True, cast=bool)
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL', default='eApp F&B <no-reply@eapp.vn>')
EMAIL_BACKEND = (
    'django.core.mail.backends.smtp.EmailBackend'
    if EMAIL_HOST
    else 'django.core.mail.backends.console.EmailBackend'
)
PASSWORD_RESET_ENABLED = bool(EMAIL_HOST) or ENVIRONMENT == 'dev'
# Link đặt lại mật khẩu hết hạn sau 2 giờ (giống eApp ERP).
PASSWORD_RESET_TIMEOUT = 2 * 60 * 60
# Tài khoản tự đăng ký phải bấm link kích hoạt trong email (giống eApp ERP SAAS-08). Mặc định bật khi có SMTP.
SIGNUP_REQUIRE_EMAIL_VERIFICATION = env('SIGNUP_REQUIRE_EMAIL_VERIFICATION', default=bool(EMAIL_HOST), cast=bool)
SIGNUP_VERIFY_MAX_AGE = 3 * 24 * 60 * 60
# Giao diện email tài khoản (App_Accounts/account_emails.py, templates/emails/).
EMAIL_BRAND = {
    # Email dùng "eApp F&B": Gmail lặng lẽ bỏ thư quên mật khẩu có chữ "eApp FnB" (kiểm thử 10/11/2026).
    'name': 'eApp F&B',
    'tagline': 'Quản lý quán ăn, cà phê, nhà hàng',
    'slogan': 'Gọi món nhanh • Quản lý bàn • Báo cáo tức thì',
    'logo_path': '/static/images/logo/eapp.webp',
    'site_url': 'https://fnb.eapp.vn',
}

SECURE_CONTENT_TYPE_NOSNIFF = True
# Tên cookie riêng của FnB: cookie không phân biệt cổng, nên các project Django khác chạy dev ở
# 127.0.0.1:<cổng khác> dùng tên mặc định `sessionid` / `csrftoken` sẽ đè phiên đăng nhập của nhau.
SESSION_COOKIE_NAME = env('SESSION_COOKIE_NAME', default='eappfnb_sessionid')
CSRF_COOKIE_NAME = env('CSRF_COOKIE_NAME', default='eappfnb_csrftoken')
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SECURE_REFERRER_POLICY = 'same-origin'
X_FRAME_OPTIONS = 'DENY'

SECURE_SSL_REDIRECT = env('SECURE_SSL_REDIRECT', default=(ENVIRONMENT == 'prod'), cast=bool)
SECURE_HSTS_SECONDS = env(
    'SECURE_HSTS_SECONDS',
    default=(31536000 if ENVIRONMENT == 'prod' else 0),
    cast=int,
)

if ENVIRONMENT == 'prod':
    if SECRET_KEY == 'django-insecure-change-me':
        raise ImproperlyConfigured('SECRET_KEY must be set in production.')
    if not ALLOWED_HOSTS:
        raise ImproperlyConfigured('ALLOWED_HOSTS must be set in production.')

    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_SECONDS > 0
    SECURE_HSTS_PRELOAD = SECURE_HSTS_SECONDS > 0
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
else:
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False
    SECURE_HSTS_INCLUDE_SUBDOMAINS = False
    SECURE_HSTS_PRELOAD = False

LOG_LEVEL = env('LOG_LEVEL', default='INFO').upper()
LOGS_DIR = BASE_DIR / 'logs'
LOGS_DIR.mkdir(parents=True, exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '%(asctime)s | %(levelname)s | %(name)s | %(message)s',
        },
        'simple': {
            'format': '%(levelname)s %(name)s %(message)s',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
        'recent_error_file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOGS_DIR / 'recent-errors.log'),
            'maxBytes': 5 * 1024 * 1024, # 5MB
            'backupCount': 1,
            'encoding': 'utf-8',
            'level': 'ERROR',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console', 'recent_error_file'],
        'level': LOG_LEVEL,
    },
    'loggers': {
        'django.request': {
            'handlers': ['recent_error_file'],
            'level': 'ERROR',
            'propagate': False,
        },
    },
}

# Subscription requests are independent of payment-provider adapters.
BILLING_APPLICATION = 'fnb'
BILLING_ACCOUNT_MODEL = 'App_Tenant.Tenant'
BILLING_REFERENCE_PREFIX = 'FNB'

# SePay — tự xác nhận chuyển khoản gói dịch vụ (App_Billing/sepay.py, webhook /accounts/billing/sepay/webhook/).
# Dùng chung tài khoản SePay/ngân hàng nhận tiền với ecom_final; mỗi app một webhook + HMAC secret riêng (Live).
# Thiếu SECRET/ACCOUNT/BANK_CODE -> tắt hẳn: không hiện QR, webhook trả 404, vẫn duyệt tay như cũ.
SEPAY_WEBHOOK_HMAC_SECRET = os.environ.get('SEPAY_WEBHOOK_HMAC_SECRET', '').strip()
SEPAY_BANK_ACCOUNT = os.environ.get('SEPAY_BANK_ACCOUNT', '').strip()
SEPAY_BANK_CODE = os.environ.get('SEPAY_BANK_CODE', '').strip()  # mã ngân hàng của qr.sepay.vn, vd: vietinbank, mbbank
SEPAY_ACCOUNT_HOLDER = os.environ.get('SEPAY_ACCOUNT_HOLDER', '').strip()
BILLING_PAYMENT_PROVIDERS = ('sepay',) if (SEPAY_WEBHOOK_HMAC_SECRET and SEPAY_BANK_ACCOUNT and SEPAY_BANK_CODE) else ()

# eapp-hub (hub.eapp.vn) đọc số liệu qua /internal/control/v1/ (App_Control). Trống = tắt hẳn (404).
CONTROL_HMAC_SECRET = os.environ.get('CONTROL_HMAC_SECRET', '')

# Sentry: gửi lỗi 500 và lỗi task Celery lên Sentry để biết trước khi khách báo.
# Không có SENTRY_DSN thì tắt hẳn (dev/test/CI). Không gửi dữ liệu cá nhân (send_default_pii=False).
# Tracing mặc định tắt (SENTRY_TRACES_SAMPLE_RATE=0) để không tốn hạn mức gói Free.
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
if SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=os.environ.get("SENTRY_ENVIRONMENT", ENVIRONMENT),
        release=os.environ.get("SOURCE_COMMIT") or None,  # Coolify truyền khi bật "Include Source Commit in Build"
        send_default_pii=False,
        traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0")),
    )
