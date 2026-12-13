"""Document status lifecycle.

    uploaded ──> processing ──> needs_review ──> approved ──> exported
        │            │              │  ▲   │
        │            └─> failed     │  │   ├─> rejected
        └─> duplicate               │  │   └─> duplicate
                                    ▼  │
                             needs_clarification

``processing ──> split``: one file held several invoices or receipts; each part is now a
document of its own (``split_from``) and the file is kept as it was uploaded.

``uploaded`` means "queued for extraction"; reprocessing returns a document there.
Extraction output is never approved automatically: only ``approve`` (a person) moves a
document to ``approved``. Every change is locked, validated and written to the audit log.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from document_intake.exceptions import ApprovalBlocked, InvalidTransition
from document_intake.models import (
    AuditAction,
    Document,
    DocumentStatus,
    Severity,
    ValidationIssue,
)
from document_intake.signals import document_approved

from . import audit, same_value

logger = logging.getLogger(__name__)

S = DocumentStatus

ALLOWED: dict[str, frozenset[str]] = {
    S.UPLOADED: frozenset({S.PROCESSING, S.FAILED}),
    S.PROCESSING: frozenset({S.PROCESSING, S.NEEDS_REVIEW, S.FAILED, S.SPLIT}),
    S.NEEDS_REVIEW: frozenset(
        {S.APPROVED, S.REJECTED, S.NEEDS_CLARIFICATION, S.DUPLICATE, S.UPLOADED}
    ),
    S.NEEDS_CLARIFICATION: frozenset({S.NEEDS_REVIEW, S.REJECTED, S.UPLOADED}),
    S.APPROVED: frozenset({S.EXPORTED}),
    S.EXPORTED: frozenset(),
    S.REJECTED: frozenset(),
    S.DUPLICATE: frozenset({S.UPLOADED, S.REJECTED}),
    S.FAILED: frozenset({S.UPLOADED, S.REJECTED}),
    # Its parts are documents of their own; the file itself is kept as it was uploaded.
    # Reprocess splits it again (``queue_reprocess``).
    S.SPLIT: frozenset({S.UPLOADED}),
}

# Statuses in which the extracted data may still be edited by a reviewer.
EDITABLE = frozenset({S.NEEDS_REVIEW, S.NEEDS_CLARIFICATION})


def can_transition(current: str, target: str) -> bool:
    return target in ALLOWED.get(current, frozenset())


def transition(
    document: Document,
    target: str,
    *,
    actor: Any = None,
    action: AuditAction = AuditAction.STATUS_CHANGE,
    error_message: str | None = None,
    **metadata: Any,
) -> Document:
    """Move ``document`` to ``target`` or raise InvalidTransition.

    Locks the row, so concurrent requests cannot both act on the same old status.
    Returns the refreshed, updated document.
    """
    with transaction.atomic():
        locked: Document = Document.objects.select_for_update().get(pk=document.pk)
        if not can_transition(locked.status, target):
            raise InvalidTransition(f"Cannot change status from '{locked.status}' to '{target}'.")
        previous = locked.status
        locked.status = target
        fields = ["status", "updated_at"]
        if error_message is not None:
            locked.error_message = error_message[:500]
            fields.append("error_message")
        locked.save(update_fields=fields)
        audit.record(action, locked, actor, **{"from": previous, "to": target, **metadata})
    logger.info(
        "status changed",
        extra={"document_id": str(locked.id), "from": previous, "to": target},
    )
    return locked


def open_errors(document: Document) -> list[ValidationIssue]:
    """Unresolved error-level issues on the latest extraction result."""
    result = document.latest_result()
    if result is None:
        return []
    return list(result.issues.filter(severity=Severity.ERROR, resolved=False))


def approve(
    document: Document, actor: Any, *, acknowledge_errors: bool = False, note: str = ""
) -> Document:
    """Human approval. Blocked while errors are open unless the reviewer acknowledges them.

    Acknowledging marks those issues resolved by the reviewer and records them in the
    audit log, so the decision is traceable.
    """
    if document.latest_result() is None:
        raise InvalidTransition("There is no extraction result to approve.")
    with transaction.atomic():
        # Lock first so issues cannot change between the check and the approval.
        document = Document.objects.select_for_update().get(pk=document.pk)
        same_value.recheck(document)
        pending = same_value.open_decisions(document)
        if pending:
            # Section 8: no override. The operator must choose which entries to keep.
            raise ApprovalBlocked(
                f"{len(pending)} same-value question(s) still need an answer: choose which "
                "entries to keep first."
            )
        errors = open_errors(document)
        if errors and not acknowledge_errors:
            raise ApprovalBlocked(
                f"{len(errors)} unresolved error(s). Fix them or acknowledge them to approve."
            )
        now = timezone.now()
        for issue in errors:
            issue.resolved, issue.resolved_by, issue.resolved_at = True, actor, now
        ValidationIssue.objects.bulk_update(errors, ["resolved", "resolved_by", "resolved_at"])
        approved = transition(
            document,
            S.APPROVED,
            actor=actor,
            action=AuditAction.APPROVE,
            acknowledged=[i.rule_code for i in errors],
            note=note[:500],
        )
        result = approved.latest_result()
        transaction.on_commit(
            lambda: document_approved.send(
                sender=Document, document=approved, result=result, actor=actor
            )
        )
    return approved


def reject(document: Document, actor: Any, *, reason: str) -> Document:
    if not reason.strip():
        raise InvalidTransition("A reason is required to reject a document.")
    return transition(
        document, S.REJECTED, actor=actor, action=AuditAction.REJECT, reason=reason[:500]
    )


def request_clarification(document: Document, actor: Any, *, question: str) -> Document:
    """Pause review until the client answers. The portal delivers the question."""
    if not question.strip():
        raise InvalidTransition("A question is required.")
    return transition(document, S.NEEDS_CLARIFICATION, actor=actor, question=question[:500])


def resume_review(document: Document, actor: Any) -> Document:
    return transition(document, S.NEEDS_REVIEW, actor=actor)


# A person may open an approved or exported document again to correct it.
REOPENABLE = frozenset({S.APPROVED, S.EXPORTED})


def reopen(document: Document, actor: Any) -> Document:
    """Back to review from approved or exported ("Edit again"), recorded in the audit log.

    Not a general transition (``ALLOWED``): only this action, by a reviewer, takes a
    document out of approved or exported. It must be approved again afterwards.
    """
    with transaction.atomic():
        locked: Document = Document.objects.select_for_update().get(pk=document.pk)
        if locked.status not in REOPENABLE:
            raise InvalidTransition(
                f"Only an approved or exported document can be opened again, not "
                f"{locked.get_status_display().lower()}."
            )
        previous = locked.status
        locked.status = S.NEEDS_REVIEW
        locked.save(update_fields=["status", "updated_at"])
        audit.record(
            AuditAction.STATUS_CHANGE,
            locked,
            actor,
            **{"from": previous, "to": S.NEEDS_REVIEW, "reopened": True},
        )
    logger.info(
        "status changed",
        extra={"document_id": str(locked.id), "from": previous, "to": S.NEEDS_REVIEW},
    )
    return locked


def mark_duplicate(document: Document, actor: Any, *, of: Document | None = None) -> Document:
    updated = transition(
        document, S.DUPLICATE, actor=actor, duplicate_of=str(of.id) if of else None
    )
    if of is not None and of.pk != updated.pk:
        updated.duplicate_of = of
        updated.save(update_fields=["duplicate_of", "updated_at"])
    return updated


def mark_exported(document: Document, actor: Any) -> Document:
    return transition(document, S.EXPORTED, actor=actor)


def queue_reprocess(document: Document, actor: Any) -> Document:
    """Send the document back for extraction; a new result version will be created.

    A file that was split is split again: its parts are deleted first (soft, audited), and
    only while none of them is approved or exported.
    """
    with transaction.atomic():
        current = Document.objects.select_for_update().get(pk=document.pk).status
        if current == S.SPLIT:
            parts = list(Document.objects.select_for_update().filter(split_from=document))
            booked = [part for part in parts if not can_delete(part.status)]
            if booked:
                raise InvalidTransition(
                    f"{len(booked)} document(s) made from this file are "
                    f"{booked[0].get_status_display().lower()}: it cannot be split again."
                )
            for part in parts:
                delete_document(part, actor)
        updated = transition(document, S.UPLOADED, actor=actor, action=AuditAction.REPROCESS)
        transaction.on_commit(lambda: _enqueue(updated))
    return updated


def _enqueue(document: Document) -> None:
    from document_intake.tasks import extract_document

    extract_document.delay(str(document.id))


# Statuses a document may be deleted from: everything except approved and exported,
# whose figures are already in the books. A queued or processing document may be deleted
# too (for example when extraction is stuck); the worker then skips or discards it.
DELETABLE = frozenset(
    {
        S.UPLOADED,
        S.PROCESSING,
        S.NEEDS_REVIEW,
        S.NEEDS_CLARIFICATION,
        S.REJECTED,
        S.DUPLICATE,
        S.FAILED,
        S.SPLIT,
    }
)


def can_delete(status: str) -> bool:
    return status in DELETABLE


def delete_document(document: Document, actor: Any) -> None:
    """Soft delete: the row, file and audit trail stay; the document leaves every list."""
    with transaction.atomic():
        locked: Document = Document.objects.select_for_update().get(pk=document.pk)
        if not can_delete(locked.status):
            raise InvalidTransition(
                f"“{locked.original_filename}” cannot be deleted while it is "
                f"{locked.get_status_display().lower()}."
            )
        locked.soft_delete(actor if getattr(actor, "is_authenticated", False) else None)
        audit.record(AuditAction.DELETE, locked, actor, status=locked.status)
    logger.info("document deleted", extra={"document_id": str(locked.id)})
