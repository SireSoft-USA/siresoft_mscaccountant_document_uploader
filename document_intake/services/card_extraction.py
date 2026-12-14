"""Extraction of a credit card statement.

PDFs whose rows can be read from the text (dates, details, amount on one line) are read by
code alone; the model is asked only for summary values the text does not label. Otherwise
(scans, unknown layouts) the model reads each page that holds transactions, each answer is
checked with Pydantic, and code merges and checks them (``extraction.statement_processor``).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from document_intake.conf import intake_settings
from document_intake.exceptions import MalformedModelOutput
from document_intake.extraction import parsing, prompts, quality, schemas
from document_intake.extraction import statement_processor as processor
from document_intake.models import DocType
from document_intake.providers.base import ExtractionProvider, ModelRequest

if TYPE_CHECKING:
    from .extraction import PreparedInput

logger = logging.getLogger(__name__)

ATTEMPTS = 2  # the first call plus one retry


def _ask(
    provider: ExtractionProvider, request: ModelRequest, page: int
) -> tuple[processor.PrintedPage, str]:
    for attempt in range(ATTEMPTS):
        response = provider.complete_json(request)
        try:
            return processor.PrintedPage.model_validate(response.data), response.model_name
        except ValidationError as exc:
            # Only counts go to the log: the error text would contain document content.
            logger.warning(
                "card page did not validate",
                extra={"page": page, "attempt": attempt + 1, "errors": exc.error_count()},
            )
    raise MalformedModelOutput(f"Page {page}: the model output does not match the schema.")


def extract_card_statement(
    provider: ExtractionProvider,
    prepared: PreparedInput,
    record: quality.ExtractionRecord | None = None,
) -> tuple[dict[str, Any], str]:
    """(merged statement data, model name), with how it was read in ``data["extraction"]``."""
    record = record or quality.ExtractionRecord(primary="pdf_text")
    data, model = _extract(provider, prepared, record)
    record.quality = quality.assess_card(
        data,
        None if prepared.vision else processor.count_rows(processor.split_pages(prepared.text)),
    )
    data["extraction"] = record.as_dict()
    logger.info(
        "card statement read",
        extra={
            "primary": record.primary,
            "quality": record.quality.status.value,
            "model_calls": len(record.calls),
        },
    )
    return data, model


def _extract(
    provider: ExtractionProvider, prepared: PreparedInput, record: quality.ExtractionRecord
) -> tuple[dict[str, Any], str]:
    system = prompts.card_system_prompt(str(intake_settings.DEFAULT_CURRENCY))
    task = prompts.TASK_PROMPTS[DocType.CREDIT_CARD_STATEMENT]
    schema = schemas.SCHEMA_FOR_TYPE[DocType.CREDIT_CARD_STATEMENT]
    pages = processor.split_pages(prepared.checking_text)

    if not prepared.vision and intake_settings.CARD_ROWS_FROM_TEXT:
        rows = processor.rows_from_text(pages)
        if rows:
            record.primary = "pdf_text"
            return _from_text(provider, prepared, pages, rows, system, schema)
        # The row layout is not one code reads: the model copies the pages with rows.
        record.fallback_reasons = ["row_layout_not_recognised"]
    record.primary = "vision" if prepared.vision else "model_pages"

    requests: list[tuple[int, ModelRequest]] = []
    if prepared.vision:
        count = len(prepared.images)
        # With OCR text for every page, pages without transactions are skipped as for PDFs.
        layout = processor.read_layout(pages) if len(pages) == count else None
        for number, image in enumerate(prepared.images, 1):
            if layout is not None and not processor.needs_model(pages[number - 1], number):
                continue
            card = layout.first_card[number] if layout is not None else ""
            user = prompts.card_page_prompt(task, number, count, card)
            ocr = prepared.ocr_pages([number])
            if ocr is not None:
                request = ModelRequest(system, prompts.ocr_user_prompt(user, ocr[0]), schema)
            else:
                request = ModelRequest(system, user, schema, images=(image,), vision=True)
            requests.append((number, request))
    else:
        layout = processor.read_layout(pages)
        dated = {row.page for row in layout.rows}
        for number, page in enumerate(pages, 1):
            if not processor.needs_model(page, number):
                continue
            # When transaction rows are recognised, only their pages (and the first, with the
            # summary) are sent: a rewards list repeats purchases (seen on Amex, page 8).
            if dated and number != 1 and number not in dated:
                continue
            user = prompts.card_page_prompt(task, number, len(pages), layout.first_card[number])
            request = ModelRequest(system, prompts.text_user_prompt(user, page), schema)
            requests.append((number, request))

    answers: list[tuple[int, processor.PrintedPage]] = []
    model = ""
    for number, request in requests:
        answer, model = _ask(provider, request, number)
        answers.append((number, answer))
    data = processor.merge_pages(answers, pages)

    # Printed rows the model left out (for example the last row under a new card header):
    # ask once more with only those lines. Anything still missing fails the row check.
    by_page: dict[int, list[str]] = {}
    # Not for scans: OCR lines can be broken, and the model could make rows out of them.
    for missed in [] if prepared.vision else data["missed_lines"]:
        by_page.setdefault(missed["page"], []).extend(
            line for line in (missed["line"], missed["next_line"]) if line
        )
    for number, lines in by_page.items():
        user = prompts.missed_lines_prompt(task, number, lines)
        answer, model = _ask(provider, ModelRequest(system, user, schema), number)
        blank = processor.PrintedPage(
            summary=processor.PrintedSummary(),
            section_totals=[],
            transactions=answer.transactions,
        )
        answers.append((number, blank))
    if by_page:
        logger.info("asked again for missed rows", extra={"pages": sorted(by_page)})
        data = processor.merge_pages(answers, pages)
    _settle_balances(provider, prepared, data, pages, system, schema)
    return data, model


TEXT_MODEL_NAME = "pdf-text"


def _from_text(
    provider: ExtractionProvider,
    prepared: PreparedInput,
    pages: list[str],
    rows: list[dict[str, Any]],
    system: str,
    schema: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """The statement from its own text. The model is asked once, for the summary, only if the
    text does not label the previous balance, the new balance or a date to put rows in a year.
    """
    by_page: dict[int, list[processor.PrintedTransaction]] = {}
    for row in rows:
        fields = {key: value for key, value in row.items() if key != "page"}
        by_page.setdefault(row["page"], []).append(processor.PrintedTransaction(**fields))
    answers = [
        (
            page,
            processor.PrintedPage(
                summary=processor.PrintedSummary(), section_totals=[], transactions=items
            ),
        )
        for page, items in sorted(by_page.items())
    ]
    data = processor.merge_pages(answers, pages)
    model = TEXT_MODEL_NAME
    dated = data["statement_date"] or data["statement_period_end"]
    if data["opening_balance"] is None or data["closing_balance"] is None or not dated:
        summary_page = next(
            (n for n, page in enumerate(pages, 1) if processor.needs_model(page, n)), 1
        )
        request = ModelRequest(system, prompts.summary_prompt(pages[summary_page - 1]), schema)
        answer, model = _ask(provider, request, summary_page)
        # The text's own values still win in the merge; the model fills what is missing.
        answers.append(
            (
                summary_page,
                processor.PrintedPage(summary=answer.summary, section_totals=[], transactions=[]),
            )
        )
        data = processor.merge_pages(answers, pages)
    data["rows_from_text"] = True
    _settle_balances(provider, prepared, data, pages, system, schema)
    return data, model


def _amount(value: Any) -> Decimal | None:
    try:
        return parsing.parse_printed_amount(value)
    except parsing.ParseError:
        return None


def _options(*values: Any) -> list[Decimal]:
    """Each read value, then the same without its sign, without repeats."""
    found: list[Decimal] = []
    for value in values:
        amount = _amount(value)
        if amount is None:
            continue
        for option in (amount, abs(amount)):
            if option not in found:
                found.append(option)
    return found


def _settle_balances(
    provider: ExtractionProvider,
    prepared: PreparedInput,
    data: dict[str, Any],
    pages: list[str],
    system: str,
    schema: dict[str, Any],
) -> None:
    """When previous - credits + debits is not the new balance, look again.

    Seen with qwen2.5:7b on Scotia: both balances came back with a minus. First the read
    values are tried without their sign; then the model is asked for the summary alone.
    A pair is taken only if the transactions explain it. Otherwise nothing changes and the
    closing check fails as before.
    """
    lines = parsing.build_lines(DocType.CREDIT_CARD_STATEMENT, data)
    if not lines or any(line.debit is None and line.credit is None for line in lines):
        return  # missing amounts: the row check reports that, balances cannot be judged
    printed_rows = processor.count_rows(pages)
    if printed_rows is not None and printed_rows != len(lines):
        return  # rows are missing or extra: that explains the gap, the row check reports it
    debits = sum((line.debit or Decimal("0") for line in lines), Decimal("0"))
    credits = sum((line.credit or Decimal("0") for line in lines), Decimal("0"))
    before, after = _amount(data["opening_balance"]), _amount(data["closing_balance"])
    if before is not None and after is not None and before - credits + debits == after:
        return
    # The text's values first, then the model's own (an OCR misread must not win).
    model = data.get("summary_model") or {}
    previous = _options(data["opening_balance"], model.get("previous_balance"))
    new = _options(data["closing_balance"], model.get("new_balance"))
    pair = processor.choose_balances(previous, new, credits, debits)
    if pair is None:
        ocr = prepared.ocr_pages([1])
        if ocr is not None:
            request = ModelRequest(system, prompts.summary_prompt(ocr[0]), schema)
        elif prepared.vision:
            request = ModelRequest(
                system,
                prompts.summary_prompt("(see the attached page image)"),
                schema,
                images=prepared.images[:1],
                vision=True,
            )
        elif pages:
            summary_page = next(
                (page for page in pages if processor.needs_model(page, 1)), pages[0]
            )
            request = ModelRequest(system, prompts.summary_prompt(summary_page), schema)
        else:
            return
        answer, _ = _ask(provider, request, 1)
        pair = processor.choose_balances(
            [*previous, *_options(answer.summary.previous_balance)],
            [*new, *_options(answer.summary.new_balance)],
            credits,
            debits,
        )
    if pair is None:
        return
    data["opening_balance"], data["closing_balance"] = str(pair[0]), str(pair[1])
    data["summary"]["previous_balance"], data["summary"]["new_balance"] = map(str, pair)
    data["balances_rechecked"] = True
    logger.info("balances re-read")
