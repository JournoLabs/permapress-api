# ruff: noqa: E501
import logging

import sentry_sdk
from django.core.exceptions import ImproperlyConfigured
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.redis import RedisIntegration

from .base import *  # noqa: F403
from .base import DATABASES
from .base import INSTALLED_APPS
from .base import PERMAPRESS_DOMAIN
from .base import PERMAPRESS_ENV
from .base import REDIS_URL
from .base import SPECTACULAR_SETTINGS
from .base import env

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key
SECRET_KEY = env("DJANGO_SECRET_KEY")
# No dev default: support tokens act for owners, so they are refused until this is
# set (auto_publish.support), and a deploy without it still starts.
SUPPORT_JWT_SECRET = env("SUPPORT_JWT_SECRET", default="")

# The key signer (services/key-signer). Until KEY_SIGNER_REQUIRED is on, an unset
# KEY_SIGNER_URL makes local session keys; once every environment has the signer, it's
# turned on so a missing variable stops startup instead of quietly making local keys.
KEY_SIGNER_REQUIRED = env.bool("KEY_SIGNER_REQUIRED", default=False)
if KEY_SIGNER_REQUIRED:
    _missing = [
        name
        for name in (
            "KEY_SIGNER_URL",
            "KEY_SIGNER_REGION",
            "KEY_SIGNER_CREATE_ACCESS_KEY_ID",
            "KEY_SIGNER_CREATE_SECRET_ACCESS_KEY",
        )
        if not env(name, default="")
    ]
    if _missing:
        msg = f"KEY_SIGNER_REQUIRED is on but {', '.join(_missing)} is unset"
        raise ImproperlyConfigured(msg)
# https://docs.djangoproject.com/en/dev/ref/settings/#allowed-hosts
ALLOWED_HOSTS = env.list(
    "DJANGO_ALLOWED_HOSTS",
    default=[
        f"api.{PERMAPRESS_DOMAIN}",
        f"flower.{PERMAPRESS_DOMAIN}",
        f"traefik.{PERMAPRESS_DOMAIN}",
        f"fixtures.{PERMAPRESS_DOMAIN}",
        # Archive migration site fixtures; ForwardAuth sees their Host on /_ routes.
        f"ghost.fixtures.{PERMAPRESS_DOMAIN}",
        f"substack.fixtures.{PERMAPRESS_DOMAIN}",
        f"wordpress.fixtures.{PERMAPRESS_DOMAIN}",
        f"plain.fixtures.{PERMAPRESS_DOMAIN}",
    ],
)
CSRF_TRUSTED_ORIGINS = env.list(
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    default=[
        f"https://api.{PERMAPRESS_DOMAIN}",
        f"https://flower.{PERMAPRESS_DOMAIN}",
        f"https://traefik.{PERMAPRESS_DOMAIN}",
    ],
)

# DATABASES
# ------------------------------------------------------------------------------
# Django runs under ASGI (compose/production/django/start), where each request's sync
# code runs on an executor thread with its own connection. Persistent connections
# (CONN_MAX_AGE > 0) stayed open on those threads until Postgres refused new clients
# at max_connections (100). A per-process pool caps that; the pool requires
# CONN_MAX_AGE = 0. Each gunicorn worker and each Celery child process gets its own
# pool, so DB_POOL_MAX_SIZE times the process count must stay under max_connections.
DATABASES["default"]["CONN_MAX_AGE"] = 0
DATABASES["default"].setdefault("OPTIONS", {})["pool"] = {
    "min_size": env.int("DB_POOL_MIN_SIZE", default=1),
    "max_size": env.int("DB_POOL_MAX_SIZE", default=20),
    "timeout": env.int("DB_POOL_TIMEOUT", default=10),
}

# CACHES
# ------------------------------------------------------------------------------
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            # Mimicking memcache behavior.
            # https://github.com/jazzband/django-redis#memcached-exceptions-behavior
            "IGNORE_EXCEPTIONS": True,
        },
    },
}

# SECURITY
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-proxy-ssl-header
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-ssl-redirect
SECURE_SSL_REDIRECT = env.bool("DJANGO_SECURE_SSL_REDIRECT", default=True)
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-secure
SESSION_COOKIE_SECURE = True
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-name
# Staging overrides both names: production's cookies are scoped to .permapress.xyz,
# so browsers also send them to *.staging.permapress.xyz.
SESSION_COOKIE_NAME = env("SESSION_COOKIE_NAME", default="__Secure-sessionid")
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-secure
CSRF_COOKIE_SECURE = True
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-name
CSRF_COOKIE_NAME = env("CSRF_COOKIE_NAME", default="__Secure-csrftoken")
# https://docs.djangoproject.com/en/dev/topics/security/#ssl-https
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-hsts-seconds
# TODO: set this to 60 seconds first and then to 518400 once you prove the former works
SECURE_HSTS_SECONDS = 60
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-hsts-include-subdomains
SECURE_HSTS_INCLUDE_SUBDOMAINS = env.bool(
    "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS",
    default=True,
)
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-hsts-preload
SECURE_HSTS_PRELOAD = env.bool("DJANGO_SECURE_HSTS_PRELOAD", default=True)
# https://docs.djangoproject.com/en/dev/ref/middleware/#x-content-type-options-nosniff
SECURE_CONTENT_TYPE_NOSNIFF = env.bool(
    "DJANGO_SECURE_CONTENT_TYPE_NOSNIFF",
    default=True,
)

# STATIC & MEDIA
# ------------------------
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# EMAIL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#default-from-email
DEFAULT_FROM_EMAIL = env(
    "DJANGO_DEFAULT_FROM_EMAIL",
    default="PermaPress <noreply@mg.permapress.xyz>",
)
# https://docs.djangoproject.com/en/dev/ref/settings/#server-email
SERVER_EMAIL = env("DJANGO_SERVER_EMAIL", default=DEFAULT_FROM_EMAIL)
# https://docs.djangoproject.com/en/dev/ref/settings/#email-subject-prefix
EMAIL_SUBJECT_PREFIX = env(
    "DJANGO_EMAIL_SUBJECT_PREFIX",
    default="[PermaPress] ",
)
ACCOUNT_EMAIL_SUBJECT_PREFIX = EMAIL_SUBJECT_PREFIX

# ADMIN
# ------------------------------------------------------------------------------
# Django Admin URL regex.
ADMIN_URL = env("DJANGO_ADMIN_URL")

# Anymail
# ------------------------------------------------------------------------------
# https://anymail.readthedocs.io/en/stable/installation/#installing-anymail
INSTALLED_APPS += ["anymail"]
# https://docs.djangoproject.com/en/dev/ref/settings/#email-backend
# https://anymail.readthedocs.io/en/stable/installation/#anymail-settings-reference
# https://anymail.readthedocs.io/en/stable/esps/mailgun/
EMAIL_BACKEND = "anymail.backends.mailgun.EmailBackend"
ANYMAIL = {
    "MAILGUN_API_KEY": env("MAILGUN_API_KEY"),
    "MAILGUN_SENDER_DOMAIN": env("MAILGUN_DOMAIN"),
    "MAILGUN_API_URL": env("MAILGUN_API_URL", default="https://api.mailgun.net/v3"),
}


# LOGGING
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#logging
# See https://docs.djangoproject.com/en/dev/topics/logging for
# more details on how to customize your logging configuration.

LOGGING = {
    "version": 1,
    "disable_existing_loggers": True,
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
    "loggers": {
        "django.db.backends": {
            "level": "ERROR",
            "handlers": ["console"],
            "propagate": False,
        },
        # Errors logged by the SDK itself
        "sentry_sdk": {"level": "ERROR", "handlers": ["console"], "propagate": False},
        "django.security.DisallowedHost": {
            "level": "ERROR",
            "handlers": ["console"],
            "propagate": False,
        },
    },
}

# Sentry
# ------------------------------------------------------------------------------
SENTRY_DSN = env("SENTRY_DSN")
SENTRY_LOG_LEVEL = env.int("DJANGO_SENTRY_LOG_LEVEL", logging.INFO)

sentry_logging = LoggingIntegration(
    breadcrumb_level=SENTRY_LOG_LEVEL,  # Capture info and above as breadcrumbs
    event_level=logging.ERROR,  # Send errors as events
    level=None,  # Don't send log lines to Sentry Logs
)
integrations = [
    sentry_logging,
    DjangoIntegration(),
    CeleryIntegration(),
    RedisIntegration(),
]
# sentry-sdk 3 collects user identity, request bodies and cookies by default and no longer
# scrubs local variables in stack frames. Requests here carry wallet JWTs and signatures, so
# collect only what an error needs. Names that look like secrets (token, key, auth, session
# and the rest of the SDK's list) are filtered wherever a denylist applies.
_SENTRY_DENYLIST = {
    "mode": "denylist",
    "terms": ["forwarded", "-ip", "remote-", "via", "-user", "cookie", "signature"],
}
SENTRY_DATA_COLLECTION = {
    "user_info": False,
    "http_bodies": [],
    "cookies": {"mode": "off"},
    "http_headers": {"request": _SENTRY_DENYLIST},
    "url_query_params": _SENTRY_DENYLIST,
    "stack_frame_variables": {
        "mode": "denylist",
        "terms": ["cookie", "signature", "credential"],
    },
    "database_query_data": False,
    "queues": False,
}
sentry_sdk.init(
    dsn=SENTRY_DSN,
    integrations=integrations,
    data_collection=SENTRY_DATA_COLLECTION,
    # On by default since 3.0; it would regroup existing issues raised from log messages.
    attach_stacktrace=False,
    # The deploy's own environment, so staging's errors aren't filed under production.
    environment=env("SENTRY_ENVIRONMENT", default=PERMAPRESS_ENV or "production"),
    traces_sample_rate=env.float("SENTRY_TRACES_SAMPLE_RATE", default=0.0),
)

# django-rest-framework
# -------------------------------------------------------------------------------
# Tools that generate code samples can use SERVERS to point to the correct domain
SPECTACULAR_SETTINGS["SERVERS"] = [
    {"url": f"https://api.{PERMAPRESS_DOMAIN}", "description": "API server"},
]
# Your stuff...
# ------------------------------------------------------------------------------
