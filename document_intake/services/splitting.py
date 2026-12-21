"""One uploaded PDF that holds several invoices or receipts becomes one document per part.

Called by extraction once the pages have been read (PDF text or OCR) and the type is known,
before the model is asked anything. Each part is a new PDF of its own pages, linked to the
file it came from (``split_from``) and queued for extraction like an upload. The file
itself is kept unchanged with status ``split``.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Sequence
from pathlib import PurePosixPath

from django.core.files.base import ContentFile
from django.db import transaction

from document_intake.conf import intake_settings
from document_intake.extraction import page_split, sources, statement_split
from document_intake.extraction import statement_processor as processor
from document_intake.models import AuditAction, DocType, Document, DocumentStatus

from . import audit, lifecycle

logger = logging.getLogger(__name__)

SPLIT_TYPES = (DocType.RECEIPT, DocType.INVOICE)
STATEMENT_TYPES = (DocType.BANK_STATEMENT, DocType.CREDIT_CARD_STATEMENT)


def parts_of(
    document: Document, doc_type: str, page_text: str, scanned: bool = False
) -> list[list[int]]:
    """The page groups when ``document`` should be split; [] when it is read as one.

    ``scanned``: the page text was read by OCR (statements then need two signs of a new
    statement, ``statement_split``)."""
    if document.mime_type != "application/pdf" or document.split_from_id is not None:
        return []  # not a PDF, or already a part
    pages = processor.split_pages(page_text)
    if len(pages) < 2:
        return []
    if doc_type in STATEMENT_TYPES:
        if not intake_settings.SPLIT_STATEMENTS:
            return []
        card = doc_type == DocType.CREDIT_CARD_STATEMENT
        groups = statement_split.statement_groups(pages, card=card, scanned=scanned)
        if len(groups) > 1:
            logger.info(
                "statements found in one file",
                extra={"document_id": str(document.id), "statements": len(groups)},
            )
            return groups
        return []
    if not intake_settings.SPLIT_MULTI_DOCUMENT_PDFS or doc_type not in SPLIT_TYPES:
        return []
    if str(intake_settings.SPLIT_BY) == "page":
        # Every page a document of its own (SPLIT_BY="invoice" keeps an invoice's pages
        # together). An invoice over two pages then gives two parts.
        return [[number] for number in range(1, len(pages) + 1)]
    groups = page_split.page_groups(pages)
    return groups if len(groups) > 1 else []


def _name(original: str, pages: Sequence[int]) -> str:
    path = PurePosixPath(original)
    stem = path.stem or "document"
    label = page_split.pages_label(pages)
    name = f"{stem} ({label}){path.suffix or '.pdf'}"
    if len(name) > 255:
        name = f"{stem[: 255 - len(label) - 10]} ({label}).pdf"
    return name


def split_document(
    document: Document,
    data: bytes,
    groups: Sequence[Sequence[int]],
    detected: str = "",
    ocr_text: str = "",
) -> list[Document]:
    """Store each group of pages as a new document, queue it, and mark ``document`` split.

    ``ocr_text``: the scanned file's OCR text ("--- Page n ---" pages); each part keeps the
    text of its own pages, so it is not read by OCR again."""
    ocr_pages = processor.split_pages(ocr_text)
    parts: list[Document] = []
    try:
        with transaction.atomic():
            for pages in groups:
                content = sources.pdf_pages(data, pages)
                part = Document(
                    uploaded_by=document.uploaded_by,
                    owner_reference=document.owner_reference,
                    request_reference=document.request_reference,
                    company_name=document.company_name,
                    original_filename=_name(document.original_filename, pages),
                    mime_type=document.mime_type,
                    size_bytes=len(content),
                    sha256=hashlib.sha256(content).hexdigest(),
                    doc_type=document.doc_type,
                    # The type was checked on the whole file: the parts keep its answer.
                    detected_doc_type=detected if document.verify_doc_type else "",
                    verify_doc_type=False,
                    split_from=document,
                    source_first_page=pages[0],
                    source_last_page=pages[-1],
                    source_page_numbers=list(pages),
                    ocr_text=_pages_text(ocr_pages, pages),
                )
                # The storage name is built from the part's own id (see document_upload_to).
                part.file.save(part.original_filename, ContentFile(content), save=False)
                parts.append(part)
                part.save()
                audit.record(
                    AuditAction.UPLOAD,
                    part,
                    None,
                    size_bytes=len(content),
                    mime_type=part.mime_type,
                    split_from=str(document.id),
                    pages=list(pages),
                )
            if detected:
                document.detected_doc_type = detected
                document.save(update_fields=["detected_doc_type", "updated_at"])
            lifecycle.transition(
                document,
                DocumentStatus.SPLIT,
                action=AuditAction.SPLIT,
                parts=[str(part.id) for part in parts],
                pages=[list(pages) for pages in groups],
            )
            ids = [part.id for part in parts]
            transaction.on_commit(lambda: _enqueue(ids))
    except Exception:
        for part in parts:  # no orphaned files when the database write failed
            part.file.delete(save=False)
        raise
    logger.info("document split", extra={"document_id": str(document.id), "parts": len(parts)})
    return parts


def _pages_text(ocr_pages: Sequence[str], pages: Sequence[int]) -> str:
    """The OCR text of ``pages`` (numbered from 1), renumbered from 1; "" when OCR did not
    read them all."""
    if not ocr_pages or any(n < 1 or n > len(ocr_pages) for n in pages):
        return ""
    return sources.joined_pages([ocr_pages[n - 1] for n in pages])


def _enqueue(ids: Sequence[uuid.UUID]) -> None:
    from .upload import _enqueue_extraction

    for part_id in ids:
        _enqueue_extraction(part_id)
