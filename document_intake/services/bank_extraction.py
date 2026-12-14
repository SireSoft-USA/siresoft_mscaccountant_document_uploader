"""Extraction of a bank account statement.

PDFs whose rows can be read from the text are read by code alone. Scans and other layouts
go to the model one page at a time; it only copies what is printed. Either way, withdrawals
and deposits are decided from the printed balances (``extraction.bank_processor``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from document_intake.conf import intake_settings
from document_intake.exceptions import ExtractionError, MalformedModelOutput
from document_intake.extraction import bank_layout, ocr_layout, prompts, quality, schemas, sources
from document_intake.extraction import bank_processor as bank
from document_intake.extraction import statement_processor as card
from document_intake.providers.base import ExtractionProvider, ModelRequest

from .model_calls import RecordingProvider

if TYPE_CHECKING:
    from .extraction import PreparedInput

logger = logging.getLogger(__name__)

ATTEMPTS = 2  # the first call plus one retry
TEXT_MODEL_NAME = "pdf-text"
OCR_MODEL_NAME = "ocr-text"  # a scan read by code from Tesseract's words, no model


def _ask(
    provider: ExtractionProvider, request: ModelRequest, page: int
) -> tuple[bank.BankPage, str]:
    for attempt in range(ATTEMPTS):
        response = provider.complete_json(request)
        try:
            return bank.BankPage.model_validate(response.data), response.model_name
        except ValidationError as exc:
            # Only counts go to the log: the error text would contain document content.
            logger.warning(
                "bank page did not validate",
                extra={"page": page, "attempt": attempt + 1, "errors": exc.error_count()},
            )
    raise MalformedModelOutput(f"Page {page}: the model output does not match the schema.")


# Problems the model can help with: rows or lines the text reading could not make sense of.
# Ambiguous directions and repeated rows go to a person instead: the model reads the same
# text and cannot see the columns either.
FALLBACK_PROBLEMS = frozenset(
    {
        "no_rows",
        "lines_not_understood",
        "rows_do_not_add_up",
        "closing_mismatch",
        "rows_without_amount",
        "rows_without_date",
        "balance_missing",
    }
)


PAGE_PROBLEMS = frozenset(
    {"lines_not_understood", "rows_do_not_add_up", "rows_without_amount", "rows_without_date"}
)


class _Pages:
    """The model's copy of a page, asked at most once per page and extraction."""

    def __init__(
        self, provider: ExtractionProvider, prepared: PreparedInput, pages: list[str]
    ) -> None:
        self.provider, self.prepared, self.pages = provider, prepared, pages
        self.answers: dict[int, bank.BankPage] = {}
        self.model = ""

    def numbers(self) -> list[int]:
        """Pages worth sending: for a scan every page with a number on it (by OCR, when OCR
        read every page), for a PDF every page with an amount."""
        if self.prepared.vision:
            count = len(self.prepared.images)
            ocr = self.pages if len(self.pages) == count else None
            return [
                n
                for n in range(1, count + 1)
                if ocr is None or n == 1 or any(c.isdigit() for c in ocr[n - 1])
            ]
        return [n for n, page in enumerate(self.pages, 1) if card.needs_model(page, n)]

    def ask(self, numbers: list[int]) -> list[tuple[int, bank.BankPage]]:
        for number in numbers:
            if number not in self.answers:
                self.answers[number], self.model = _ask(
                    self.provider, self._request(number), number
                )
        return [(number, self.answers[number]) for number in numbers]

    def _request(self, number: int) -> ModelRequest:
        system = _system()
        if self.prepared.vision:
            count = len(self.prepared.images)
            ocr = self.prepared.ocr_pages([number])
            if ocr is not None:
                task = prompts.bank_page_prompt(number, count)
                return ModelRequest(
                    system, prompts.ocr_user_prompt(task, ocr[0]), schemas.BANK_PAGE_SCHEMA
                )
            user = prompts.image_user_prompt(prompts.bank_page_prompt(number, count), 1)
            image = self.prepared.images[number - 1]
            return ModelRequest(
                system, user, schemas.BANK_PAGE_SCHEMA, images=(image,), vision=True
            )
        user = prompts.bank_page_prompt(number, len(self.pages))
        return ModelRequest(
            system, prompts.text_user_prompt(user, self.pages[number - 1]), schemas.BANK_PAGE_SCHEMA
        )


def extract_bank_statement(
    provider: ExtractionProvider,
    prepared: PreparedInput,
    record: quality.ExtractionRecord | None = None,
) -> tuple[dict[str, Any], str] | None:
    """(statement data, model name), or None to use the older single request.

    Digital PDFs: the text is read by code first. The model is asked only when a measurable
    check fails, only for the pages the problem is on, and its reading is kept only if the
    same checks find it better. Scans and layouts code does not recognise: the model copies
    each page. Either way code decides withdrawals and deposits, and the result records how
    it was read (``structured_data["extraction"]``).
    """
    record = record or quality.ExtractionRecord(primary="pdf_text")
    pages = card.split_pages(prepared.checking_text)
    reader = _Pages(provider, prepared, pages)
    if not prepared.vision and intake_settings.BANK_ROWS_FROM_TEXT:
        reading = _read_pdf(reader, record)
        if reading is not None:
            return _text_first(reader, reading, record)
        record.fallback_reasons = ["row_layout_not_recognised"]
    if prepared.vision:
        scan = _read_scan(reader, record)
        if scan is not None:
            return _text_first(*scan, record)
    if not intake_settings.BANK_MODEL_BY_PAGE:
        return None
    record.primary = "vision" if prepared.vision else "model_pages"
    data = _by_page(reader)
    record.quality = quality.assess_bank(data)
    return _finish(data, reader.model, record)


def _finish(
    data: dict[str, Any], model: str, record: quality.ExtractionRecord
) -> tuple[dict[str, Any], str]:
    data["extraction"] = record.as_dict()
    if record.quality is not None:
        logger.info(
            "bank statement read",
            extra={
                "primary": record.primary,
                "quality": record.quality.status.value,
                "fallback": record.fallback_outcome,
                "fallback_pages": record.fallback_pages,
                "model_calls": len(record.calls),
            },
        )
    return data, model


_ORDER = [
    quality.Quality.SUCCESS,
    quality.Quality.AMBIGUOUS,
    quality.Quality.PARTIAL,
    quality.Quality.FAILED,
]


def _better(
    other: quality.QualityReport,
    other_data: dict[str, Any],
    report: quality.QualityReport,
    data: dict[str, Any],
) -> bool:
    """The model's reading wins only on evidence: a better status, or the same status with
    more rows proven by the printed balances. Fewer problems alone is not enough: a reading
    that leaves rows out has fewer of them."""
    a, b = _ORDER.index(other.status), _ORDER.index(report.status)
    if a != b:
        return a < b
    return _proven(other_data) > _proven(data)


def _proven(data: dict[str, Any]) -> int:
    return sum(1 for row in data["transactions"] if row.get("decided_by") == "balance")


@dataclass
class _Reading:
    """One reading of a digital PDF by code: its rows, the stored data and its checks."""

    primary: str  # "pdf_text", "pdf_positions" or "ocr_positions"
    statement: bank.ReadStatement
    data: dict[str, Any]
    model: str
    report: quality.QualityReport


def _reading(
    reader: _Pages, statement: bank.ReadStatement, record: quality.ExtractionRecord, primary: str
) -> _Reading:
    data, model = _from_text(reader, statement, record)
    return _Reading(primary, statement, data, model, quality.assess_bank(data, statement.unread))


def _read_pdf(reader: _Pages, record: quality.ExtractionRecord) -> _Reading | None:
    """The PDF read by code: its text lines first. Only when that reading is not complete
    are the rows read again from where each amount sits under the column headings
    (``bank_layout``); that reading is kept only if the same checks find it better. A
    statement the text reads completely is never read a second way."""
    statement = bank.rows_from_text(reader.pages)
    text = None if statement is None else _reading(reader, statement, record, "pdf_text")
    if text is not None and text.report.status == quality.Quality.SUCCESS:
        return text
    positions = _from_positions(reader)
    if positions is None:
        return text
    other = _reading(reader, positions, record, "pdf_positions")
    if text is None or _better(other.report, other.data, text.report, text.data):
        logger.info(
            "bank rows read by column position",
            extra={"quality": other.report.status.value, "rows": len(positions.rows)},
        )
        return other
    return text


def _from_positions(reader: _Pages) -> bank.ReadStatement | None:
    """Rows placed by column position, or None (no heading found, setting off, or the
    reader failed: the text reading then stands, as before this reader existed)."""
    if not intake_settings.BANK_ROWS_FROM_POSITIONS or not reader.prepared.pdf:
        return None
    try:
        chars = sources.read_pdf_chars(reader.prepared.pdf)
        pages = bank_layout.pages_from_positions(chars, intake_settings.BANK_COLUMN_HEADINGS)
        if pages is None or len(pages) != len(reader.pages):
            return None
        return bank.rows_from_text(pages)
    except Exception as exc:  # a new reader must never fail an extraction that worked before
        logger.warning("column position reading failed", extra={"error": type(exc).__name__})
        return None


def _read_scan(reader: _Pages, record: quality.ExtractionRecord) -> tuple[_Pages, _Reading] | None:
    """A scanned PDF read by code: Tesseract's words placed under the column headings, as
    for a digital PDF. None (the vision model then reads every page, as before this reader
    existed) when it is off, Tesseract or the PDF cannot be read, no heading or no row is
    found, or the reading fails its checks entirely. Pages it reads but cannot prove go to
    the vision model one by one, like a digital PDF's (``_text_first``)."""
    prepared = reader.prepared
    if not (intake_settings.BANK_ROWS_FROM_OCR and intake_settings.OCR_ENABLED and prepared.pdf):
        return None
    try:
        words = sources.ocr_pdf_words(prepared.pdf)
        pages = bank_layout.pages_from_positions(
            words, intake_settings.BANK_COLUMN_HEADINGS, ocr=True
        )
        if pages is None or len(pages) != len(prepared.images):
            return None
        statement = bank.rows_from_text(pages)
        if statement is None:
            return None
        scan = _Pages(reader.provider, prepared, [ocr_layout.page_text(page) for page in words])
        scan.answers = reader.answers  # one model answer per page, whichever reading asks
        reading = _reading(scan, statement, record, "ocr_positions")
    except Exception as exc:  # a new reader must never fail an extraction that worked before
        logger.warning("scan position reading failed", extra={"error": type(exc).__name__})
        return None
    logger.info(
        "bank rows read from scan by column position",
        extra={"quality": reading.report.status.value, "rows": len(statement.rows)},
    )
    if reading.report.status == quality.Quality.FAILED:
        return None
    # Totals printed on a scan are read by OCR and can be misread: a warning, not an error.
    reading.data["bank"]["rows_from_text"] = False
    return scan, reading


def _text_first(
    reader: _Pages, reading: _Reading, record: quality.ExtractionRecord
) -> tuple[dict[str, Any], str]:
    statement, data, model, report = reading.statement, reading.data, reading.model, reading.report
    record.primary, record.primary_quality, record.quality = reading.primary, report, report
    reasons = [p for p in report.problems if p.code in FALLBACK_PROBLEMS]
    if not reasons or not intake_settings.BANK_MODEL_BY_PAGE:
        return _finish(data, model, record)

    # Pages a row-level problem points at; a statement-wide one (closing balance off, a
    # balance not found) sends every page with rows only when nothing narrows it down.
    numbers = sorted({page for p in reasons if p.code in PAGE_PROBLEMS for page in p.pages})
    numbers = numbers or sorted({page for p in reasons for page in p.pages}) or reader.numbers()
    numbers = [n for n in numbers if 1 <= n <= len(reader.pages)]
    record.fallback_reasons = [p.code for p in reasons]
    record.fallback_pages = numbers
    logger.info(
        "bank text reading incomplete; asking the model",
        extra={"reasons": record.fallback_reasons, "pages": numbers},
    )
    provider = reader.provider
    try:
        if isinstance(provider, RecordingProvider):
            with provider.purpose("fallback_page"):
                answers = reader.ask(numbers)
        else:
            answers = reader.ask(numbers)
    except ExtractionError as exc:
        # The text reading stands; the problems it has go to the reviewer.
        record.fallback_outcome, record.fallback_error = "failed", type(exc).__name__
        logger.warning("model fallback failed", extra={"error": type(exc).__name__})
        return _finish(data, model, record)

    merged = bank.replace_pages(statement, bank.rows_from_pages(answers), numbers)
    summary = dict(data.get("summary_read") or {})
    found = bank.check_model_summary(bank.model_summary(answers), reader.pages)
    for key, value in found.items():
        if not summary.get(key):
            summary[key] = value
    scanned = reader.prepared.vision
    text = "\n".join(reader.pages) if scanned else reader.prepared.text
    other = bank.build_data(merged, summary, in_text=bank.text_amounts(text), from_text=False)
    # A digital PDF's totals are printed text; a scan's are read by OCR (a warning only).
    other["bank"]["rows_from_text"] = not scanned
    other_report = quality.assess_bank(other, merged.unread)
    readings = {
        reading.primary: _compact(data, report),
        "model_pages": _compact(other, other_report, numbers),
    }
    differences = _differences(data, other, numbers)
    # A page the model returned without rows, where the first reading found some, would
    # only make the statement shorter: never better, whatever the checks then say.
    emptied = any(d["rows_model"] == 0 < d["rows_text"] for d in differences)
    if not emptied and _better(other_report, other, report, data):
        record.fallback_outcome, record.quality = "used", other_report
        chosen, model = other, reader.model
    else:
        record.fallback_outcome = "kept_text"
        chosen = data
    chosen["readings"], chosen["differences"] = readings, differences
    return _finish(chosen, model, record)


def _compact(
    data: dict[str, Any], report: quality.QualityReport, pages: list[int] | None = None
) -> dict[str, Any]:
    """One reading, kept next to the chosen one so nothing is silently overwritten."""
    keys = ("date", "description", "debit", "credit", "balance", "page")
    rows = [
        {key: row.get(key) for key in keys}
        for row in data["transactions"]
        if pages is None or row.get("page") in pages
    ]
    return {
        "opening_balance": data["opening_balance"],
        "closing_balance": data["closing_balance"],
        "transactions": rows,
        "quality": report.as_dict(),
    }


def _differences(
    text: dict[str, Any], model: dict[str, Any], pages: list[int]
) -> list[dict[str, Any]]:
    """Per page sent to the model: rows and amounts in one reading but not the other."""
    found = []
    for number in pages:

        def amounts(data: dict[str, Any], number: int = number) -> list[str]:
            return sorted(
                str(row.get("debit") or row.get("credit"))
                for row in data["transactions"]
                if row.get("page") == number
            )

        a, b = amounts(text), amounts(model)
        only_text = [x for x in a if x not in b or a.count(x) > b.count(x)]
        only_model = [x for x in b if x not in a or b.count(x) > a.count(x)]
        found.append(
            {
                "page": number,
                "rows_text": len(a),
                "rows_model": len(b),
                "only_in_text": sorted(set(only_text)),
                "only_in_model": sorted(set(only_model)),
            }
        )
    return found


def _system() -> str:
    return prompts.bank_system_prompt(str(intake_settings.DEFAULT_CURRENCY))


def _general(summary: dict[str, Any], text: str) -> None:
    """Institution and currency, when not printed next to a label."""
    if not summary.get("institution"):
        summary["institution"] = bank.institution_in(text)
    if not summary.get("currency"):
        summary["currency"] = bank.currency_in(text, str(intake_settings.DEFAULT_CURRENCY))


def _from_text(
    reader: _Pages, statement: bank.ReadStatement, record: quality.ExtractionRecord
) -> tuple[dict[str, Any], str]:
    pages = reader.pages
    summary = bank.read_summary(pages, bank.text_lines_of_rows(pages))
    for key, value in statement.summary.items():
        summary.setdefault(key, value)
    _general(summary, reader.prepared.text or "\n".join(pages))
    model = OCR_MODEL_NAME if reader.prepared.vision else TEXT_MODEL_NAME
    opening, closing = bank.choose_balances(statement, summary)
    _, end = bank.period_dates(summary)
    if (opening is None or closing is None or end is None) and intake_settings.BANK_MODEL_BY_PAGE:
        # Asked once, for what the text does not label; the text's own values still win.
        try:
            ((_, answer),) = reader.ask([1])
        except ExtractionError as exc:
            record.fallback_error = type(exc).__name__
            logger.warning("summary request failed", extra={"error": type(exc).__name__})
        else:
            model = reader.model
            found = bank.check_model_summary(bank.model_summary([(1, answer)]), pages)
            for key, value in found.items():
                if not summary.get(key):
                    summary[key] = value
    data = bank.build_data(statement, summary, in_text=None, from_text=True)
    # What the text labels, kept so pages read again by the model merge into the same summary.
    data["summary_read"] = {
        key: str(value) if isinstance(value, Decimal) else value for key, value in summary.items()
    }
    logger.info("bank statement read from text", extra={"rows": len(statement.rows)})
    return data, model


def _by_page(reader: _Pages) -> dict[str, Any]:
    answers = reader.ask(reader.numbers())
    statement = bank.rows_from_pages(answers)
    summary = bank.check_model_summary(bank.model_summary(answers), reader.pages)
    _general(summary, reader.prepared.checking_text)
    in_text = bank.text_amounts(reader.prepared.checking_text)
    return bank.build_data(statement, summary, in_text=in_text, from_text=False)
