"""
Shared settings for the Ripple Innovation Labs backend.

Environment-specific settings live in ``dev.py`` and ``prod.py`` and are selected
by the ``DJANGO_ENV`` variable — see ``__init__.py``. Anything here is common to
both; values that only differ by deployment are read from the environment / .env.
"""
from datetime import timedelta
from pathlib import Path

import environ

# Use the pure-Python PyMySQL driver for MySQL when it's installed (the easiest
# MySQL option on cPanel shared hosting). Harmless if unused.
try:
    import pymysql

    pymysql.install_as_MySQLdb()
except ImportError:
    pass

# backend/ripple/settings/base.py  ->  BASE_DIR = backend/
BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    SECRET_KEY=(str, "dev-insecure-key-do-not-use-in-production"),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    CORS_ALLOWED_ORIGINS=(list, ["http://localhost:5180", "http://localhost:5173"]),
    CSRF_TRUSTED_ORIGINS=(list, []),
    FRONTEND_URL=(str, "http://localhost:5180"),
    USD_TO_NGN_RATE=(float, 1600.0),
    PAYSTACK_FEE_PERCENT=(float, 1.5),
    PAYSTACK_TRANSFERS_ENABLED=(bool, True),
    PAYSTACK_REFUNDS_ENABLED=(bool, True),
    STRIPE_SECRET_KEY=(str, ""),
    STRIPE_PUBLIC_KEY=(str, ""),
    STRIPE_WEBHOOK_SECRET=(str, ""),
    TERMS_VERSION=(str, "2026-08"),
)
# Load .env without clobbering real environment variables (so values set in the
# cPanel Python App UI take precedence over the file).
environ.Env.read_env(BASE_DIR / ".env", overwrite=False)

SECRET_KEY = env("SECRET_KEY")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # third-party
    "rest_framework",
    "corsheaders",
    # local — `catalog` first: it owns the product-line taxonomy that accounts
    # and projects both point at, so the app dependency stays one-way.
    "catalog",
    "accounts",
    "projects",
    "payments",
    "communications",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise serves Django's own static files (admin, DRF) in production.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "ripple.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "ripple.wsgi.application"

AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
# collectstatic writes here; WhiteNoise serves it in production.
STATIC_ROOT = BASE_DIR / "staticfiles"

# Uploaded documents — CVs and identity papers.
#
# These are NOT served by the web server. MEDIA_URL is deliberately unset: every
# file goes out through an authenticated Django view instead, so a CV or a
# passport scan is never reachable by anyone who happens to have (or guess) a
# URL. Keep MEDIA_ROOT outside the public web root in production.
#
# To move to object storage later, install django-storages and set
# DEFAULT_FILE_STORAGE — nothing else here changes, and the download view keeps
# working because it streams through the storage API rather than the filesystem.
MEDIA_ROOT = BASE_DIR / "private-media"

# Uploads are people's documents, not bulk data: a few MB is plenty, and a cap
# keeps a mistaken 400MB video from filling the disk.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework + JWT
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=12),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=14),
}

# CORS / CSRF — values differ per deployment via .env.
CORS_ALLOWED_ORIGINS = env("CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = True
# Scheme-qualified, e.g. https://api.ripplenovate.com
CSRF_TRUSTED_ORIGINS = env("CSRF_TRUSTED_ORIGINS")

# The terms everybody works under. Bump this when they change and every
# partner is asked again — an acceptance of last year's terms is not an
# acceptance of this year's.
TERMS_VERSION = env("TERMS_VERSION", default="2026-08")

# Frontend base URL (used to build verification / reset links in emails).
FRONTEND_URL = env("FRONTEND_URL")
DEFAULT_FROM_EMAIL = env(
    "DEFAULT_FROM_EMAIL", default="Ripple Innovation Labs <no-reply@ripplenovate.com>"
)

# Paystack
PAYSTACK_SECRET_KEY = env("PAYSTACK_SECRET_KEY", default="")
PAYSTACK_PUBLIC_KEY = env("PAYSTACK_PUBLIC_KEY", default="")
PAYSTACK_CURRENCY = env("PAYSTACK_CURRENCY", default="NGN").upper()
# Send approved withdrawals through the Paystack Transfers API. Turn off to run
# payouts by hand (the admin can still record them as paid).
PAYSTACK_TRANSFERS_ENABLED = env("PAYSTACK_TRANSFERS_ENABLED", default=True)
# Off means an approved refund is simply recorded, for teams that return
# money by bank transfer. The books agree either way.
PAYSTACK_REFUNDS_ENABLED = env("PAYSTACK_REFUNDS_ENABLED", default=True)

# Stripe — a second *collection* rail, for clients Paystack can't bill. Payouts
# stay entirely on Paystack, which is the right rail for African talent and is
# not moving. Leave the keys blank and the platform behaves exactly as it did
# before Stripe existed.
STRIPE_SECRET_KEY = env("STRIPE_SECRET_KEY", default="")
STRIPE_PUBLIC_KEY = env("STRIPE_PUBLIC_KEY", default="")
STRIPE_WEBHOOK_SECRET = env("STRIPE_WEBHOOK_SECRET", default="")
# Grey — international collections (bank transfer) and payouts outside
# Paystack's reach. The keys are normally entered by an administrator under
# Django admin -> Grey settings and stored encrypted; these are only the
# fallback for a deploy that hasn't saved any there yet.
GREY_PUBLIC_KEY = env("GREY_PUBLIC_KEY", default="")
GREY_SECRET_KEY = env("GREY_SECRET_KEY", default="")
GREY_WEBHOOK_SECRET = env("GREY_WEBHOOK_SECRET", default="")
GREY_ENVIRONMENT = env("GREY_ENVIRONMENT", default="sandbox")
# Key that encrypts provider secrets saved in the database. Falls back to a key
# derived from SECRET_KEY; set it explicitly so rotating SECRET_KEY doesn't
# make saved API keys unreadable.
PROVIDER_CONFIG_KEY = env("PROVIDER_CONFIG_KEY", default="")
USD_TO_NGN_RATE = env("USD_TO_NGN_RATE")
PAYSTACK_FEE_PERCENT = env("PAYSTACK_FEE_PERCENT")
