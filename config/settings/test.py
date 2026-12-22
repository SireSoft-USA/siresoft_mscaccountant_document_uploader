"""Test settings: eager Celery, fast hashing, isolated private storage."""

import os
import tempfile

os.environ.setdefault("DJANGO_SECRET_KEY", "test-only-secret-key-not-for-production")
os.environ.setdefault("DATABASE_URL", "postgres://intake:intake@localhost:55433/intake")

from .base import *

DEBUG = False
CELERY_TASK_ALWAYS_EAGER = True
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

MIDDLEWARE = [m for m in MIDDLEWARE if "whitenoise" not in m]
STORAGES["staticfiles"] = {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
STORAGES["intake_private"]["OPTIONS"]["location"] = tempfile.mkdtemp(prefix="intake-test-")

DOCUMENT_INTAKE = {
    **DOCUMENT_INTAKE,
    "OLLAMA_BASE_URL": "http://ollama.test",
    "OLLAMA_VISION_MODEL": "test-vision-model",
    "OLLAMA_TEXT_MODEL": "",
    "OLLAMA_TIMEOUT_SECONDS": 5,
    "OLLAMA_RETRY_BACKOFF_SECONDS": 0,
}
# Tests use the app's own size limits, whatever a developer's .env sets (INTAKE_MAX_PAGES...).
for _key in (
    "MAX_PAGES",
    "MAX_VISION_PAGES",
    "MAX_TEXT_CHARS",
    "RENDER_DPI",
    "MAX_IMAGE_EDGE_PX",
    "OLLAMA_VISION_NUM_GPU",
    "CHAT_MODEL",
    "OCR_PARALLEL_PAGES",
    "OCR_DPI",
    "PORTAL_EXPORT_URL",
    "PORTAL_EXPORT_TOKEN",
    "PORTAL_API_URL",
    "PORTAL_API_KEY",
    "OCR_ENGINE",
    "PADDLE_OCR_LANG",
    "PADDLE_OCR_CPU_THREADS",
    "PADDLE_OCR_MKLDNN",
    "PADDLE_OCR_DEVICE",
    "SCAN_INPUT",
    "QUICKBOOKS_DATE_FORMAT",
    "SPLIT_STATEMENTS",
    "SPLIT_ON_PAGE_RESTART",
    "IGNORE_HIDDEN_TEXT_LAYER",
    "SAME_VALUE_CHECK",
    "SAME_VALUE_DATE_WINDOW_DAYS",
    "SAME_VALUE_OPPOSITE_SIDES",
    "SPLIT_MULTI_DOCUMENT_PDFS",
):
    DOCUMENT_INTAKE.pop(_key, None)
