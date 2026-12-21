from .base import *  # noqa: F403
from .base import INSTALLED_APPS
from .base import MIDDLEWARE
from .base import env

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#debug
DEBUG = True
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key
SECRET_KEY = env(
    "DJANGO_SECRET_KEY",
    default="DPM59AQvtBgIKri1fKPdQkrOvys1blgcBFAjJEd1UdOJvtkqEn95lqNaqjSVJoqk",
)
# https://docs.djangoproject.com/en/dev/ref/settings/#allowed-hosts
ALLOWED_HOSTS = [
    "localhost",
    "0.0.0.0",  # noqa: S104
    "127.0.0.1",
    "django",  # Compose service Host from stripe-listen sidecar
    "api.local.permapress.xyz",
    "flower.local.permapress.xyz",
    "traefik.local.permapress.xyz",
    "fixtures.local.permapress.xyz",  # ForwardAuth sees the fixture Host
    "ghost.fixtures.local.permapress.xyz",
    "substack.fixtures.local.permapress.xyz",
    "wordpress.fixtures.local.permapress.xyz",
    "plain.fixtures.local.permapress.xyz",
]
CSRF_TRUSTED_ORIGINS = [
    "https://api.local.permapress.xyz",
    "http://api.local.permapress.xyz",
    "https://flower.local.permapress.xyz",
    "http://flower.local.permapress.xyz",
    "https://traefik.local.permapress.xyz",
    "http://traefik.local.permapress.xyz",
]
# Traefik terminates TLS; do not force HTTPS redirect (Vite may use http://local.api…)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
FORWARD_AUTH_DJANGO_HOST = "api.local.permapress.xyz"

# CACHES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#caches
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "",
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
# Console by default; set MAILGUN_API_KEY (+ MAILGUN_DOMAIN) to send via Mailgun.
_mailgun_api_key = env("MAILGUN_API_KEY", default="")
if _mailgun_api_key:
    INSTALLED_APPS += ["anymail"]
    # https://docs.djangoproject.com/en/dev/ref/settings/#email-backend
    # https://anymail.readthedocs.io/en/stable/esps/mailgun/
    EMAIL_BACKEND = env(
        "DJANGO_EMAIL_BACKEND",
        default="anymail.backends.mailgun.EmailBackend",
    )
    ANYMAIL = {
        "MAILGUN_API_KEY": _mailgun_api_key,
        "MAILGUN_SENDER_DOMAIN": env("MAILGUN_DOMAIN"),
        "MAILGUN_API_URL": env(
            "MAILGUN_API_URL",
            default="https://api.mailgun.net/v3",
        ),
    }
else:
    EMAIL_BACKEND = env(
        "DJANGO_EMAIL_BACKEND",
        default="django.core.mail.backends.console.EmailBackend",
    )

# WhiteNoise
# ------------------------------------------------------------------------------
# http://whitenoise.evans.io/en/latest/django.html#using-whitenoise-in-development
INSTALLED_APPS = ["whitenoise.runserver_nostatic", *INSTALLED_APPS]


# django-debug-toolbar
# ------------------------------------------------------------------------------
# https://django-debug-toolbar.readthedocs.io/en/latest/installation.html#prerequisites
INSTALLED_APPS += ["debug_toolbar"]
# https://django-debug-toolbar.readthedocs.io/en/latest/installation.html#middleware
MIDDLEWARE += ["debug_toolbar.middleware.DebugToolbarMiddleware"]
# https://django-debug-toolbar.readthedocs.io/en/latest/configuration.html#debug-toolbar-config
DEBUG_TOOLBAR_CONFIG = {
    "DISABLE_PANELS": [
        "debug_toolbar.panels.redirects.RedirectsPanel",
        # Disable profiling panel due to an issue with Python 3.12+:
        # https://github.com/jazzband/django-debug-toolbar/issues/1875
        "debug_toolbar.panels.profiling.ProfilingPanel",
    ],
    "SHOW_TEMPLATE_CONTEXT": True,
}
# https://django-debug-toolbar.readthedocs.io/en/latest/installation.html#internal-ips
INTERNAL_IPS = ["127.0.0.1", "10.0.2.2"]
if env("USE_DOCKER") == "yes":
    import socket

    hostname, _, ips = socket.gethostbyname_ex(socket.gethostname())
    INTERNAL_IPS += [".".join([*ip.split(".")[:-1], "1"]) for ip in ips]

# django-extensions
# ------------------------------------------------------------------------------
# https://django-extensions.readthedocs.io/en/latest/installation_instructions.html#configuration
INSTALLED_APPS += ["django_extensions"]
# Celery
# ------------------------------------------------------------------------------

# https://docs.celeryq.dev/en/stable/userguide/configuration.html#task-eager-propagates
CELERY_TASK_EAGER_PROPAGATES = True
# Billing — local stripe-listen sidecar (just up; --no-billing skips it)
# ------------------------------------------------------------------------------
STRIPE_WEBHOOK_SECRET_FILE = env(
    "STRIPE_WEBHOOK_SECRET_FILE",
    default="/run/stripe/webhook_secret",
)
# Your stuff...
# ------------------------------------------------------------------------------
