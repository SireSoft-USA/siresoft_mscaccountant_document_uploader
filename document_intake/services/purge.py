"""Delete a document permanently: its file and every value read from it.

"Delete" elsewhere only hides a document (soft delete). This removes, for the document and
every invoice split from it:

* the stored file, and the receipt files attached to its card purchases;
* every extraction result with its fields, lines, issues and same-value decisions;
* the Excels kept for the MSC portal (the outbox).

The document's row stays, without its name or fingerprint, marked ``purged_at``: the audit
trail points to it, and the audit trail is not changed (it is append-only; an edit's entry
still holds the values typed then). A new audit entry records who deleted it, and when.
Approved and exported documents cannot be deleted, as with a normal delete.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from document_intake.exceptions import InvalidTransition
from document_intake.models import (
    AuditAction,
    Document,
    ExtractedField,
    ExtractedLine,
    ExtractionResult,
    PortalSend,
    SameValueDecision,
    TransactionReceipt,
    ValidationIssue,
)

from . import audit, lifecycle

logger = logging.getLogger(__name__)

PURGED_NAME = "Deleted document"
_NO_FINGERPRINT = "0" * 64


def _remove(model: type[models.Model], **lookup: Any) -> None:
    """Really delete rows, also of soft-delete models (whose ``delete()`` refuses)."""
    models.QuerySet(model=model).filter(**lookup).delete()


def _purge_one(document: Document, actor: Any, files: list[str]) -> None:
    receipts = TransactionReceipt.all_objects.filter(line__result__document=document)
    files.extend(name for name in receipts.values_list("file", flat=True) if name)
    _remove(TransactionReceipt, line__result__document=document)
    models.QuerySet(model=SameValueDecision).filter(
        Q(document=document) | Q(result__document=document)
    ).delete()
    _remove(ExtractedField, result__document=document)
    _remove(ValidationIssue, result__document=document)
    _remove(ExtractedLine, result__document=document)
    _remove(ExtractionResult, document=document)
    models.QuerySet(model=PortalSend).filter(
        Q(document=document) | Q(portal_document__document=document)
    ).delete()

    if document.file.name:
        files.append(document.file.name)
    now = timezone.now()
    document.file = ""
    document.original_filename = PURGED_NAME
    document.company_name = ""
    document.error_message = ""
    document.ocr_text = ""
    document.sha256 = _NO_FINGERPRINT
    document.purged_at = now
    if document.deleted_at is None:
        document.deleted_at = now
        document.deleted_by = actor if getattr(actor, "is_authenticated", False) else None
    document.save()
    audit.record(AuditAction.DELETE, document, actor, permanent=True)


def purge_document(document: Document, actor: Any) -> int:
    """Delete ``document`` (and the invoices split from it) permanently. How many documents.

    Raises:
        InvalidTransition: approved or exported (also any invoice split from it).
    """
    files: list[str] = []
    with transaction.atomic():
        locked: Document = Document.all_objects.select_for_update().get(pk=document.pk)
        if locked.purged_at is not None:
            return 0
        parts = list(
            Document.all_objects.select_for_update()
            .filter(split_from=locked)
            .order_by("source_first_page")
        )
        for doc in [locked, *parts]:
            if doc.deleted_at is None and not lifecycle.can_delete(doc.status):
                raise InvalidTransition(
                    f"“{doc.original_filename}” cannot be deleted while it is "
                    f"{doc.get_status_display().lower()}."
                )
        targets = [*[part for part in parts if part.purged_at is None], locked]
        for doc in targets:
            _purge_one(doc, actor, files)
        storage = Document._meta.get_field("file").storage
        transaction.on_commit(lambda: _delete_files(storage, files))
    logger.info(
        "document deleted permanently",
        extra={"document_id": str(locked.pk), "documents": len(targets)},
    )
    return len(targets)


def _delete_files(storage: Any, names: list[str]) -> None:
    for name in names:
        try:
            storage.delete(name)
        except OSError:
            logger.warning("stored file not deleted", extra={"documents_file": name[-48:]})
