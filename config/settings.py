"""
Django settings for the Mitiget GRC – Audit Finding Workflow service.

All environment-specific values come from environment variables (or a local
``.env`` file) so the same code runs on a Windows laptop, in Docker and in CI.
See ``.env.example`` for every supported variable.
"""

from datetime import timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1", "0.0.0.0"]),
    AI_API_KEY=(str, ""),
    AI_BASE_URL=(str, "https://api.openai.com/v1"),
    AI_MODEL=(str, "gpt-4o-mini"),
    AI_TIMEOUT_SECONDS=(float, 20.0),
    AI_JSON_MODE=(bool, True),
    TRANSITION_LOCK_TIMEOUT=(str, "5s"),
)
# A .env file is optional: real deployments inject variables directly.
environ.Env.read_env(BASE_DIR / ".env")

# --------------------------------------------------------------------------- #
# Core
# --------------------------------------------------------------------------- #
SECRET_KEY = env("SECRET_KEY", default="dev-only-insecure-key-change-me")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "rest_framework",
    "django_filters",
    "drf_spectacular",
    "drf_spectacular_sidecar",  # serves Swagger UI assets locally (no CDN needed in the demo)
    # Local apps
    "apps.core",
    "apps.tenancy",
    "apps.accounts",
    "apps.audit",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # static files under uvicorn/gunicorn
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"  # gunicorn (Linux / Docker)
ASGI_APPLICATION = "config.asgi.application"  # uvicorn (Windows / anywhere)

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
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

# --------------------------------------------------------------------------- #
# Database – PostgreSQL only (we rely on triggers, composite FKs and timezone())
# --------------------------------------------------------------------------- #
DATABASES = {
    "default": env.db("DATABASE_URL", default="postgres://grc:grc@localhost:5432/grc"),
}
DATABASES["default"]["CONN_MAX_AGE"] = env.int("CONN_MAX_AGE", default=60)
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --------------------------------------------------------------------------- #
# Time zones: the server stores and computes in UTC; each tenant has its own
# business time zone (e.g. Africa/Lagos) used for calendar logic like "overdue".
# --------------------------------------------------------------------------- #
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# In development, serve admin/Swagger assets straight from the apps (no collectstatic needed
# under uvicorn). In production, run `collectstatic` and WhiteNoise serves STATIC_ROOT.
WHITENOISE_USE_FINDERS = DEBUG
WHITENOISE_AUTOREFRESH = DEBUG
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# --------------------------------------------------------------------------- #
# Django REST Framework
# --------------------------------------------------------------------------- #
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
        "apps.core.permissions.IsTenantMember",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.StandardPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.ScopedRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "ai": env("AI_THROTTLE_RATE", default="30/hour"),
        "auth": env("AUTH_THROTTLE_RATE", default="20/min"),
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=env.int("JWT_ACCESS_MINUTES", default=60)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=1),
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Mitiget GRC – Audit Finding Workflow API",
    "DESCRIPTION": (
        "Challenge 4: audit finding → corrective action workflow.\n\n"
        "**Quick start in Swagger**\n"
        "1. `POST /api/v1/auth/token/` with a demo user (see README, password `Passw0rd!`).\n"
        "2. Click **Authorize** and paste the `access` token.\n"
        "3. Try `GET /api/v1/findings/`, then `POST /api/v1/findings/{id}/transition/`.\n\n"
        "Every state change needs the finding's current `version` (body) or an `If-Match` header. "
        "If someone else changed the finding first you get **409 Conflict**."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    "SWAGGER_UI_SETTINGS": {"persistAuthorization": True, "displayRequestDuration": True},
    "TAGS": [
        {"name": "auth", "description": "JWT login and the current user's profile"},
        {"name": "organisation", "description": "Read-only view of the tenant's org hierarchy and users"},
        {"name": "findings", "description": "Audit findings and their state machine"},
        {"name": "corrective-actions", "description": "Remediation actions attached to findings"},
        {"name": "dashboard", "description": "Overdue actions and workflow metrics (tenant time zone aware)"},
        {"name": "ai", "description": "Advisory AI assistant – never changes data by itself"},
        {"name": "ops", "description": "Health checks"},
    ],
}

# --------------------------------------------------------------------------- #
# Domain settings
# --------------------------------------------------------------------------- #
# How long a request waits for another request's row lock before giving up with 409.
TRANSITION_LOCK_TIMEOUT = env("TRANSITION_LOCK_TIMEOUT")

# AI assistant – any OpenAI-compatible endpoint (OpenAI, Groq, Gemini, Ollama...).
# With no API key the assistant uses a deterministic rule-based fallback, so the
# demo never depends on an external service being up.
AI_API_KEY = env("AI_API_KEY")
AI_BASE_URL = env("AI_BASE_URL")
AI_MODEL = env("AI_MODEL")
AI_TIMEOUT_SECONDS = env("AI_TIMEOUT_SECONDS")
AI_JSON_MODE = env("AI_JSON_MODE")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"},
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "simple"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
    "loggers": {
        "django.db.backends": {"level": env("SQL_LOG_LEVEL", default="WARNING")},
    },
}
