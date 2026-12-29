# ruff: noqa: ERA001, E501
"""Base settings to build other settings files upon."""

import os
import ssl
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve(strict=True).parent.parent.parent
# permapress_api/
APPS_DIR = BASE_DIR / "permapress_api"
env = environ.Env()

READ_DOT_ENV_FILE = env.bool("DJANGO_READ_DOT_ENV_FILE", default=False)
if READ_DOT_ENV_FILE:
    # OS environment variables take precedence over variables from .env
    env.read_env(str(BASE_DIR / ".env"))

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#debug
DEBUG = env.bool("DJANGO_DEBUG", False)
# Local time zone. Choices are
# http://en.wikipedia.org/wiki/List_of_tz_zones_by_name
# though not all of them may be available with every OS.
# In Windows, this must be set to your system time zone.
TIME_ZONE = "America/Los_Angeles"
# https://docs.djangoproject.com/en/dev/ref/settings/#language-code
LANGUAGE_CODE = "en-us"
# https://docs.djangoproject.com/en/dev/ref/settings/#languages
# from django.utils.translation import gettext_lazy as _
# LANGUAGES = [
#     ('en', _('English')),
#     ('fr-fr', _('French')),
#     ('pt-br', _('Portuguese')),
# ]
# https://docs.djangoproject.com/en/dev/ref/settings/#site-id
SITE_ID = 1
# https://docs.djangoproject.com/en/dev/ref/settings/#use-i18n
USE_I18N = True
# https://docs.djangoproject.com/en/dev/ref/settings/#use-tz
USE_TZ = True
# https://docs.djangoproject.com/en/dev/ref/settings/#locale-paths
LOCALE_PATHS = [str(BASE_DIR / "locale")]

# DATABASES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#databases

if os.getenv("DATABASE_URL", default=None):
    DATABASES = {"default": env.db("DATABASE_URL")}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env.str("POSTGRES_DB"),
            "USER": env.str("POSTGRES_USER"),
            "PASSWORD": env.str("POSTGRES_PASSWORD"),
            "HOST": env.str("POSTGRES_HOST", default="postgres"),
            "PORT": env.str("POSTGRES_PORT", default="5432"),
        },
    }

DATABASES["default"]["ATOMIC_REQUESTS"] = True
# https://docs.djangoproject.com/en/stable/ref/settings/#std:setting-DEFAULT_AUTO_FIELD

# URLS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#root-urlconf
ROOT_URLCONF = "config.urls"
# https://docs.djangoproject.com/en/dev/ref/settings/#wsgi-application
WSGI_APPLICATION = "config.wsgi.application"

# APPS
# ------------------------------------------------------------------------------
DJANGO_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # "django.contrib.humanize", # Handy template tags
    "django.contrib.admin",
    "django.forms",
]
THIRD_PARTY_APPS = [
    "crispy_forms",
    "crispy_bootstrap5",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "allauth.socialaccount",
    "django_celery_beat",
    "rest_framework",
    # No endpoint takes these tokens. Installed until a migration drops its table.
    "rest_framework.authtoken",
    "corsheaders",
    "drf_spectacular",
]

LOCAL_APPS = [
    "permapress_api.users",
    "permapress_api.billing",
    "permapress_api.beta",
    "permapress_api.emails",
    "permapress_api.ops_auth",
    "permapress_api.auto_publish",
    "permapress_api.handles",
    "permapress_api.testers",
    "permapress_api.uploads",
]
# https://docs.djangoproject.com/en/dev/ref/settings/#installed-apps
INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# MIGRATIONS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#migration-modules
MIGRATION_MODULES = {"sites": "permapress_api.contrib.sites.migrations"}

# AUTHENTICATION
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#authentication-backends
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
# https://docs.djangoproject.com/en/dev/ref/settings/#auth-user-model
AUTH_USER_MODEL = "users.User"
# https://docs.djangoproject.com/en/dev/ref/settings/#login-redirect-url
LOGIN_REDIRECT_URL = "admin:index"
# https://docs.djangoproject.com/en/dev/ref/settings/#login-url
# Staff-only: no public allauth account pages; use Django admin login.
LOGIN_URL = "admin_login"

# PASSWORDS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#password-hashers
PASSWORD_HASHERS = [
    # https://docs.djangoproject.com/en/dev/topics/auth/passwords/#using-argon2-with-django
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]
# https://docs.djangoproject.com/en/dev/ref/settings/#auth-password-validators
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# MIDDLEWARE
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#middleware
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
]

# STATIC
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#static-root
STATIC_ROOT = str(BASE_DIR / "staticfiles")
# https://docs.djangoproject.com/en/dev/ref/settings/#static-url
STATIC_URL = "/static/"
# https://docs.djangoproject.com/en/dev/ref/contrib/staticfiles/#std:setting-STATICFILES_DIRS
STATICFILES_DIRS = [str(APPS_DIR / "static")]
# https://docs.djangoproject.com/en/dev/ref/contrib/staticfiles/#staticfiles-finders
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

# MEDIA
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#media-root
MEDIA_ROOT = str(APPS_DIR / "media")
# https://docs.djangoproject.com/en/dev/ref/settings/#media-url
MEDIA_URL = "/media/"

# TEMPLATES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#templates
TEMPLATES = [
    {
        # https://docs.djangoproject.com/en/dev/ref/settings/#std:setting-TEMPLATES-BACKEND
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        # https://docs.djangoproject.com/en/dev/ref/settings/#dirs
        "DIRS": [str(APPS_DIR / "templates")],
        # https://docs.djangoproject.com/en/dev/ref/settings/#app-dirs
        "APP_DIRS": True,
        "OPTIONS": {
            # https://docs.djangoproject.com/en/dev/ref/settings/#template-context-processors
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.i18n",
                "django.template.context_processors.media",
                "django.template.context_processors.static",
                "django.template.context_processors.tz",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# https://docs.djangoproject.com/en/dev/ref/settings/#form-renderer
FORM_RENDERER = "django.forms.renderers.TemplatesSetting"

# http://django-crispy-forms.readthedocs.io/en/latest/install.html#template-packs
CRISPY_TEMPLATE_PACK = "bootstrap5"
CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"

# FIXTURES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#fixture-dirs
FIXTURE_DIRS = (str(APPS_DIR / "fixtures"),)

# SECURITY
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-httponly
SESSION_COOKIE_HTTPONLY = True
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-httponly
CSRF_COOKIE_HTTPONLY = True
# Parent of every public hostname (api.*, flower.*, traefik.*, fixtures.*).
# Staging sets staging.permapress.xyz.
PERMAPRESS_DOMAIN = env("PERMAPRESS_DOMAIN", default="permapress.xyz")
# Shared parent domain so staff sessions on api.* authorize flower.* / traefik.*
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-domain
SESSION_COOKIE_DOMAIN = env("SESSION_COOKIE_DOMAIN", default=f".{PERMAPRESS_DOMAIN}")
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-domain
CSRF_COOKIE_DOMAIN = env("CSRF_COOKIE_DOMAIN", default=f".{PERMAPRESS_DOMAIN}")
# https://docs.djangoproject.com/en/dev/ref/settings/#x-frame-options
X_FRAME_OPTIONS = "DENY"
# Traefik / reverse-proxy host headers
USE_X_FORWARDED_HOST = True
USE_X_FORWARDED_PORT = True
# ForwardAuth login host (the api host; local.py and test.py set api.local)
FORWARD_AUTH_DJANGO_HOST = env(
    "FORWARD_AUTH_DJANGO_HOST",
    default=f"api.{PERMAPRESS_DOMAIN}",
)
FORWARD_AUTH_ALLOWED_NEXT_DOMAINS = ("permapress.xyz", "localhost")

# EMAIL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#email-backend
EMAIL_BACKEND = env(
    "DJANGO_EMAIL_BACKEND",
    default="django.core.mail.backends.smtp.EmailBackend",
)
# https://docs.djangoproject.com/en/dev/ref/settings/#email-timeout
EMAIL_TIMEOUT = 5

# ADMIN
# ------------------------------------------------------------------------------
# Django Admin URL.
ADMIN_URL = "admin/"
# https://docs.djangoproject.com/en/dev/ref/settings/#admins
ADMINS = ['"PermaPress" <support@permapress.xyz>']
# https://docs.djangoproject.com/en/dev/ref/settings/#managers
MANAGERS = ADMINS
# https://cookiecutter-django.readthedocs.io/en/latest/settings.html#other-environment-settings
# LOGGING
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#logging
# See https://docs.djangoproject.com/en/dev/topics/logging for
# more details on how to customize your logging configuration.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "%(levelname)s %(asctime)s %(module)s %(process)d %(thread)d %(message)s",
        },
    },
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {"level": "INFO", "handlers": ["console"]},
}

REDIS_URL = env("REDIS_URL", default="redis://redis:6379/0")
REDIS_SSL = REDIS_URL.startswith("rediss://")

# Celery
# ------------------------------------------------------------------------------
if USE_TZ:
    # https://docs.celeryq.dev/en/stable/userguide/configuration.html#std:setting-timezone
    CELERY_TIMEZONE = TIME_ZONE
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std:setting-broker_url
CELERY_BROKER_URL = REDIS_URL
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#redis-backend-use-ssl
CELERY_BROKER_USE_SSL = {"ssl_cert_reqs": ssl.CERT_NONE} if REDIS_SSL else None
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std:setting-result_backend
CELERY_RESULT_BACKEND = REDIS_URL
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#redis-backend-use-ssl
CELERY_REDIS_BACKEND_USE_SSL = CELERY_BROKER_USE_SSL
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#result-extended
CELERY_RESULT_EXTENDED = True
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#result-backend-always-retry
# https://github.com/celery/celery/pull/6122
CELERY_RESULT_BACKEND_ALWAYS_RETRY = True
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#result-backend-max-retries
CELERY_RESULT_BACKEND_MAX_RETRIES = 10
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std:setting-accept_content
CELERY_ACCEPT_CONTENT = ["json"]
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std:setting-task_serializer
CELERY_TASK_SERIALIZER = "json"
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std:setting-result_serializer
CELERY_RESULT_SERIALIZER = "json"
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#task-time-limit
# TODO: set to whatever value is adequate in your circumstances
CELERY_TASK_TIME_LIMIT = 5 * 60
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#task-soft-time-limit
# TODO: set to whatever value is adequate in your circumstances
CELERY_TASK_SOFT_TIME_LIMIT = 60
# publish_feed_item has its own queue, served only by celerypublishworker, which takes a
# turn for each send (auto_publish/turns.py). Everything else stays on "celery".
CELERY_TASK_ROUTES = {
    "permapress_api.auto_publish.tasks.publish_feed_item": {"queue": "feed_publish"},
    # An update takes a turn alone: feed-publish's owned addresses are process-wide.
    "permapress_api.auto_publish.tasks.publish_feed_item_update": {
        "queue": "feed_publish",
    },
    # An anchor takes a turn as a publish does (permapress 0264), so it shares that
    # worker. sweep_anchors stays on the default queue.
    "permapress_api.auto_publish.tasks.anchor_feed_item": {"queue": "feed_publish"},
}
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#beat-scheduler
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#worker-send-task-events
CELERY_WORKER_SEND_TASK_EVENTS = True
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std-setting-task_send_sent_event
CELERY_TASK_SEND_SENT_EVENT = True
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#worker-hijack-root-logger
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
# django-allauth
# ------------------------------------------------------------------------------
# Installed for its auth backend and AccountMiddleware; no allauth page is mounted.
# Mounting any opens sign-up, allauth's default, unless an ACCOUNT_ADAPTER closes it.
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_LOGIN_METHODS = {"username"}
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
# Mandatory verification needs email* here, or allauth's system check stops manage.py.
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_SIGNUP_FIELDS = ["email*", "username*", "password1*", "password2*"]

# django-rest-framework
# -------------------------------------------------------------------------------
# django-rest-framework - https://www.django-rest-framework.org/api-guide/settings/
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

# django-cors-headers - https://github.com/adamchainz/django-cors-headers#setup
CORS_URLS_REGEX = r"^/api/.*$"

# By Default swagger ui is available only to admin user(s). You can change permission classes to change that
# See more configuration options at https://drf-spectacular.readthedocs.io/en/latest/settings.html#settings
SPECTACULAR_SETTINGS = {
    "TITLE": "permapress-api API",
    "DESCRIPTION": "Documentation of API endpoints of permapress-api",
    "VERSION": "1.0.0",
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
    "SCHEMA_PATH_PREFIX": "/api/",
}

# Billing (Stripe + Thirdweb SIWE → JWT)
# ------------------------------------------------------------------------------
THIRDWEB_CLIENT_ID = env("THIRDWEB_CLIENT_ID", default="")
AUTH_DOMAIN = env("AUTH_DOMAIN", default="https://app.local.permapress.xyz:5173")
BILLING_JWT_SECRET = env(
    "BILLING_JWT_SECRET",
    default="dev-billing-jwt-secret-change-me",
)
STRIPE_API_KEY = env("STRIPE_API_KEY", default="")
STRIPE_WEBHOOK_SECRET = env("STRIPE_WEBHOOK_SECRET", default="")
# Local stripe-listen sidecar writes ephemeral whsec_ here; empty in production.
STRIPE_WEBHOOK_SECRET_FILE = env("STRIPE_WEBHOOK_SECRET_FILE", default="")
STRIPE_PRICE_ID = env("STRIPE_PRICE_ID", default="")
# A handle beyond the one Premium includes (permapress 0282): one subscription item,
# quantity = extra handles. Unset: no extras are offered.
STRIPE_HANDLE_PRICE_ID = env("STRIPE_HANDLE_PRICE_ID", default="")
BILLING_CORS_ORIGINS = env.list("BILLING_CORS_ORIGINS", default=["*"])
if BILLING_CORS_ORIGINS == ["*"]:
    CORS_ALLOW_ALL_ORIGINS = True
else:
    CORS_ALLOWED_ORIGINS = BILLING_CORS_ORIGINS

# Support access (0219, 0224)
# ------------------------------------------------------------------------------
# Signs the short-lived token a staff session hands the app to act for an owner.
# Its own secret, so a billing token can never pass for one or the reverse.
SUPPORT_JWT_SECRET = env(
    "SUPPORT_JWT_SECRET",
    default="dev-support-jwt-secret-change-me",
)
# All three switches on for a wallet's first active subscription. Off until the
# app's checkout line tells buyers support access is included (0224 First release).
SUPPORT_ACCESS_DEFAULT_ON = env.bool("SUPPORT_ACCESS_DEFAULT_ON", default=False)

# Owner notifications (0221, 0223)
# ------------------------------------------------------------------------------
# Where links in owner email point: the unsubscribe page lives on the API host.
API_PUBLIC_URL = env("API_PUBLIC_URL", default=f"https://api.{PERMAPRESS_DOMAIN}")
# Reply-To on owner notifications, so a reply asking about a change reaches a
# person. Empty sends no Reply-To. Nothing reads replies to unsubscribe (0223).
SUPPORT_INBOX_EMAIL = env("SUPPORT_INBOX_EMAIL", default="support@permapress.xyz")
# A support change is emailed this long after support's last change to that
# pipeline, so one session of edits is one email (0221).
SUPPORT_CHANGES_EMAIL_DELAY_SECONDS = env.int(
    "SUPPORT_CHANGES_EMAIL_DELAY_SECONDS",
    default=15 * 60,
)

# Private beta invite unlock JWTs
# ------------------------------------------------------------------------------
BETA_JWT_SECRET = env(
    "BETA_JWT_SECRET",
    default="dev-beta-jwt-secret-change-me",
)
# The web app's Vercel proxy sends the visitor's address with it (client_ip.py). Unset,
# everyone on the web app counts as one address: Vercel's.
WEB_PROXY_SECRET = env("WEB_PROXY_SECRET", default="").strip()
# Per-IP throttle on POST /api/beta/redeem (short Crockford codes).
BETA_REDEEM_THROTTLE_RATE = env("BETA_REDEEM_THROTTLE_RATE", default="20/hour")
# Limits per signed-in wallet and per visitor's address (throttles.py).
# GET /api/fetch-text, the web app's Bring-in.
FETCH_TEXT_THROTTLE_RATE = env("FETCH_TEXT_THROTTLE_RATE", default="60/hour")
FETCH_TEXT_IP_THROTTLE_RATE = env("FETCH_TEXT_IP_THROTTLE_RATE", default="120/hour")
# POST /api/portfolio/resolve and /api/portfolio/images together.
PORTFOLIO_THROTTLE_RATE = env("PORTFOLIO_THROTTLE_RATE", default="60/hour")
PORTFOLIO_IP_THROTTLE_RATE = env("PORTFOLIO_IP_THROTTLE_RATE", default="120/hour")
# All of those, from everyone. Each can hold a thread for 20 seconds, and an image
# lookup makes up to 16 fetches.
REMOTE_READ_THROTTLE_RATE = env("REMOTE_READ_THROTTLE_RATE", default="3000/hour")
# /api/auth/payload and /api/auth/login together: a sign-in is one of each.
SIGN_IN_IP_THROTTLE_RATE = env("SIGN_IN_IP_THROTTLE_RATE", default="60/hour")
# GET /api/handles/check, asked as the author types.
HANDLE_CHECK_THROTTLE_RATE = env("HANDLE_CHECK_THROTTLE_RATE", default="120/hour")
HANDLE_CHECK_IP_THROTTLE_RATE = env("HANDLE_CHECK_IP_THROTTLE_RATE", default="240/hour")

# What a wallet may upload through our gateway (permapress 0354)
# ------------------------------------------------------------------------------
# In any 30 days, without Premium and with it.
UPLOAD_ALLOWANCE_BYTES = env.int("UPLOAD_ALLOWANCE_BYTES", default=25 * 1024**2)
UPLOAD_ALLOWANCE_PREMIUM_BYTES = env.int(
    "UPLOAD_ALLOWANCE_PREMIUM_BYTES",
    default=1024**3,
)
# The least one upload counts for, as Arweave charges a bundle.
UPLOAD_MIN_CHARGE_BYTES = env.int("UPLOAD_MIN_CHARGE_BYTES", default=256 * 1024)
# Every wallet without Premium together, in any 24 hours.
UPLOAD_SHARED_DAILY_BYTES = env.int("UPLOAD_SHARED_DAILY_BYTES", default=250 * 1024**2)
# Uploads an hour from one address.
UPLOAD_IP_HOURLY = env.int("UPLOAD_IP_HOURLY", default=60)
# Long enough to retry a publish days after it started.
UPLOAD_PASS_DAYS = env.int("UPLOAD_PASS_DAYS", default=30)
# seed-gateway-proxy sends it to /internal/uploads/. Unset, those answer 404.
UPLOAD_METER_SECRET = env("UPLOAD_METER_SECRET", default="")

# Internal feed-ingest Node sidecar (Docker network; not public Traefik)
# ------------------------------------------------------------------------------
FEED_INGEST_URL = env("FEED_INGEST_URL", default="http://feed-ingest:1986")

# Internal feed-publish Node sidecar (Seed session-key seal)
# ------------------------------------------------------------------------------
FEED_PUBLISH_URL = env("FEED_PUBLISH_URL", default="http://feed-publish:1987")
FEED_PUBLISH_TIMEOUT_SECONDS = env.float("FEED_PUBLISH_TIMEOUT_SECONDS", default=300.0)
# How many accounts may publish at once (auto_publish/turns.py).
PUBLISH_TURNS = env.int("PUBLISH_TURNS", default=3)
# The chain this deployment seals on. Pipelines and automation grants are scoped
# to it; feed-publish refuses a publish for another. Same env name as
# feed-publish's chain profile (CHAIN_ID); unset is OP Sepolia.
CHAIN_ID = env.int("CHAIN_ID", default=11155420)
# Handles read the chain by RPC (permapress 0281): the target's attestation from EAS
# and the wallet's managed account from thirdweb's factory. Same env names as
# feed-publish's chain profile; the defaults are OP Sepolia's, and another chain
# sets all three (the twin's come from .envs/.local/.twin).
OP_SEPOLIA_CHAIN_ID = 11155420
_ON_OP_SEPOLIA = CHAIN_ID == OP_SEPOLIA_CHAIN_ID
CHAIN_RPC_URL = env(
    "CHAIN_RPC_URL",
    default="https://sepolia.optimism.io" if _ON_OP_SEPOLIA else "",
)
CHAIN_EAS_ADDRESS = env(
    "CHAIN_EAS_ADDRESS",
    default="0x4200000000000000000000000000000000000021",
)
CHAIN_SCHEMA_REGISTRY_ADDRESS = env(
    "CHAIN_SCHEMA_REGISTRY_ADDRESS",
    default="0x4200000000000000000000000000000000000020",
)
THIRDWEB_ACCOUNT_FACTORY_ADDRESS = env(
    "THIRDWEB_ACCOUNT_FACTORY_ADDRESS",
    default="0x76f47d88bfaf670f5208911181fcdc0e160cb16d" if _ON_OP_SEPOLIA else "",
)
CHAIN_RPC_TIMEOUT_SECONDS = env.float("CHAIN_RPC_TIMEOUT_SECONDS", default=5.0)
# The Seed executor the app enrolls grants for; feed-publish reads the same variable.
# Support requests check a grant against it (0261). Blank: the check can't tell.
SEED_EXECUTOR_ADDRESS = env("MODULAR_ACCOUNT_MODULE_CONTRACT", default="")
# The commit this deployment runs. update.sh writes it to .env from Boundary's
# BOUNDARY_DEPLOY_SHA; empty outside a Boundary deploy. Reported by /health.
DEPLOY_SHA = env("DEPLOY_SHA", default="")
# That commit's version (its ancestor count, permapress 0260) and the Seed SDK the
# services run. Same source and same empty default as DEPLOY_SHA.
DEPLOY_VERSION = env("DEPLOY_VERSION", default="")
SEED_SDK_VERSION = env("SEED_SDK_VERSION", default="")
# Which environment this is, for features.json (permapress 0291): staging or
# production, from Boundary's vars.environment through update.sh. Empty means
# development under DEBUG, otherwise production. Reported by /health.
PERMAPRESS_ENV = env("PERMAPRESS_ENV", default="")
# Check now (0152): an author may poll their feed at most this often. Beat polls
# count too, so a check right after a scheduled one waits.
FEED_CHECK_NOW_COOLDOWN_SECONDS = env.int(
    "FEED_CHECK_NOW_COOLDOWN_SECONDS",
    default=120,
)
# How long an item stays unchanged before its change publishes (0269). Provisional.
FEED_UPDATE_SETTLE_SECONDS = env.int("FEED_UPDATE_SETTLE_SECONDS", default=30 * 60)

# Re-publish (archive migration). The most candidates one migration keeps (a
# placeholder until set), the gap between two requests to one site, and how many
# pages a crawl may read.
MIGRATION_MAX_CANDIDATES = env.int("MIGRATION_MAX_CANDIDATES", default=2000)
MIGRATION_HOST_DELAY_MS = env.int("MIGRATION_HOST_DELAY_MS", default=1000)
MIGRATION_MAX_CRAWL_PAGES = env.int("MIGRATION_MAX_CRAWL_PAGES", default=200)
# Posts one Re-publish may approve, and one wallet over 30 days. Placeholders until
# staging runs inform them.
MIGRATION_MAX_APPROVED = env.int("MIGRATION_MAX_APPROVED", default=500)
MIGRATION_MAX_APPROVED_PER_WALLET = env.int(
    "MIGRATION_MAX_APPROVED_PER_WALLET",
    default=2000,
)
# The fixture sites feed-ingest reads without its address check; the staff dry run
# (migration_dry_run) reads only these.
FEED_INGEST_ALLOW_HOSTS = env.list("FEED_INGEST_ALLOW_HOSTS", default=[])
# Hosts whose links the link-back check follows as PermaPress pages.
PERMAPRESS_SITE_HOSTS = env.list(
    "PERMAPRESS_SITE_HOSTS",
    default=[PERMAPRESS_DOMAIN, f"www.{PERMAPRESS_DOMAIN}"],
)

# Fernet key material for encrypting automation session private keys at rest.
# Falls back to DJANGO_SECRET_KEY when unset (dev/test only).
AUTOMATION_KEY_SECRET = env("AUTOMATION_KEY_SECRET", default="")

# The key signer (services/key-signer): with KEY_SIGNER_URL set, new grants' session keys
# are KMS keys it holds, and Django calls it as the stack's create user. Unset keeps
# local keys (development, tests, the twin). feed-publish reads KEY_SIGNER_SIGN_* itself.
KEY_SIGNER_URL = env("KEY_SIGNER_URL", default="")
KEY_SIGNER_REGION = env("KEY_SIGNER_REGION", default="")
KEY_SIGNER_CREATE_ACCESS_KEY_ID = env("KEY_SIGNER_CREATE_ACCESS_KEY_ID", default="")
KEY_SIGNER_CREATE_SECRET_ACCESS_KEY = env(
    "KEY_SIGNER_CREATE_SECRET_ACCESS_KEY",
    default="",
)

# Your stuff...
# ------------------------------------------------------------------------------
