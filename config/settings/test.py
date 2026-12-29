"""
With these settings, tests run faster.
"""

import os

# base.py stops without a database. The tests run on the SQLite one set below, so name
# it before the import: `uv run pytest` and mypy's Django plugin then need no settings.
os.environ.setdefault("DATABASE_URL", "sqlite://:memory:")

from .base import *  # noqa: F403
from .base import TEMPLATES
from .base import env

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key
SECRET_KEY = env(
    "DJANGO_SECRET_KEY",
    default="AWiKW1d0XzFiNaYsXFM1ovD9fNcASCKoHc7ck7O6Aj6LgpPWWhVUBmk1YTeXQXG8",
)
# https://docs.djangoproject.com/en/dev/ref/settings/#test-runner
TEST_RUNNER = "django.test.runner.DiscoverRunner"

# PASSWORDS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#password-hashers
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# EMAIL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#email-backend
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# DEBUGGING FOR TEMPLATES
# ------------------------------------------------------------------------------
TEMPLATES[0]["OPTIONS"]["debug"] = True  # type: ignore[index]

# MEDIA
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#media-url
MEDIA_URL = "http://media.testserver/"
# Billing test defaults
# ------------------------------------------------------------------------------
THIRDWEB_CLIENT_ID = "test-thirdweb-client"
AUTH_DOMAIN = "https://app.local.permapress.xyz:5173"
BILLING_JWT_SECRET = "test-billing-jwt-secret-at-least-32-bytes"  # noqa: S105  gitleaks:allow
BETA_JWT_SECRET = "test-beta-jwt-secret-at-least-32-bytes!!"  # noqa: S105
SUPPORT_JWT_SECRET = "test-support-jwt-secret-at-least-32-bytes"  # noqa: S105
STRIPE_API_KEY = "rk_test_dummy"
STRIPE_WEBHOOK_SECRET = "whsec_test_dummy"  # noqa: S105
STRIPE_WEBHOOK_SECRET_FILE = ""
STRIPE_PRICE_ID = "price_test_dummy"
FEED_INGEST_URL = "http://feed-ingest:1986"
FEED_PUBLISH_URL = "http://feed-publish:1987"
AUTOMATION_KEY_SECRET = "test-automation-key-secret-at-least-32b"  # noqa: S105
# Host-only cookies in tests (Client uses testserver / localhost)
SESSION_COOKIE_DOMAIN = None
CSRF_COOKIE_DOMAIN = None
FORWARD_AUTH_DJANGO_HOST = "api.local.permapress.xyz"
ALLOWED_HOSTS = [
    "testserver",
    "localhost",
    "127.0.0.1",
    "api.local.permapress.xyz",
    "flower.local.permapress.xyz",
    "traefik.local.permapress.xyz",
    "fixtures.local.permapress.xyz",  # ForwardAuth sees the fixture Host
]
# Faster local/CI without Postgres
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    },
}
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "permapress-api-test",
    },
}
# Your stuff...
# ------------------------------------------------------------------------------
