"""PaddleOCR (PP-OCR, Apache 2.0) as the OCR that reads scans, instead of Tesseract.

Optional: installed with the "paddle" extra (``uv sync --extra paddle``, or the Docker
build argument INSTALL_PADDLE=true) and chosen with INTAKE_OCR_ENGINE=paddle. It runs
on this machine's CPU, or on its GPU with INTAKE_PADDLE_OCR_DEVICE=gpu (the GPU build of
Paddle, Docker build argument PADDLE_GPU=true); nothing is sent anywhere. Its model
files are downloaded once, when the image is built (or on first use), into
PADDLE_PDX_CACHE_HOME.

Each process loads PaddleOCR once, on first use, and reads one page at a time (a Paddle
predictor must not run in two threads at once); Paddle spreads one page over
PADDLE_OCR_CPU_THREADS cores itself. When it cannot be loaded, ``Unavailable`` is raised
and ``sources`` falls back to Tesseract, so choosing it never stops a document. A GPU
that Paddle cannot use (a CPU-only build, no driver, a card too old for the build) is
logged once and the CPU reads instead.

Never put document content in log records.
"""

from __future__ import annotations

import io
import logging
import os
import re
import threading
from typing import Any

from PIL import Image

from document_intake.conf import intake_settings

from . import ocr_layout

logger = logging.getLogger(__name__)

ENGINE = "paddle"


class Unavailable(OSError):
    """PaddleOCR is not installed or could not load: the caller uses Tesseract."""


_lock = threading.Lock()
_engine: Any = None
_failed = False
_device = "cpu"  # where the loaded engine runs


def chosen() -> bool:
    return str(intake_settings.OCR_ENGINE or "").strip().lower() == ENGINE


def wanted_device() -> str:
    """PADDLE_OCR_DEVICE as Paddle names it: "cpu", "gpu" or "gpu:1"; anything else "cpu"."""
    value = str(intake_settings.PADDLE_OCR_DEVICE or "").strip().lower()
    return value if re.fullmatch(r"gpu(:\d{1,2})?", value) else "cpu"


def _create(device: str) -> Any:
    from paddleocr import PaddleOCR

    options: dict[str, Any] = {
        "lang": str(intake_settings.PADDLE_OCR_LANG),
        # Statement scans are upright pages: the extra models for rotated, curved or
        # sideways text only cost time.
        "use_doc_orientation_classify": False,
        "use_doc_unwarping": False,
        "use_textline_orientation": False,
        "device": device,
    }
    if device == "cpu":
        options["cpu_threads"] = int(intake_settings.PADDLE_OCR_CPU_THREADS)
        options["enable_mkldnn"] = bool(intake_settings.PADDLE_OCR_MKLDNN)
    return PaddleOCR(**options)


def _on_gpu(device: str) -> Any:
    """PaddleOCR on ``device``, or None (logged) when Paddle cannot use that GPU."""
    try:
        import paddle

        if not paddle.device.is_compiled_with_cuda():
            raise RuntimeError("this Paddle build has no GPU support")
        return _create(device)
    except Exception as exc:
        # Paddle's own message (no document content: nothing has been read yet) says why,
        # for example a card older than the build supports.
        logger.warning(
            "PaddleOCR cannot use the GPU, using the CPU",
            extra={"device": device, "error": type(exc).__name__, "detail": str(exc)[:300]},
        )
        return None


def _load() -> Any:
    """The process's PaddleOCR, created on first use. Raises Unavailable."""
    global _engine, _failed, _device
    if _engine is not None:
        return _engine
    if _failed:
        raise Unavailable("PaddleOCR could not be loaded earlier in this process.")
    # No check against the model host at every start: the models are already downloaded.
    os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    # GPU memory taken as it is needed, not most of the card at start: Ollama and the
    # other worker processes share it.
    os.environ.setdefault("FLAGS_allocator_strategy", "auto_growth")
    device = wanted_device()
    try:
        engine = _on_gpu(device) if device != "cpu" else None
        if engine is None:
            engine, device = _create("cpu"), "cpu"
    except Exception as exc:  # any failure to load means: read with Tesseract instead
        _failed = True
        logger.warning(
            "PaddleOCR not available, using Tesseract", extra={"error": type(exc).__name__}
        )
        raise Unavailable(type(exc).__name__) from exc
    _engine, _device = engine, device
    logger.info(
        "PaddleOCR loaded",
        extra={"lang": str(intake_settings.PADDLE_OCR_LANG), "device": device},
    )
    return _engine


def _to_cpu(exc: Exception) -> Any:
    """The GPU failed on a page (seen with cards older than the Paddle build): from now on
    this process reads on the CPU."""
    global _engine, _device
    logger.warning(
        "PaddleOCR failed on the GPU, using the CPU",
        extra={"device": _device, "error": type(exc).__name__},
    )
    _engine, _device = _create("cpu"), "cpu"
    return _engine


def _lines(png: bytes) -> list[tuple[str, float, list[float]]]:
    """(text, score, [x0, y0, x1, y1] in pixels) for every line PaddleOCR found."""
    with _lock:
        engine = _load()  # first: without PaddleOCR, numpy may be missing too
        try:
            import numpy as np  # installed with PaddleOCR

            image = np.asarray(Image.open(io.BytesIO(png)).convert("RGB"))
            try:
                results = list(engine.predict(image))
            except Exception as exc:
                if _device == "cpu":
                    raise
                results = list(_to_cpu(exc).predict(image))
        except Exception as exc:  # a page PaddleOCR fails on: Tesseract reads this document
            logger.warning("PaddleOCR failed on a page", extra={"error": type(exc).__name__})
            raise Unavailable(type(exc).__name__) from exc
    found: list[tuple[str, float, list[float]]] = []
    for result in results:
        texts, scores, boxes = (result.get(key) for key in ("rec_texts", "rec_scores", "rec_boxes"))
        if texts is None or scores is None or boxes is None:
            continue
        for text, score, box in zip(texts, scores, boxes, strict=False):
            found.append((str(text), float(score), [float(value) for value in box]))
    return found


def page_words(png: bytes, dpi: float) -> list[dict[str, Any]]:
    """One page's words with positions in points, like Tesseract's (``ocr_layout``)."""
    return ocr_layout.words_from_lines(
        _lines(png), dpi, float(intake_settings.PADDLE_OCR_MIN_SCORE)
    )


def page_text(png: bytes, dpi: float) -> str:
    """One page as lines of text, top to bottom."""
    return ocr_layout.page_text(page_words(png, dpi))
