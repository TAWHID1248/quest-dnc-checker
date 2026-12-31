from pathlib import Path
from decouple import config
import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = config('SECRET_KEY')
DEBUG = config('DEBUG', default=False, cast=bool)
ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='localhost,.railway.app,0.0.0.0,127.0.0.1,app.checkdnc.net').split(',')

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Third-party
    'django_celery_beat',
    'django_celery_results',
    'anymail',
    # Local apps
    'accounts',
    'agents',
    'scrubber',
    'verifier',
    'billing',
    'support',
    'admin_panel',
    'dnc_master',
    'appsumo',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'quest_dnc.urls'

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
                'quest_dnc.context_processors.dnc_last_updated',
                'quest_dnc.context_processors.google_auth',
                'quest_dnc.context_processors.verification',
            ],
        },
    },
]

WSGI_APPLICATION = 'quest_dnc.wsgi.application'

# Database
_database_url = config('DATABASE_URL', default='')
if _database_url:
    DATABASES = {
        'default': dj_database_url.parse(
            _database_url,
            conn_max_age=0,
        )
    }
    DATABASES['default'].setdefault('OPTIONS', {})['connect_timeout'] = 10
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': config('DB_NAME', default='quest_dnc'),
            'USER': config('DB_USER', default='postgres'),
            'PASSWORD': config('DB_PASSWORD', default=''),
            'HOST': config('DB_HOST', default='localhost'),
            'PORT': config('DB_PORT', default='5432'),
            'OPTIONS': {'connect_timeout': 10},
        }
    }

# Auth
AUTH_USER_MODEL = 'accounts.CustomUser'
LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/dashboard/'
LOGOUT_REDIRECT_URL = '/accounts/login/'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'America/New_York'
USE_I18N = True
USE_TZ = True

# Static / Media
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

# Cloud storage — use S3-compatible bucket when env vars are set
_AWS_BUCKET = config('AWS_STORAGE_BUCKET_NAME', default='')
if _AWS_BUCKET:
    DEFAULT_FILE_STORAGE = 'storages.backends.s3boto3.S3Boto3Storage'
    AWS_STORAGE_BUCKET_NAME = _AWS_BUCKET
    AWS_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID', default='')
    AWS_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY', default='')
    AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', default='us-east-1')
    _s3_endpoint = config('AWS_S3_ENDPOINT_URL', default='')
    if _s3_endpoint:
        AWS_S3_ENDPOINT_URL = _s3_endpoint
    AWS_S3_FILE_OVERWRITE = False
    AWS_DEFAULT_ACL = None
    AWS_S3_OBJECT_PARAMETERS = {'CacheControl': 'max-age=86400'}
    AWS_QUERYSTRING_AUTH = True
    AWS_QUERYSTRING_EXPIRE = 3600
    MEDIA_URL = f'https://{_AWS_BUCKET}.s3.{AWS_S3_REGION_NAME}.amazonaws.com/'
else:
    MEDIA_URL = '/media/'
    MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Celery — Railway provides REDIS_URL; use it as fallback if specific vars not set
_redis_url = config('REDIS_URL', default='redis://localhost:6379/0')
CELERY_BROKER_URL    = config('CELERY_BROKER_URL',    default=_redis_url)
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default=_redis_url)
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'
CELERY_RESULT_EXTENDED = True

from celery.schedules import crontab  # noqa: E402
CELERY_BEAT_SCHEDULE = {
    'expire-promo-codes-hourly': {
        'task': 'agents.tasks.expire_promo_codes',
        'schedule': crontab(minute=0),  # top of every hour
    },
    'poll-verify-jobs': {
        'task': 'verifier.tasks.poll_open_jobs',
        'schedule': 20.0,
        'options': {'expires': 20},     # do not pile up while the worker is down
    },
    'recheck-crypto-payments': {
        'task': 'billing.tasks.recheck_crypto_payments',
        'schedule': 600.0,
        'options': {'expires': 600},
    },
    'check-checknumber-balance': {
        'task': 'verifier.tasks.check_balance',
        'schedule': crontab(minute=30),
    },
}

# Cache
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': config('REDIS_URL', default='redis://localhost:6379/0'),
        'OPTIONS': {
            'socket_connect_timeout': 5,
            'socket_timeout': 5,
            'retry_on_timeout': True,
            'health_check_interval': 30,
        },
    }
}

# Email — console for dev; set EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
# for production. Brevo SMTP: EMAIL_HOST_USER is your Brevo SMTP login
# (e.g. 8xxxxx001@smtp-brevo.com), EMAIL_HOST_PASSWORD is your Brevo SMTP key.
EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = config('EMAIL_HOST', default='smtp-relay.brevo.com')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='noreply@checkdnc.net')
EMAIL_TIMEOUT = config('EMAIL_TIMEOUT', default=10, cast=int)

# Password reset links expire after 1 hour (Django default is 3 days)
PASSWORD_RESET_TIMEOUT = config('PASSWORD_RESET_TIMEOUT', default=3600, cast=int)

# Brevo HTTP API (Railway blocks outbound SMTP, so SMTP times out there).
# Setting BREVO_API_KEY switches email to Brevo's REST API over HTTPS,
# overriding EMAIL_BACKEND above.
BREVO_API_KEY = config('BREVO_API_KEY', default='')
if BREVO_API_KEY:
    EMAIL_BACKEND = 'anymail.backends.brevo.EmailBackend'
    ANYMAIL = {'BREVO_API_KEY': BREVO_API_KEY}

# CSRF / Security — trust Railway and custom domains
CSRF_TRUSTED_ORIGINS = config(
    'CSRF_TRUSTED_ORIGINS',
    default='https://*.railway.app,https://app.checkdnc.net',
).split(',')

# Railway (and most PaaS) terminate SSL at the edge
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# Scrubber
SCRUB_BATCH_SIZE = 300_000          # numbers per DNC-check batch
SCRUB_CONTROL_CHECK_SIZE = 50_000   # chunk size for pause/cancel checks (was 10k)
SCRUB_MAX_FILE_SIZE_MB = 200        # upload cap shown in UI

# DNC API
DNC_API_KEY         = config('DNC_API_KEY', default='')
DNC_API_CONCURRENCY = config('DNC_API_CONCURRENCY', default=500, cast=int)

# AppSumo Licensing API (Partner Portal → Redemption step)
APPSUMO_CLIENT_ID     = config('APPSUMO_CLIENT_ID', default='')
APPSUMO_CLIENT_SECRET = config('APPSUMO_CLIENT_SECRET', default='')
APPSUMO_API_KEY       = config('APPSUMO_API_KEY', default='')  # signs webhooks + Licensing API auth

# Stripe (hosted Checkout for credit purchases). Use pk_test_/sk_test_ keys
# for the sandbox and pk_live_/sk_live_ for production. Leaving the keys
# empty hides the "Card" option in the purchase modal.
# Webhook endpoint: https://<your-host>/billing/webhook/
# (event: checkout.session.completed) — its signing secret is STRIPE_WEBHOOK_SECRET.
# Public base URL of the app; used for absolute links in emails and invoice PDFs.
SITE_URL = config('SITE_URL', default='https://app.checkdnc.net').rstrip('/')

# Details printed on invoice PDFs.
INVOICE_COMPANY = {
    'name': config('INVOICE_COMPANY_NAME', default='CheckDNC'),
    'address': config('INVOICE_COMPANY_ADDRESS', default=''),   # comma-separated lines
    'email': config('INVOICE_COMPANY_EMAIL', default='support@checkdnc.net'),
    'website': config('INVOICE_COMPANY_WEBSITE', default='https://checkdnc.net'),
}

STRIPE_PUBLISHABLE_KEY = config('STRIPE_PUBLISHABLE_KEY', default='')
STRIPE_SECRET_KEY      = config('STRIPE_SECRET_KEY', default='')
STRIPE_WEBHOOK_SECRET  = config('STRIPE_WEBHOOK_SECRET', default='')

# Checkout Page (checkoutpage.com) — hosted checkout for credit purchases.
# When configured it takes over the "Pay with Card" button from Stripe.
#   * One hosted page per pricing tier (URLs below); a tier without a URL
#     cannot be bought by card.
#   * Webhook endpoint: https://<your-host>/billing/webhook/checkoutpage/
#     (event: payment.paid) — its signing secret is CHECKOUTPAGE_WEBHOOK_SECRET.
#   * On each page set After payment → Redirect to URL:
#     https://<your-host>/billing/checkout/success/
CHECKOUTPAGE_API_KEY        = config('CHECKOUTPAGE_API_KEY', default='')
CHECKOUTPAGE_WEBHOOK_SECRET = config('CHECKOUTPAGE_WEBHOOK_SECRET', default='')
CHECKOUTPAGE_PAGE_URLS = {
    'Basic':    config('CHECKOUTPAGE_URL_BASIC', default=''),       # $20
    'Plus':     config('CHECKOUTPAGE_URL_PLUS', default=''),        # $35
    'Pro':      config('CHECKOUTPAGE_URL_PRO', default=''),         # $50
    'Business': config('CHECKOUTPAGE_URL_BUSINESS', default=''),    # $100
}
# Pages of the withdrawn $25 / $65 / $120 packages. Never linked to; kept so a
# late payment on one still gets its credits. Page addresses must stay unique.
CHECKOUTPAGE_LEGACY_PAGE_URLS = {
    'Starter':      config('CHECKOUTPAGE_URL_STARTER', default=''),
    'Professional': config('CHECKOUTPAGE_URL_PROFESSIONAL', default=''),
    'Enterprise':   config('CHECKOUTPAGE_URL_ENTERPRISE', default=''),
}
# Test-mode payments on Checkout Page are free. Keep this False in production
# or anyone could get credits from a page left in test mode.
CHECKOUTPAGE_ALLOW_TEST_PAYMENTS = config('CHECKOUTPAGE_ALLOW_TEST_PAYMENTS', default=False, cast=bool)

# Crypto payments (nowpayments.io). Hidden until both the key and the IPN secret are set.
NOWPAYMENTS_API_KEY = config('NOWPAYMENTS_API_KEY', default='')
NOWPAYMENTS_IPN_SECRET = config('NOWPAYMENTS_IPN_SECRET', default='')
# Sandbox payments are free, so this must stay False in production.
NOWPAYMENTS_SANDBOX = config('NOWPAYMENTS_SANDBOX', default=False, cast=bool)

# Google OAuth 2.0 ("Sign in with Google"). Create a Web application client at
# https://console.cloud.google.com/apis/credentials and add
# https://<your-host>/accounts/google/callback/ as an authorised redirect URI.
# Leave GOOGLE_CLIENT_ID empty to hide the Google buttons.
GOOGLE_CLIENT_ID     = config('GOOGLE_CLIENT_ID', default='')
GOOGLE_CLIENT_SECRET = config('GOOGLE_CLIENT_SECRET', default='')

# Credits charged per number, one shared balance for every service.
# Which results are charged (DNC: clean only) is decided in billing/credits.py.
CREDIT_RATES = {
    'dnc':      config('CREDIT_RATE_DNC', default=1, cast=int),
    'whatsapp': config('CREDIT_RATE_WHATSAPP', default=2, cast=int),
    'airbnb':   config('CREDIT_RATE_AIRBNB', default=5, cast=int),
}

# WhatsApp + Airbnb checks (checknumber.ai). Without a key both are hidden.
CHECKNUMBER_API_KEY = config('CHECKNUMBER_API_KEY', default='')
# Email admins when our CheckNumber.ai balance drops below this many USD.
CHECKNUMBER_LOW_BALANCE = config('CHECKNUMBER_LOW_BALANCE', default=5, cast=float)
# Fewest numbers per job. CheckNumber.ai bills tiny tasks far above the list
# price (3 Airbnb numbers cost $0.20 in Dec 2026), so small jobs lose money.
VERIFY_MIN_NUMBERS = {
    'whatsapp': config('VERIFY_MIN_WHATSAPP', default=100, cast=int),
    'airbnb':   config('VERIFY_MIN_AIRBNB', default=1000, cast=int),
}

# Free credits granted automatically to every new account at signup.
SIGNUP_FREE_CREDITS = config('SIGNUP_FREE_CREDITS', default=10_000, cast=int)

# Credits granted per AppSumo tier, e.g. "1:100000,2:250000,3:1000000"
APPSUMO_TIER_CREDITS = {
    int(tier): int(amount)
    for tier, amount in (
        pair.split(':') for pair in
        config('APPSUMO_TIER_CREDITS', default='1:100000,2:250000,3:1000000').split(',')
    )
}

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {process:d} {thread:d} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'WARNING',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'django.request': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'scrubber': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'admin_panel': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'dnc_master': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'agents': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'accounts': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
