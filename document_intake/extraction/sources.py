"""Read stored documents: PDF text layer (pdfplumber) and page images (pypdfium2 / Pillow)."""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pdfplumber
import pypdfium2 as pdfium
from PIL import Image, ImageOps

from document_intake.conf import intake_settings
from document_intake.exceptions import DocumentTooLarge, ExtractionError
from document_intake.extraction import ocr_layout, paddle_ocr

# Redaction masks ("xxxxxxxx", "*****") are text, but they say nothing about the document.
logger = logging.getLogger(__name__)

_MASK = re.compile(r"[xX*#]{3,}")
_WORD_CHAR = re.compile(r"[A-Za-z0-9]")


def readable_chars(text: str) -> int:
    """Letters and digits that carry content, without redaction masks."""
    return len(_WORD_CHAR.findall(_MASK.sub("", text)))


@dataclass(frozen=True)
class PdfText:
    page_count: int
    pages: tuple[str, ...]
    # Per page: the text is a hidden layer an OCR tool put behind a scanned image
    # (``hidden_text_layer``), not text the PDF was made with.
    hidden_pages: tuple[bool, ...] = ()

    @property
    def text(self) -> str:
        return "\n\n".join(f"--- Page {i} ---\n{page}" for i, page in enumerate(self.pages, 1))

    def has_text_layer(self) -> bool:
        """True when the average page carries enough real characters to be a digital PDF.

        A scan with a redaction layer on top (seen: an RBC statement whose only text was
        lines of "xxxxxxxx") has no usable text and goes to the vision model instead.
        """
        if not self.page_count:
            return False
        if intake_settings.IGNORE_HIDDEN_TEXT_LAYER and self.hidden_text_layer():
            return False
        chars = sum(readable_chars(page) for page in self.pages)
        return bool(chars / self.page_count >= intake_settings.MIN_TEXT_CHARS_PER_PAGE)

    def hidden_text_layer(self) -> bool:
        """At least half the pages are scans whose only text is an earlier OCR's hidden
        layer (iLovePDF, ocrmypdf, Acrobat "searchable PDF"). That reading has its own
        mistakes ("$751.69" as "S§751.69"), so the pages are read again from the image."""
        return bool(self.page_count and sum(self.hidden_pages) * 2 >= self.page_count)


# Tesseract's font for the invisible text it lays over a scan (used by ocrmypdf, iLovePDF
# and other tools built on it).
_GLYPHLESS = "glyphless"
# Text render mode 3: drawn with neither fill nor stroke, i.e. invisible.
_INVISIBLE_TEXT = re.compile(rb"(?<![\w.])3\s+Tr\b")
# A page image this large (share of the page area) makes the page a scan.
_SCAN_IMAGE_SHARE = 0.85


def hidden_text_layer(page: Any) -> bool:
    """True when ``page`` (pdfplumber) is a scanned image with OCR text hidden behind it.

    Seen: an iLovePDF "searchable PDF" whose text said "S§751.69" for $751.69. Either the
    text uses Tesseract's GlyphLessFont, or the page is one large image and its text is
    drawn invisibly (render mode 3). A digital PDF with a background picture draws its text
    visibly, so it is not caught by the second test."""
    chars = page.chars
    if not chars:
        return False
    if any(_GLYPHLESS in str(char.get("fontname", "")).lower() for char in chars):
        return True
    area = float(page.width) * float(page.height)
    if area <= 0 or not any(
        (float(image["x1"]) - float(image["x0"])) * (float(image["bottom"]) - float(image["top"]))
        >= _SCAN_IMAGE_SHARE * area
        for image in page.images
    ):
        return False
    return _draws_invisible_text(page)


def _draws_invisible_text(page: Any) -> bool:
    try:
        from pdfminer.pdftypes import resolve1

        streams = page.page_obj.contents or []
        return any(
            _INVISIBLE_TEXT.search(resolve1(stream).get_data())
            for stream in streams
            if stream is not None
        )
    except Exception:  # an unusual content stream: keep the text layer
        return False


def _format_tables(tables: list[list[list[str | None]]]) -> str:
    rows = [
        " | ".join((cell or "").replace("\n", " ").strip() for cell in row)
        for table in tables
        for row in table
    ]
    return "\n".join(rows)


def _layout_text(page: Any) -> str:
    """The page's text with each visual line kept together.

    The plain extraction can put a row's amount far away from its date and description when
    the PDF stores them in separate blocks (seen on Amex). Layout mode follows the page
    geometry instead; its padding spaces are squeezed back to single spaces.
    """
    try:
        text = page.extract_text(layout=True) or ""
    except Exception:  # some malformed pages only work in plain mode
        text = page.extract_text() or ""
    lines = (re.sub(r"[ \t]{2,}", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def read_pdf_text(fp: io.BytesIO) -> PdfText:
    """Extract per-page text (and tables, as pipe-separated rows) from a PDF.

    Raises:
        DocumentTooLarge: more pages than MAX_PAGES.
        ExtractionError: encrypted or unreadable PDF.
    """
    try:
        with pdfplumber.open(fp) as pdf:
            page_count = len(pdf.pages)
            if page_count > intake_settings.MAX_PAGES:
                raise DocumentTooLarge(
                    f"The PDF has {page_count} pages; the limit is {intake_settings.MAX_PAGES}."
                )
            pages = []
            hidden = []
            for page in pdf.pages:
                text = _layout_text(page)
                tables = _format_tables(page.extract_tables())
                pages.append(f"{text}\n\n[Tables]\n{tables}" if tables else text)
                hidden.append(hidden_text_layer(page))
    except DocumentTooLarge:
        raise
    except Exception as exc:
        # pdfminer raises a variety of types for encrypted / corrupt files.
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc
    result = PdfText(page_count=page_count, pages=tuple(pages), hidden_pages=tuple(hidden))
    if result.hidden_text_layer():
        logger.info("hidden OCR text layer found", extra={"pages": sum(hidden)})
    return result


CHAR_KEYS = ("text", "x0", "x1", "top", "bottom")


def read_pdf_chars(data: bytes) -> list[list[dict[str, Any]]]:
    """Every page's characters with their position (pdfplumber ``page.chars``), for readers
    that place amounts by column. Only text and coordinates are kept.

    Raises:
        DocumentTooLarge: more pages than MAX_PAGES.
        ExtractionError: encrypted or unreadable PDF.
    """
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if len(pdf.pages) > intake_settings.MAX_PAGES:
                raise DocumentTooLarge(
                    f"The PDF has {len(pdf.pages)} pages; the limit is {intake_settings.MAX_PAGES}."
                )
            return [
                [{key: char[key] for key in CHAR_KEYS} for char in page.chars] for page in pdf.pages
            ]
    except DocumentTooLarge:
        raise
    except Exception as exc:
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc


def each_page[T](read: Callable[[bytes], T], pngs: Iterable[bytes]) -> list[T]:
    """``read`` of every page, in page order, OCR_PARALLEL_PAGES pages at a time.

    Tesseract runs as its own process, so pages read in threads use several CPU cores at
    once; the result of each page is the same as when read alone. Pages are still rendered
    one at a time (pdfium is not thread-safe), in this thread, and at most twice as many
    rendered pages as readers wait in memory. An error is raised as it would be without
    threads, and the pages not started yet are dropped. 1: one page after another, as before.
    """
    workers = max(1, int(intake_settings.OCR_PARALLEL_PAGES or 1))
    if workers == 1:
        return [read(png) for png in pngs]
    results: list[T] = []
    pending: deque[Future[T]] = deque()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ocr") as pool:
        try:
            for png in pngs:
                pending.append(pool.submit(read, png))
                if len(pending) >= workers * 2:
                    results.append(pending.popleft().result())
            while pending:
                results.append(pending.popleft().result())
        except BaseException:
            for future in pending:
                future.cancel()
            raise
    return results


def _ocr_env() -> dict[str, str] | None:
    """Tesseract's environment: with pages read at once, one thread each.

    Tesseract also spreads one page over all cores (OpenMP); several at once then crowd
    each other. Tesseract's own advice is OMP_THREAD_LIMIT=1 for this: on an 8-page scan
    (4 cores) OCR took 45 s instead of 65 s, with the same text. A limit already set in the
    environment is kept. One page at a time: Tesseract runs as before.
    """
    if int(intake_settings.OCR_PARALLEL_PAGES or 1) <= 1:
        return None
    return {**os.environ, "OMP_THREAD_LIMIT": os.environ.get("OMP_THREAD_LIMIT", "1")}


def ocr_page(png: bytes, mode: int | None = None) -> str:
    """Text of one page image, read by Tesseract in page segmentation ``mode`` (default
    OCR_PAGE_MODE). Raises OSError / SubprocessError."""
    command = [
        str(intake_settings.OCR_COMMAND),
        "stdin",
        "stdout",
        "-l",
        str(intake_settings.OCR_LANGUAGES),
        "--psm",
        str(intake_settings.OCR_PAGE_MODE if mode is None else mode),
    ]
    done = subprocess.run(  # noqa: S603 - fixed argument list from settings, no shell
        command,
        input=png,
        capture_output=True,
        timeout=float(intake_settings.OCR_TIMEOUT_SECONDS),
        check=True,
        env=_ocr_env(),
    )
    return done.stdout.decode("utf-8", errors="replace")


def ocr_pdf_words(data: bytes) -> list[list[dict[str, Any]]]:
    """Every page of a scanned PDF read by OCR (Tesseract, or PaddleOCR when chosen and
    it loads), as words with their position in points (``ocr_layout``), for the column
    reader. Pages are rendered at OCR_DPI, sharper than the images sent to the vision
    model. Raises OSError / SubprocessError when Tesseract cannot run, ExtractionError for
    an unreadable PDF, DocumentTooLarge for more than MAX_VISION_PAGES pages (a statement
    is read whole or not at all)."""
    try:
        count = page_count(data, "application/pdf")
    except ExtractionError:
        count = 0  # unreadable: _pdf_pngs says so, as before
    _check_vision_pages(count)
    dpi = int(intake_settings.OCR_DPI)
    command = [
        str(intake_settings.OCR_COMMAND),
        "stdin",
        "stdout",
        "-l",
        str(intake_settings.OCR_LANGUAGES),
        "--psm",
        str(intake_settings.OCR_POSITIONS_PAGE_MODE),
        "tsv",
    ]

    if paddle_ocr.chosen():
        try:
            return [paddle_ocr.page_words(png, dpi) for png in _pdf_pngs(data, dpi)]
        except paddle_ocr.Unavailable:
            pass  # read again by Tesseract, as without PaddleOCR

    def read(png: bytes) -> list[dict[str, Any]]:
        done = subprocess.run(  # noqa: S603 - fixed argument list from settings, no shell
            command,
            input=png,
            capture_output=True,
            timeout=float(intake_settings.OCR_TIMEOUT_SECONDS),
            check=True,
            env=_ocr_env(),
        )
        return ocr_layout.words_from_tsv(done.stdout.decode("utf-8", "replace"), dpi)

    return each_page(read, _pdf_pngs(data, dpi))


def _pdf_pngs(data: bytes, dpi: int) -> Iterator[bytes]:
    """Each page of a scanned PDF as PNG at ``dpi``, full size, one page at a time.
    Raises ExtractionError (unreadable PDF)."""
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc
    try:
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                out = io.BytesIO()
                page.render(scale=dpi / 72).to_pil().save(out, format="PNG")
            finally:
                page.close()
            yield out.getvalue()
    finally:
        pdf.close()


# Before the amounts only the second OCR reading found. Not a row to any reader: no date
# first, and the closing bracket ends it with a word, not an amount.
EXTRA_AMOUNTS_LABEL = "[More amounts read by OCR:"
_AMOUNT_WORD = re.compile(r"^[-+(]?\$?-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?-?$")


def ocr_images(images: tuple[bytes, ...] | list[bytes]) -> str:
    """All pages as "--- Page n ---" text, like a PDF's text layer; "" when OCR is off,
    not installed or fails (the vision model's answer then stands alone)."""
    if not intake_settings.OCR_ENABLED or not images:
        return ""
    return _ocr_text(iter(images))


def ocr_pdf_text(data: bytes) -> str:
    """A scanned PDF's pages read by OCR like ``ocr_images``, but rendered again at OCR_DPI:
    the page images for the vision model can be small (900 px on an 8 GB GPU), too small for
    Tesseract to read the amounts in a shaded summary box.

    Every page is read, also past MAX_VISION_PAGES: OCR runs one page at a time, and its
    text is what splits a file of several invoices (the file's size is limited by MAX_PAGES
    at upload)."""
    if not intake_settings.OCR_ENABLED:
        return ""
    try:
        return _ocr_text(_pdf_pngs(data, int(intake_settings.OCR_DPI)))
    except (ExtractionError, DocumentTooLarge) as exc:
        logger.warning("OCR skipped", extra={"error": type(exc).__name__})
        return ""


def _ocr_text(pngs: Iterator[bytes]) -> str:
    if paddle_ocr.chosen():
        images = list(pngs)
        pngs = iter(images)
        try:
            return _joined(
                [paddle_ocr.page_text(png, int(intake_settings.OCR_DPI)) for png in images]
            )
        except paddle_ocr.Unavailable:
            pass  # read again by Tesseract, as without PaddleOCR
    try:
        pages = each_page(_read_page, pngs)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("OCR skipped", extra={"error": type(exc).__name__})
        return ""
    return _joined(pages)


def _joined(pages: list[str]) -> str:
    if not any(readable_chars(page) for page in pages):
        return ""
    return joined_pages(pages)


def joined_pages(pages: Sequence[str]) -> str:
    """Pages as one text with "--- Page n ---" markers, numbered from 1."""
    return "\n\n".join(f"--- Page {i} ---\n{page}" for i, page in enumerate(pages, 1))


def _read_page(png: bytes) -> str:
    """One page in OCR_PAGE_MODE, then the amounts a second, sparse reading adds."""
    text = ocr_page(png)
    mode = int(intake_settings.OCR_AMOUNTS_PAGE_MODE or 0)
    if not mode:
        return text
    seen = set(text.split())
    extra = []
    for word in ocr_page(png, mode).split():
        if _AMOUNT_WORD.match(word) and word not in seen:
            seen.add(word)
            extra.append(word)
    return f"{text.rstrip()}\n{EXTRA_AMOUNTS_LABEL} {' '.join(extra)} ]" if extra else text


def _to_png(image: Image.Image) -> bytes:
    image = ImageOps.exif_transpose(image) or image
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    edge = int(intake_settings.MAX_IMAGE_EDGE_PX)
    image.thumbnail((edge, edge))
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _check_vision_pages(count: int) -> None:
    limit = int(intake_settings.MAX_VISION_PAGES)
    if count > limit:
        raise DocumentTooLarge(
            f"Scanned document has {count} pages; vision extraction is limited to {limit}."
        )


def render_pdf_pages(data: bytes, *, first: int | None = None) -> list[bytes]:
    """Render each PDF page to PNG bytes at RENDER_DPI.

    ``first``: only the first pages, at most that many, and no DocumentTooLarge for the
    rest (the caller says which pages were not read). Without it, a file of more than
    MAX_VISION_PAGES pages raises DocumentTooLarge."""
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc
    try:
        if first is None:
            _check_vision_pages(len(pdf))
        count = len(pdf) if first is None else min(len(pdf), max(first, 0))
        scale = int(intake_settings.RENDER_DPI) / 72
        images = []
        for index in range(count):
            page = pdf[index]
            try:
                images.append(_to_png(page.render(scale=scale).to_pil()))
            finally:
                page.close()
        return images
    finally:
        pdf.close()


def pdf_pages(data: bytes, pages: Sequence[int]) -> bytes:
    """A new PDF of the given pages (numbered from 1), copied as they are: text layer and
    scanned images unchanged."""
    try:
        source = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc
    target = pdfium.PdfDocument.new()
    try:
        target.import_pages(source, [page - 1 for page in pages])
        out = io.BytesIO()
        target.save(out)
        return out.getvalue()
    finally:
        target.close()
        source.close()


def load_image(data: bytes) -> list[bytes]:
    """Normalise a photo or scan: honour EXIF rotation, convert to RGB, cap the size."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            return [_to_png(image)]
    except (OSError, Image.DecompressionBombError) as exc:
        raise ExtractionError("The image cannot be read.") from exc


def page_count(data: bytes, mime_type: str) -> int:
    """Number of viewable pages (images have one)."""
    if mime_type != "application/pdf":
        return 1
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc
    try:
        return len(pdf)
    finally:
        pdf.close()


def render_preview(data: bytes, mime_type: str, page_number: int, dpi: int) -> bytes:
    """One page as PNG for the review screen's viewer (1-based ``page_number``).

    Raises:
        IndexError: page out of range.
        ExtractionError: unreadable file.
    """
    if mime_type != "application/pdf":
        if page_number != 1:
            raise IndexError(page_number)
        return load_image(data)[0]
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise ExtractionError("The PDF is encrypted or cannot be read.") from exc
    try:
        if not 1 <= page_number <= len(pdf):
            raise IndexError(page_number)
        page = pdf[page_number - 1]
        try:
            image = page.render(scale=dpi / 72).to_pil()
        finally:
            page.close()
    finally:
        pdf.close()
    out = io.BytesIO()
    (image if image.mode in ("RGB", "L") else image.convert("RGB")).save(out, format="PNG")
    return out.getvalue()


# ------------------------------------------------------------- a row's place on its page

_AMOUNT_MARKS = re.compile(r"[$()\u2212+,]|CR$|DR$|-$|^-", re.I)
_HINT_WORD = re.compile(r"[A-Za-z]{3,}")
ROW_SNIPPET_PADDING = 4.0  # points above and below the printed line


def row_band(
    data: bytes, page_number: int, amount: Decimal, description: str = "", day: int | None = None
) -> tuple[float, float] | None:
    """Where a statement row or item line is printed on a digital PDF page: (top, bottom)
    in points, found by its amount in the page's words and, among lines with that amount,
    the one that also shows its description's first words or its day. None when the page
    has no text (a scan) or the amount is not on it."""
    wanted = {f"{abs(amount):,.2f}".replace(",", ""), f"{abs(amount):.2f}"}
    hints = {word.upper() for word in _HINT_WORD.findall(description)[:3]}
    # Numbers in the description (a cheque number, a store number) tell equal rows apart.
    numbers = set(re.findall(r"\d{3,}", description))
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if not 1 <= page_number <= len(pdf.pages):
                return None
            words = pdf.pages[page_number - 1].extract_words()
    except Exception:  # an unreadable file has no rows to show
        return None
    lines: list[list[dict[str, Any]]] = []
    for word in sorted(words, key=lambda w: (round(float(w["top"])), float(w["x0"]))):
        if lines and abs(float(lines[-1][0]["top"]) - float(word["top"])) <= 3:
            lines[-1].append(word)
        else:
            lines.append([word])
    best: tuple[int, float, float] | None = None
    for line in lines:
        texts = [str(w["text"]) for w in line]
        if not any(_AMOUNT_MARKS.sub("", text) in wanted for text in texts):
            continue
        upper = " ".join(texts).upper()
        score = sum(2 for hint in hints if hint in upper)
        score += sum(3 for number in numbers if re.search(rf"(?<!\d){number}(?!\d)", upper))
        if day is not None and re.search(rf"(?<!\d)0?{day}(?!\d)", upper):
            score += 1
        top = min(float(w["top"]) for w in line)
        bottom = max(float(w["bottom"]) for w in line)
        if best is None or score > best[0]:
            best = (score, top, bottom)
    return None if best is None else (best[1], best[2])


def render_band(data: bytes, page_number: int, top: float, bottom: float, dpi: int) -> bytes:
    """The strip of a PDF page between ``top`` and ``bottom`` (points), as PNG."""
    pdf = pdfium.PdfDocument(data)
    try:
        page = pdf[page_number - 1]
        try:
            scale = dpi / 72
            image = page.render(scale=scale).to_pil()
        finally:
            page.close()
    finally:
        pdf.close()
    upper = max(0, int((top - ROW_SNIPPET_PADDING) * scale))
    lower = min(image.height, int((bottom + ROW_SNIPPET_PADDING) * scale))
    strip = image.crop((0, upper, image.width, max(lower, upper + 1)))
    out = io.BytesIO()
    (strip if strip.mode in ("RGB", "L") else strip.convert("RGB")).save(out, format="PNG")
    return out.getvalue()
