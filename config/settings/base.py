"""Base settings for the thin host project.

The host project exists only to run the ``document_intake`` app standalone. A larger
portal mounts the app itself and keeps its own settings (see docs/INTEGRATION.md).
All values that differ per environment come from environment variables.
"""

from pathlib import Path
from typing import Any

import environ

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env", overwrite=False)

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS: list[str] = env.list("DJANGO_ALLOWED_HOSTS", default=[])
CSRF_TRUSTED_ORIGINS: list[str] = env.list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "document_intake",
]

MIDDLEWARE = [
    "document_intake.middleware.RequestIdMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "config" / "templates"],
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

DATABASES = {"default": env.db("DATABASE_URL")}
DATABASES["default"]["ATOMIC_REQUESTS"] = False
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "document_intake:document-list"
LOGOUT_REDIRECT_URL = "login"

LANGUAGE_CODE = "en-ca"
TIME_ZONE = "America/Toronto"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Public media is intentionally not configured. Uploaded documents use the private
# storage below, which has no base_url and is only reachable through a
# permission-checked view.
STORAGES: dict[str, dict[str, Any]] = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    "intake_private": {
        "BACKEND": "document_intake.storage.PrivateFileSystemStorage",
        "OPTIONS": {
            "location": env.path("INTAKE_PRIVATE_STORAGE_ROOT", default=BASE_DIR / "private_media"),
            "file_permissions_mode": 0o640,
            "directory_permissions_mode": 0o750,
        },
    },
}

FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024

# --------------------------------------------------------------------- DRF
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_THROTTLE_RATES": {"intake_upload": "60/hour"},
    "EXCEPTION_HANDLER": "document_intake.api.exceptions.exception_handler",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Document Intake API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAuthenticated"],
    "ENUM_NAME_OVERRIDES": {
        "DocTypeEnum": "document_intake.models.choices.DocType",
        "DocumentStatusEnum": "document_intake.models.choices.DocumentStatus",
        "FieldStatusEnum": "document_intake.models.choices.FieldStatus",
        "SeverityEnum": "document_intake.models.choices.Severity",
        "ExtractionMethodEnum": "document_intake.models.choices.ExtractionMethod",
    },
}

# ------------------------------------------------------------------ Celery
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:56380/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="redis://localhost:56380/1")
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE

# ----------------------------------------------------------- Intake module
DOCUMENT_INTAKE = {
    "MAX_UPLOAD_BYTES": env.int("INTAKE_MAX_UPLOAD_MB", default=25) * 1024 * 1024,
    "STORAGE_ALIAS": "intake_private",
    "OLLAMA_BASE_URL": env("OLLAMA_BASE_URL", default="http://localhost:11434"),
    "OLLAMA_VISION_MODEL": env("OLLAMA_VISION_MODEL", default=""),
    "OLLAMA_TEXT_MODEL": env("OLLAMA_TEXT_MODEL", default=""),
    "OLLAMA_TIMEOUT_SECONDS": env.int("OLLAMA_TIMEOUT_SECONDS", default=180),
    "OLLAMA_NUM_CTX": env.int("OLLAMA_NUM_CTX", default=16384),
    "OLLAMA_SCHEMA_MODE": env("OLLAMA_SCHEMA_MODE", default="prompt"),
    # Clients upload and view their own documents; only staff edit, approve, reject, export.
    "REVIEW_PERMISSION_CLASSES": ("document_intake.api.permissions.IsStaffReviewer",),
}

# ----------------------------------------------------------------- Logging
LOG_LEVEL = env("LOG_LEVEL", default="INFO")
LOG_FORMAT = env("LOG_FORMAT", default="console")

LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"request_id": {"()": "document_intake.logging.RequestIdFilter"}},
    "formatters": {
        "console": {
            "format": "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s",
        },
        "json": {
            "()": "pythonjsonlogger.json.JsonFormatter",
            "format": "%(asctime)s %(levelname)s %(name)s %(request_id)s %(message)s",
        },
    },
    "handlers": {
        "stdout": {
            "class": "logging.StreamHandler",
            "formatter": LOG_FORMAT,
            "filters": ["request_id"],
        },
    },
    "root": {"handlers": ["stdout"], "level": LOG_LEVEL},
    "loggers": {
        "django.db.backends": {"level": "WARNING"},
        # These log document text at DEBUG; keep them quiet (also enforced in apps.py).
        "pdfminer": {"level": "WARNING"},
        "pdfplumber": {"level": "WARNING"},
        "PIL": {"level": "WARNING"},
    },
}

# ----------------------------------------------------------------- Size limits from .env
# Set only when the variable is present, so a value set above (or a server's own edit of
# DOCUMENT_INTAKE) stays unless .env says otherwise. Defaults are in document_intake/conf.py.
for _key, _var in (
    ("MAX_PAGES", "INTAKE_MAX_PAGES"),
    ("MAX_VISION_PAGES", "INTAKE_MAX_VISION_PAGES"),
    ("MAX_TEXT_CHARS", "INTAKE_MAX_TEXT_CHARS"),
    # Page images for the vision model: their size decides the GPU memory it needs.
    ("RENDER_DPI", "INTAKE_RENDER_DPI"),
    ("MAX_IMAGE_EDGE_PX", "INTAKE_MAX_IMAGE_EDGE_PX"),
    # 0: page images are read on the CPU (see document_intake/conf.py).
    ("OLLAMA_VISION_NUM_GPU", "OLLAMA_VISION_NUM_GPU"),
    # Pages of one scan read by Tesseract at the same time (1: one after another).
    ("OCR_PARALLEL_PAGES", "INTAKE_OCR_PARALLEL_PAGES"),
    # Scans are rendered at this resolution for OCR (default 300). 200 halves PaddleOCR's
    # time per page; Tesseract reads small print better at 300.
    ("OCR_DPI", "INTAKE_OCR_DPI"),
    # PaddleOCR threads per worker process (INTAKE_OCR_ENGINE=paddle).
    ("PADDLE_OCR_CPU_THREADS", "INTAKE_PADDLE_OCR_CPU_THREADS"),
    # Same-value entries of other documents are compared within +/- this many days.
    ("SAME_VALUE_DATE_WINDOW_DAYS", "INTAKE_SAME_VALUE_DATE_WINDOW_DAYS"),
):
    if env.str(_var, default=""):
        DOCUMENT_INTAKE[_key] = env.int(_var)
# The OCR that reads scans: "tesseract" (default) or "paddle" (needs the "paddle" extra).
for _key, _var in (
    ("OCR_ENGINE", "INTAKE_OCR_ENGINE"),
    ("PADDLE_OCR_LANG", "INTAKE_PADDLE_OCR_LANG"),
    ("PADDLE_OCR_DEVICE", "INTAKE_PADDLE_OCR_DEVICE"),
    ("SPLIT_BY", "INTAKE_SPLIT_BY"),
    ("SCAN_INPUT", "INTAKE_SCAN_INPUT"),
    # Dates in the QuickBooks exports, e.g. %d/%m/%Y (default %m/%d/%Y).
    ("QUICKBOOKS_DATE_FORMAT", "INTAKE_QUICKBOOKS_DATE_FORMAT"),
):
    if env.str(_var, default=""):
        DOCUMENT_INTAKE[_key] = env.str(_var)
if env.str("INTAKE_PADDLE_OCR_MKLDNN", default=""):
    DOCUMENT_INTAKE["PADDLE_OCR_MKLDNN"] = env.bool("INTAKE_PADDLE_OCR_MKLDNN")
# Same-value entries (specification, section 8): the rule on or off, and whether one money
# out and one money in of the same amount are also asked about.
for _key, _var in (
    ("SAME_VALUE_CHECK", "INTAKE_SAME_VALUE_CHECK"),
    ("SAME_VALUE_OPPOSITE_SIDES", "INTAKE_SAME_VALUE_OPPOSITE_SIDES"),
    # One PDF holding several invoices or receipts becomes one document per invoice.
    ("SPLIT_MULTI_DOCUMENT_PDFS", "INTAKE_SPLIT_MULTI_DOCUMENT_PDFS"),
    # One PDF holding several bank or card statements becomes one document per statement.
    ("SPLIT_STATEMENTS", "INTAKE_SPLIT_STATEMENTS"),
    # ... also where the printed page numbers start again at 1.
    ("SPLIT_ON_PAGE_RESTART", "INTAKE_SPLIT_ON_PAGE_RESTART"),
    # Scans with an earlier OCR's hidden text are read again from the image.
    ("IGNORE_HIDDEN_TEXT_LAYER", "INTAKE_IGNORE_HIDDEN_TEXT_LAYER"),
):
    if env.str(_var, default=""):
        DOCUMENT_INTAKE[_key] = env.bool(_var)
# "Send to portal": where the review page POSTs a document's data as JSON, and its token.
for _key, _var in (
    ("PORTAL_EXPORT_URL", "INTAKE_PORTAL_EXPORT_URL"),
    ("PORTAL_EXPORT_TOKEN", "INTAKE_PORTAL_EXPORT_TOKEN"),
):
    if env.str(_var, default=""):
        DOCUMENT_INTAKE[_key] = env.str(_var)
# The MSC portal's scan API: /scan?code=... and "Send to portal" (Excel).
for _key, _var in (
    ("PORTAL_API_URL", "INTAKE_PORTAL_API_URL"),
    ("PORTAL_API_KEY", "INTAKE_PORTAL_API_KEY"),
    ("PORTAL_HOME_URL", "INTAKE_PORTAL_HOME_URL"),
):
    if env.str(_var, default=""):
        DOCUMENT_INTAKE[_key] = env.str(_var)
# "Ask about documents": its own model (it needs tool calling). Empty: OLLAMA_TEXT_MODEL.
if env.str("OLLAMA_CHAT_MODEL", default=""):
    DOCUMENT_INTAKE["CHAT_MODEL"] = env.str("OLLAMA_CHAT_MODEL")
