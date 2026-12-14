# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PATH="/opt/venv/bin:$PATH"

# libmagic: real MIME detection. Tesseract: OCR of scans and photos, used to check what the
# vision model read (English and French). No model weights are bundled in this image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmagic1 \
       tesseract-ocr tesseract-ocr-eng tesseract-ocr-fra \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv

WORKDIR /app
ARG INSTALL_DEV=false
# PaddleOCR (INTAKE_OCR_ENGINE=paddle): about 1.2 GB more, plus its model files. Off by
# default; the image is then exactly as before.
ARG INSTALL_PADDLE=false
# PaddleOCR on an NVIDIA GPU (INTAKE_PADDLE_OCR_DEVICE=gpu): Paddle's GPU build instead of
# the CPU one, from Paddle's own package index. About 3 GB more. The CUDA 11.8 build is the
# default: it still runs on older cards (Maxwell, Pascal) that newer CUDA builds dropped.
ARG PADDLE_GPU=false
# The same Paddle version as the CPU build (uv.lock): PaddleOCR's current models need it
# (3.0.0 fails on them with "Type of attribute: strides is not right").
ARG PADDLE_GPU_PACKAGE=paddlepaddle-gpu==3.3.1
ARG PADDLE_GPU_INDEX=https://www.paddlepaddle.org.cn/packages/stable/cu118/
# Where PaddleOCR keeps its model files (downloaded below, once, while building). The
# download libraries (Hugging Face, ModelScope) keep their own caches there too: the app
# user cannot write to /app/.cache.
ENV PADDLE_PDX_CACHE_HOME=/opt/paddlex \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
    HF_HOME=/opt/paddlex/huggingface \
    MODELSCOPE_CACHE=/opt/paddlex/modelscope \
    XDG_CACHE_HOME=/opt/paddlex/cache
COPY pyproject.toml uv.lock ./
RUN extras=""; \
    if [ "$INSTALL_PADDLE" = "true" ]; then \
        extras="--extra paddle"; \
        apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 \
        && rm -rf /var/lib/apt/lists/*; \
    fi; \
    if [ "$INSTALL_DEV" = "true" ]; then uv sync --frozen $extras; else uv sync --frozen --no-dev $extras; fi; \
    if [ "$INSTALL_PADDLE" = "true" ] && [ "$PADDLE_GPU" = "true" ]; then \
        uv pip uninstall --python /opt/venv paddlepaddle \
        && uv pip install --python /opt/venv "$PADDLE_GPU_PACKAGE" \
           --index-url "$PADDLE_GPU_INDEX" --extra-index-url https://pypi.org/simple \
           --index-strategy unsafe-best-match; \
    fi

COPY . .

RUN groupadd --system app && useradd --system --gid app --home /app app \
    && mkdir -p /app/private_media /app/staticfiles /opt/paddlex \
    && chown -R app:app /app/private_media /app/staticfiles /opt/paddlex
USER app

# Download PaddleOCR's model files now, so the server never fetches them while working.
# Not with Paddle's GPU build: it cannot even load without the NVIDIA driver, which a build
# does not have. Then the worker downloads them at its first scan, into the volume of
# docker-compose.gpu.yml, which keeps them.
RUN if [ "$INSTALL_PADDLE" = "true" ] && [ "$PADDLE_GPU" != "true" ]; then \
        python -c "from paddleocr import PaddleOCR; PaddleOCR(lang='en', use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False, device='cpu', enable_mkldnn=False)"; \
    fi

EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
