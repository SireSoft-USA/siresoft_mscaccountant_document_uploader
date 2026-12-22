"""Extraction pipeline: route the document, call the provider, store a new result version.

Runs in the Celery worker. Slow work (PDF parsing, model calls) happens outside database
transactions; only the short status change and the final write are transactional.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

from django.db import connection, transaction
from django.db.models import Max

from document_intake.conf import intake_settings
from document_intake.exceptions import (
    ContextTooSmall,
    DocumentTooLarge,
    ExtractionError,
    InvalidTransition,
    ProviderUnavailable,
)
from document_intake.extraction import (
    categories,
    chunks,
    invoice_text,
    parsing,
    prompts,
    quality,
    schemas,
    sources,
    statement_split,
    type_evidence,
)
from document_intake.extraction import statement_processor as processor
from document_intake.models import (
    AuditAction,
    DocType,
    Document,
    DocumentStatus,
    ExtractedField,
    ExtractedLine,
    ExtractionMethod,
    ExtractionResult,
)
from document_intake.providers.base import (
    ExtractionProvider,
    ModelRequest,
    ModelResponse,
    get_provider,
)
from document_intake.signals import document_extracted

from . import (
    audit,
    bank_extraction,
    card_extraction,
    journal,
    lifecycle,
    receipts,
    splitting,
    validation,
)
from .model_calls import RecordingProvider

logger = logging.getLogger(__name__)

RUNNABLE_STATUSES = (DocumentStatus.UPLOADED, DocumentStatus.PROCESSING)


@dataclass(frozen=True)
class PreparedInput:
    """What the model will see, decided by routing."""

    method: ExtractionMethod
    page_count: int
    text: str = ""
    images: tuple[bytes, ...] = ()
    # Scans and photos: text read by OCR. Never sent to the model; used to check its answer.
    ocr_text: str = ""
    # PDFs (digital or scanned): the file itself, for readers that need where words sit.
    pdf: bytes = field(default=b"", repr=False)

    @property
    def vision(self) -> bool:
        return self.method in (ExtractionMethod.VISION, ExtractionMethod.VISION_OCR)

    @property
    def pages_not_read(self) -> tuple[int, int] | None:
        """(first, last) of the scanned pages the model does not see; None when it sees all.

        A scan longer than MAX_VISION_PAGES, or than the model's context window holds, is
        read from its first pages only (``first_pages``)."""
        if not self.vision or len(self.images) >= self.page_count:
            return None
        return len(self.images) + 1, self.page_count

    def first_pages(self, count: int) -> PreparedInput:
        """Only the first ``count`` page images, and the OCR text of those pages: the answer
        is checked against the pages the model saw, not against pages it did not."""
        pages = processor.split_pages(self.ocr_text)[:count] if self.ocr_text else []
        ocr = sources.joined_pages(pages) if pages else ""
        return replace(self, images=self.images[:count], ocr_text=ocr)

    def ocr_pages(self, numbers: Sequence[int]) -> list[str] | None:
        """The OCR text of these scanned pages (numbered from 1), to send the model in place
        of their images when SCAN_INPUT is "ocr_text". None means send the images: the
        setting is off, this is not a scan, OCR did not read the page, a page's OCR text is
        too short to trust, or the text is longer than the model context allows."""
        if not self.vision or str(intake_settings.SCAN_INPUT).strip().lower() != "ocr_text":
            return None
        pages = processor.split_pages(self.ocr_text)
        if not numbers or any(n < 1 or n > len(pages) for n in numbers):
            return None
        chosen = [pages[n - 1] for n in numbers]
        minimum = int(intake_settings.MIN_TEXT_CHARS_PER_PAGE)
        if any(len(page.strip()) < minimum for page in chosen):
            return None
        if sum(len(page) for page in chosen) > int(intake_settings.MAX_TEXT_CHARS):
            return None
        logger.info("scan sent as OCR text", extra={"pages": len(chosen)})
        return chosen

    @property
    def too_long(self) -> bool:
        """A digital PDF whose text does not fit one model request (MAX_TEXT_CHARS)."""
        return self.method == ExtractionMethod.PDF_TEXT and len(self.text) > int(
            intake_settings.MAX_TEXT_CHARS
        )

    def text_parts(self) -> list[tuple[list[int], str]]:
        """A too-long text cut at page boundaries: (page numbers, marked text) per part,
        each at most MAX_TEXT_CHARS. DocumentTooLarge when one page alone is longer."""
        pages = processor.split_pages(self.text)
        groups = chunks.page_groups(pages, int(intake_settings.MAX_TEXT_CHARS))
        if not groups:
            raise DocumentTooLarge(TEXT_TOO_LONG)
        return [(numbers, chunks.group_text(pages, numbers)) for numbers in groups]

    def head(self) -> PreparedInput:
        """The first part of a too-long text (enough to tell the document type); the input
        itself otherwise."""
        if not self.too_long:
            return self
        return replace(self, text=self.text_parts()[0][1])

    @property
    def checking_text(self) -> str:
        """The text the model's answer is checked against: the PDF's own text, or OCR."""
        return self.text or self.ocr_text


TEXT_TOO_LONG = "The PDF text is longer than the configured model context allows."


def prepare_input(
    data: bytes, mime_type: str, ocr_text: str = "", *, allow_long: bool = False
) -> PreparedInput:
    """Route a document.

    PDF with a usable text layer -> pdfplumber text (no vision call).
    Scanned PDF or image -> page images for the vision model.

    ``ocr_text``: a scanned PDF's pages already read by OCR (a part of a split file); used
    instead of reading them again when it has one text per page.
    ``allow_long``: a text longer than MAX_TEXT_CHARS is returned (``too_long``) for the
    caller to read in parts, instead of raising DocumentTooLarge.
    """
    if mime_type == "application/pdf":
        pdf = sources.read_pdf_text(io.BytesIO(data))
        if pdf.has_text_layer():
            text = pdf.text
            if len(text) > intake_settings.MAX_TEXT_CHARS and not allow_long:
                raise DocumentTooLarge(TEXT_TOO_LONG)
            return PreparedInput(ExtractionMethod.PDF_TEXT, pdf.page_count, text=text, pdf=data)
        # The model gets at most MAX_VISION_PAGES page images; OCR reads every page, so a
        # file of several invoices is still split, and the rest is reported as not read.
        first = int(intake_settings.MAX_VISION_PAGES)
        images = sources.render_pdf_pages(data, first=first)
        if ocr_text and len(processor.split_pages(ocr_text)) == pdf.page_count:
            logger.info("OCR text reused", extra={"pages": pdf.page_count})
            return PreparedInput(
                ExtractionMethod.VISION_OCR,
                pdf.page_count,
                images=tuple(images),
                ocr_text=ocr_text,
                pdf=data,
            )
        return _vision(pdf.page_count, images, pdf=data)
    if mime_type.startswith("image/"):
        return _vision(1, sources.load_image(data))
    raise ExtractionError(f"No extraction route for content type {mime_type}.")


def _vision(page_count: int, images: list[bytes], pdf: bytes = b"") -> PreparedInput:
    """Scans and photos: page images for the model, and OCR text to check it with. A
    scanned PDF keeps its bytes: OCR reads its pages rendered again, sharper than the
    model's images (``ocr_pdf_text``, ``ocr_pdf_words``)."""
    ocr = sources.ocr_pdf_text(pdf) if pdf else sources.ocr_images(images)
    method = ExtractionMethod.VISION_OCR if ocr else ExtractionMethod.VISION
    return PreparedInput(method, page_count, images=tuple(images), ocr_text=ocr, pdf=pdf)


def _request(prepared: PreparedInput, task: str, schema: dict[str, Any]) -> ModelRequest:
    system = prompts.system_prompt(str(intake_settings.DEFAULT_CURRENCY))
    if prepared.vision:
        ocr = prepared.ocr_pages(range(1, len(prepared.images) + 1))
        if ocr is not None:
            return ModelRequest(
                system, prompts.ocr_user_prompt(task, sources.joined_pages(ocr)), schema
            )
        user = prompts.image_user_prompt(task, len(prepared.images))
        return ModelRequest(system, user, schema, images=prepared.images, vision=True)
    return ModelRequest(system, prompts.text_user_prompt(task, prepared.text), schema)


# The share of the context window page images may fill when fewer are sent: the rest is
# left for the prompt and the answer.
CONTEXT_SHARE_FOR_PAGES = 0.75


def pages_that_fit(pages: int, requested: int, available: int) -> int:
    """How many of ``pages`` page images fit a context window of ``available`` tokens,
    when all of them with the prompt came to ``requested``. Each page is counted with its
    share of the prompt, so the estimate errs on the side of fewer pages."""
    if pages < 1 or requested < 1:
        return 0
    per_page = requested / pages
    return int(available * CONTEXT_SHARE_FOR_PAGES // per_page)


def ask_fitting(
    prepared: PreparedInput, ask: Callable[[PreparedInput], ModelResponse]
) -> tuple[ModelResponse, PreparedInput]:
    """``ask`` the model; when the page images do not fit its context window, ask again
    with the first pages only. Returns the answer and the input it was given."""
    while True:
        try:
            return ask(prepared), prepared
        except ContextTooSmall as exc:
            count = len(prepared.images)
            fit = min(pages_that_fit(count, exc.requested, exc.available), count - 1)
            if not prepared.vision or fit < 1:
                raise
            logger.info(
                "page images do not fit the context window",
                extra={"pages": count, "sent": fit, "context": exc.available},
            )
            prepared = prepared.first_pages(fit)


def classify(provider: ExtractionProvider, prepared: PreparedInput) -> str:
    """Ask the model which of the four document types this is."""
    return classify_fitting(provider, prepared)[0]


def classify_fitting(
    provider: ExtractionProvider, prepared: PreparedInput
) -> tuple[str, PreparedInput]:
    """``classify``, and the input the model could take (fewer pages of a long scan)."""
    if not intake_settings.FEATURE_AUTO_CLASSIFY:
        raise ExtractionError("Auto-detect is disabled; choose a document type.")
    response, used = ask_fitting(
        prepared,
        lambda given: provider.complete_json(
            _request(given, prompts.CLASSIFY_PROMPT, schemas.CLASSIFICATION_SCHEMA)
        ),
    )
    return str(response.data["doc_type"]), used


def _check_type(provider: ExtractionProvider, prepared: PreparedInput, given: str) -> str:
    """What the model takes the file for, when the type was given by someone else (the
    portal's category). Only for a warning: the file is still read as ``given``, and a
    failed check is not a failed document."""
    if not intake_settings.FEATURE_AUTO_CLASSIFY:
        return ""
    try:
        return classify_fitting(provider, prepared)[0]
    except ProviderUnavailable:
        raise
    except ExtractionError as exc:
        logger.warning("type check skipped", extra={"given": given, "error": exc.code})
        return ""


def _start(document_id: uuid.UUID | str) -> Document | None:
    """Claim the document for processing; None if it is not in a runnable state."""
    with transaction.atomic():
        document: Document | None = (
            Document.objects.select_for_update().filter(pk=document_id).first()
        )
        if document is None:
            logger.info(
                "extraction skipped: document deleted", extra={"document_id": str(document_id)}
            )
            return None
        if document.status not in RUNNABLE_STATUSES:
            logger.info(
                "extraction skipped",
                extra={"document_id": str(document.id), "status": document.status},
            )
            return None
        if document.status == DocumentStatus.PROCESSING:
            return document  # resuming after a worker crash or a retry
        return lifecycle.transition(document, DocumentStatus.PROCESSING, error_message="")


@contextmanager
def one_at_a_time(document_id: uuid.UUID | str) -> Iterator[None]:
    """Never extract the same document in two worker processes at once.

    With CELERY_CONCURRENCY above 1 the same document could otherwise run twice in
    parallel: Reprocess clicked twice, or Redis handing a long task (a big scan read on the
    CPU) to a second process after its visibility timeout. A PostgreSQL advisory lock makes
    the second run wait; it then finds the document done and skips, exactly as with one
    process. Other databases (tests on SQLite) run without the lock.
    """
    if connection.vendor != "postgresql":
        yield
        return
    digest = hashlib.blake2b(str(document_id).encode(), digest_size=8).digest()
    key = int.from_bytes(digest, "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [key])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def run_extraction(
    document_id: uuid.UUID | str, provider: ExtractionProvider | None = None
) -> ExtractionResult | None:
    """Extract one document and store result version n+1. Idempotent.

    Returns None when the document is not in a runnable state (already done, approved,
    rejected...), so a re-delivered task is harmless. One document runs in one process at
    a time (``one_at_a_time``).
    """
    with one_at_a_time(document_id):
        return _extract(document_id, provider)


def _extract(
    document_id: uuid.UUID | str, provider: ExtractionProvider | None
) -> ExtractionResult | None:
    document = _start(document_id)
    if document is None:
        return None
    provider = provider or get_provider()
    started = time.monotonic()

    with document.file.open("rb") as fp:
        data = fp.read()
    prepared = prepare_input(data, document.mime_type, document.ocr_text, allow_long=True)
    every_page = prepared.checking_text  # OCR of a long scan: also the pages not sent
    head = prepared.head()  # a long digital text: its type is told from the first part

    doc_type = document.doc_type
    detected = ""
    if doc_type == DocType.AUTO:
        detected, used = classify_fitting(provider, head)
        doc_type = detected
        if used is not head:
            prepared = used  # the model takes no more pages than this at once
    elif document.verify_doc_type:
        detected = _check_type(provider, head, doc_type)

    # Several invoices or receipts in one PDF: each becomes its own document, read alone.
    scanned = prepared.method == ExtractionMethod.VISION_OCR
    parts = splitting.parts_of(document, doc_type, every_page, scanned=scanned)
    if parts:
        splitting.split_document(document, data, parts, detected, every_page if scanned else "")
        return None

    if prepared.too_long and doc_type not in (DocType.INVOICE, DocType.RECEIPT):
        # Only invoices and receipts are read in parts: a statement's balances need every
        # row in one reading.
        raise DocumentTooLarge(TEXT_TOO_LONG)
    unread = prepared.pages_not_read
    if unread is not None:
        if doc_type in (DocType.BANK_STATEMENT, DocType.CREDIT_CARD_STATEMENT):
            # A statement's balances need every page: read in part, it would not add up.
            raise DocumentTooLarge(
                f"Scanned document has {prepared.page_count} pages; vision extraction is "
                f"limited to {len(prepared.images)}."
            )
        prepared = prepared.first_pages(len(prepared.images))

    # Statements record every model call: why, which page, how long, tokens.
    record = quality.ExtractionRecord(primary="pdf_text")
    recording = RecordingProvider(provider, record)
    bank: tuple[dict[str, Any], str] | None = None
    if doc_type == DocType.BANK_STATEMENT:
        bank = bank_extraction.extract_bank_statement(recording, prepared, record)
    if doc_type == DocType.CREDIT_CARD_STATEMENT:
        extracted, model_name = card_extraction.extract_card_statement(recording, prepared, record)
    elif bank is not None:
        extracted, model_name = bank
    else:
        task = prompts.TASK_PROMPTS[doc_type]
        schema = schemas.SCHEMA_FOR_TYPE[doc_type]
        if prepared.too_long:
            extracted, model_name = read_in_parts(provider, prepared, task, schema)
        else:
            response, prepared = ask_fitting(
                prepared, lambda given: provider.complete_json(_request(given, task, schema))
            )
            extracted, model_name = dict(response.data), response.model_name
        unread = prepared.pages_not_read
        if unread is not None:
            # Highlighted on the review screen: these pages are not in the result.
            extracted["pages_not_read"] = {
                "first": unread[0],
                "last": unread[1],
                "read": len(prepared.images),
            }
        if doc_type in (DocType.RECEIPT, DocType.INVOICE):
            # A subtotal the document does not print (the model copied the total) is set
            # aside before anything is stored or checked.
            invoice_text.check_subtotal(
                extracted,
                prepared.checking_text,
                digital=prepared.method == ExtractionMethod.PDF_TEXT,
            )
    if doc_type in splitting.STATEMENT_TYPES:
        # Read as one statement, but the printed page numbers start again: a reviewer checks.
        restarts = statement_split.restarted_pages(
            processor.split_pages(every_page), card=doc_type == DocType.CREDIT_CARD_STATEMENT
        )
        if restarts:
            extracted["page_numbering_restarts"] = restarts
    duration_ms = int((time.monotonic() - started) * 1000)

    return _store(
        document,
        doc_type,
        detected,
        prepared,
        provider,
        extracted,
        model_name,
        duration_ms,
    )


def read_in_parts(
    provider: ExtractionProvider, prepared: PreparedInput, task: str, schema: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """A long digital invoice: each part of its text read alone, the answers joined."""
    parts = prepared.text_parts()
    answers = []
    model_name = ""
    for index, (numbers, text) in enumerate(parts, 1):
        note = chunks.part_note(index, len(parts), numbers)
        part = replace(prepared, text=text)
        response = provider.complete_json(_request(part, f"{task}\n\n{note}", schema))
        answers.append(dict(response.data))
        model_name = response.model_name
    logger.info("long text read in parts", extra={"parts": len(parts)})
    extracted = chunks.merge(answers)
    extracted["read_in_parts"] = len(parts)
    return extracted, model_name


def account_history(document: Document) -> dict[tuple[str, str], str]:
    """(merchant, side) -> the account a reviewer kept for it on this client's approved
    documents, the most recent first. Uncategorized accounts are not decisions."""
    names = journal.accounts()
    rows = (
        ExtractedLine.objects.filter(
            result__document__uploaded_by=document.uploaded_by,
            result__document__owner_reference=document.owner_reference,
            result__document__status__in=(DocumentStatus.APPROVED, DocumentStatus.EXPORTED),
            excluded_by_operator=False,
        )
        .exclude(category="")
        .exclude(result__document=document)
        .order_by("-result__created_at", "line_no")
        .values_list("description", "debit", "credit", "category")[:ACCOUNT_HISTORY_ROWS]
    )
    found: dict[tuple[str, str], str] = {}
    for description, debit, credit, account in rows:
        side = categories.side_of(debit, credit)
        key = categories.merchant_key(description)
        if side and key and not categories.is_uncategorized(account, names):
            found.setdefault((key, side), account)
    return found


ACCOUNT_HISTORY_ROWS = 5000


def proposed_accounts(
    document: Document, doc_type: str, line_rows: Sequence[parsing.LineRow]
) -> dict[int, tuple[str, str]]:
    """Statement rows: line number -> (proposed account, where it came from)."""
    if doc_type not in splitting.STATEMENT_TYPES:
        return {}
    names = journal.accounts()
    rules = intake_settings.ACCOUNT_RULES or []
    history = account_history(document)
    card = doc_type == DocType.CREDIT_CARD_STATEMENT
    proposed = {}
    for row in line_rows:
        side = categories.side_of(row.debit, row.credit)
        if side is None:
            continue
        proposed[row.line_no] = categories.suggest_account(
            row.description, side, card=card, names=names, rules=rules, history=history
        )
    return proposed


def _store(
    document: Document,
    doc_type: str,
    detected: str,
    prepared: PreparedInput,
    provider: ExtractionProvider,
    data: dict[str, Any],
    model_name: str,
    duration_ms: int,
) -> ExtractionResult | None:
    currency = str(intake_settings.DEFAULT_CURRENCY)
    field_rows = parsing.build_fields(doc_type, data, currency)
    line_rows = parsing.build_lines(doc_type, data)
    proposed = proposed_accounts(document, doc_type, line_rows)
    # Section 3, step 3: the type and how sure it is, from the document's own words.
    classification = type_evidence.evidence(
        doc_type, prepared.checking_text, chosen_by_operator=not detected
    ).as_dict()

    with transaction.atomic():
        locked = Document.objects.select_for_update().filter(pk=document.pk).first()
        if locked is None:
            # Deleted while the model was working: nothing to store.
            logger.info(
                "extraction discarded: document deleted", extra={"document_id": str(document.pk)}
            )
            return None
        document = locked
        previous = document.latest_result()
        last = document.results.aggregate(v=Max("version"))["v"] or 0
        result = ExtractionResult.objects.create(
            document=document,
            version=last + 1,
            raw_text=prepared.checking_text,
            structured_data=data,
            extraction_method=prepared.method,
            provider=provider.name,
            model_name=model_name,
            prompt_version=prompts.PROMPT_VERSION,
            duration_ms=duration_ms,
            classification=classification,
        )
        ExtractedField.objects.bulk_create(
            ExtractedField(
                result=result,
                key=row.key,
                label=row.label,
                position=row.position,
                value=row.value.value,
                normalized_value=row.value.normalized_value,
            )
            for row in field_rows
        )
        ExtractedLine.objects.bulk_create(
            ExtractedLine(
                result=result,
                line_no=row.line_no,
                date=row.date,
                description=row.description,
                debit=row.debit,
                credit=row.credit,
                amount=row.amount,
                balance=row.balance,
                tax=row.tax,
                posting_date=row.posting_date,
                transaction_number=row.transaction_number,
                auth_number=row.auth_number,
                card_last4=row.card_last4,
                pre_tax=row.pre_tax,
                quantity=row.quantity,
                unit_price=row.unit_price,
                page=row.page,
                category=proposed.get(row.line_no, ("", ""))[0],
                raw={**row.raw, "account_source": proposed[row.line_no][1]}
                if row.line_no in proposed
                else row.raw,
            )
            for row in line_rows
        )

        receipts.carry_over(previous, result)

        document.extraction_method = prepared.method
        document.page_count = prepared.page_count
        if detected:
            document.detected_doc_type = detected
        document.save(
            update_fields=["extraction_method", "page_count", "detected_doc_type", "updated_at"]
        )
        issues = validation.validate_result(result)
        audit.record(
            AuditAction.EXTRACT,
            document,
            None,
            outcome="success",
            version=result.version,
            method=prepared.method,
            model=model_name,
            prompt_version=prompts.PROMPT_VERSION,
            duration_ms=duration_ms,
            fields=len(field_rows),
            lines=len(line_rows),
            issues=len(issues),
        )
        # Never auto-approved: a person reviews every extraction.
        document = lifecycle.transition(document, DocumentStatus.NEEDS_REVIEW)
        result.document = document
        transaction.on_commit(
            lambda: document_extracted.send(sender=Document, document=document, result=result)
        )

    logger.info(
        "extraction stored",
        extra={
            "document_id": str(document.id),
            "version": result.version,
            "method": prepared.method,
            "duration_ms": duration_ms,
        },
    )
    return result


def mark_failed(document_id: uuid.UUID | str, reason: str) -> None:
    """Dead-letter state: the document needs an operator (fix config, then reprocess)."""
    document = Document.objects.filter(pk=document_id).first()
    if document is None:  # deleted meanwhile; nothing to mark
        return
    try:
        with transaction.atomic():
            lifecycle.transition(
                document, DocumentStatus.FAILED, error_message=reason, reason=reason[:500]
            )
            audit.record(AuditAction.EXTRACT, document, None, outcome="failed")
    except InvalidTransition:
        # Someone already moved it on (e.g. rejected while we worked); keep their decision.
        logger.warning(
            "could not mark failed",
            extra={"document_id": str(document_id), "status": document.status},
        )
        return
    logger.warning("extraction failed", extra={"document_id": str(document_id)})
