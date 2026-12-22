"""UI views for the HTMX pages.

How it works, in short:

* A normal request (typing the URL, a link) gets the **full page**.
* A request made by HTMX (header ``HX-Request``) gets only a **piece of HTML** (a
  "partial" from ``templates/document_intake/partials/``), and HTMX swaps that piece
  into the page. No JSON and no JavaScript rendering.
* Business rules stay in ``document_intake.services``; these views only read the form,
  call one service function and render a template.

The JSON API in ``document_intake.api`` is still there for other clients (for example a
React portal). These pages do not use it.
"""

from __future__ import annotations

import functools
import json
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
)
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse
from django.utils.cache import patch_vary_headers
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_POST

from document_intake.api.permissions import (
    configured_permission_classes,
    configured_review_permission_classes,
)
from document_intake.api.throttles import ChatRateThrottle, UploadRateThrottle
from document_intake.conf import intake_settings
from document_intake.exceptions import IntakeError
from document_intake.extraction import categories, sources
from document_intake.extraction.schemas import AMOUNT_KEYS, DATE_KEYS, REVIEWER_KEYS, family
from document_intake.models import (
    AuditAction,
    DocType,
    Document,
    DocumentStatus,
    ExtractedLine,
    ExtractionMethod,
    ExtractionResult,
    SameValueDecision,
)
from document_intake.services import (
    access,
    audit,
    card_statement,
    chat,
    export,
    journal,
    lifecycle,
    query,
    receipts,
    review,
    same_value,
    upload,
)

from . import activity, totals
from .chat import source_view
from .forms import ORDERINGS, FieldForm, FilterForm, LineForm

PAGE_SIZE = 25
POLL_SECONDS = 4
IN_PROGRESS = {DocumentStatus.UPLOADED, DocumentStatus.PROCESSING}
EDITABLE = {DocumentStatus.NEEDS_REVIEW, DocumentStatus.NEEDS_CLARIFICATION}
CAN_REJECT = {*EDITABLE, DocumentStatus.DUPLICATE, DocumentStatus.FAILED}

# Statement rows: the other side of the bank or card account, proposed by code
# (extraction/categories.py) and changed by the reviewer; the journal entry uses it.
ACCOUNT_COLUMN = {"key": "category", "label": "Account", "kind": "text"}
# Bank statements: debits on the left money column, credits on the right (section 4.3).
STATEMENT_COLUMNS = [
    {"key": "date", "label": "Date", "kind": "date"},
    {"key": "description", "label": "Description", "kind": "text"},
    {"key": "debit", "label": "Debit (Out)", "kind": "money"},
    {"key": "credit", "label": "Credit (In)", "kind": "money"},
    {"key": "balance", "label": "Balance", "kind": "money"},
    ACCOUNT_COLUMN,
]
# Receipt and invoice items: quantity x unit price = line total (sections 6.3 and 7.3).
RECEIPT_COLUMNS = [
    {"key": "description", "label": "Description", "kind": "text"},
    {"key": "quantity", "label": "Qty", "kind": "number"},
    {"key": "unit_price", "label": "Unit price", "kind": "number"},
    {"key": "amount", "label": "Line total", "kind": "money"},
    {"key": "tax", "label": "Tax", "kind": "money"},
]

CARD_COLUMNS = [
    {"key": "date", "label": "Date", "kind": "date"},
    {"key": "posting_date", "label": "Posted", "kind": "date"},
    {"key": "transaction_number", "label": "Transaction #", "kind": "text"},
    {"key": "description", "label": "Description", "kind": "text"},
    {"key": "card_last4", "label": "Card", "kind": "text"},
    # Worked out by code from the side and the words (extraction/categories.py); not edited.
    {"key": "kind", "label": "Type", "kind": "label"},
    ACCOUNT_COLUMN,
]
CARD_TAX_COLUMNS = [
    {"key": "pre_tax", "label": "Pre-tax", "kind": "money"},
    {"key": "tax", "label": "Tax", "kind": "money"},
]
CARD_CHARGE = {"key": "charge", "label": "Amount", "kind": "money"}
CARD_PAYMENT = {"key": "payment", "label": "Amount", "kind": "money"}

# Pages load only our own files. htmx is configured (base.html) not to inject styles or
# evaluate code, so no 'unsafe-inline' or 'unsafe-eval' is needed.
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


# --------------------------------------------------------------------------- helpers


def intake_view(view: Callable[..., HttpResponseBase]) -> Callable[..., HttpResponseBase]:
    """Login required + the Content-Security-Policy header on every response.

    Pages are not kept in the browser's cache. One address can answer with a whole page or,
    to HTMX, with a piece of it (the documents list): a cached piece would be shown alone,
    without the page around it, when the user presses Back.
    """

    @login_required
    @functools.wraps(view)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        response = view(request, *args, **kwargs)
        response.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        patch_vary_headers(response, ["HX-Request"])
        if is_htmx(request) or response.get("Content-Type", "").startswith("text/html"):
            response.setdefault("Cache-Control", "private, no-store")
        return response

    return wrapper


def is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def is_splitting(document: Document) -> bool:
    """A file was split, and some of the documents made from it are still being read."""
    return (
        document.status == DocumentStatus.SPLIT
        and Document.objects.filter(split_from=document, status__in=IN_PROGRESS).exists()
    )


def status_text(document: Document, splitting: bool) -> str:
    """The status badge: a split file reads "Splitting" until all its documents are read."""
    if document.status != DocumentStatus.SPLIT:
        return document.get_status_display()
    return "Splitting" if splitting else "Split complete"


def _logout_url() -> str | None:
    try:
        return reverse("logout")
    except NoReverseMatch:
        return None


def _page_context(**extra: Any) -> dict[str, Any]:
    return {"nav_active": "documents", "logout_url": _logout_url(), **extra}


def get_document(request: HttpRequest, pk: Any, *, review_action: bool = False) -> Document:
    """The document if this user may see it (else 404), and act on it (else 403).

    Uses the same permission hooks as the API (``DOCUMENT_INTAKE`` settings), so a portal
    that restricts approving to staff restricts it here too.
    """
    document = access.visible_documents(request.user).filter(pk=pk).first()
    if document is None:
        raise Http404("Document not found.")
    if not is_allowed(request, document, review_action=review_action):
        raise PermissionDenied
    return document


def is_allowed(request: HttpRequest, document: Document, *, review_action: bool = False) -> bool:
    """True if every configured permission class lets this user act on the document.

    With ``review_action=True`` the REVIEW_PERMISSION_CLASSES are checked too (edit,
    approve, reject, export). The review page also uses this to hide those buttons.
    """
    classes = configured_permission_classes()
    if review_action:
        classes += configured_review_permission_classes()
    req: Any = request  # DRF permission classes accept a plain Django request too
    for permission_class in classes:
        permission = permission_class()
        if not permission.has_permission(req, None):  # type: ignore[arg-type]
            return False
        if not permission.has_object_permission(req, None, document):  # type: ignore[arg-type]
            return False
    return True


def show_message(request: HttpRequest, text: str, tone: str = "err") -> HttpResponse:
    """Put a message in the page's message area instead of the usual target."""
    response = render(
        request, "document_intake/partials/message.html", {"text": text, "tone": tone}
    )
    response["HX-Retarget"] = "#messages"
    response["HX-Reswap"] = "innerHTML"
    return response


def show_and_refresh_list(request: HttpRequest, text: str, tone: str) -> HttpResponse:
    """A message for #messages, and tell the documents table to reload itself."""
    response = show_message(request, text, tone)
    response["HX-Trigger"] = "documents-changed"
    return response


def refresh_page() -> HttpResponse:
    """Tell HTMX to reload the whole page (used after a status change)."""
    response = HttpResponse(status=204)
    response["HX-Refresh"] = "true"
    return response


# ------------------------------------------------------------------- documents list


@intake_view
@require_GET
def document_list(request: HttpRequest) -> HttpResponse:
    """The list page. HTMX asks for it again to filter, sort, page and poll."""
    form = FilterForm(request.GET)
    documents = query.filter_documents(
        access.visible_documents(request.user), form.filters()
    ).select_related("split_from")
    page = Paginator(query.with_issue_counts(documents), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    type_labels = dict(DocType.choices)
    for doc in page:
        doc.type_label = type_labels.get(doc.effective_doc_type or doc.doc_type, "")  # type: ignore[attr-defined]
        doc.can_delete = lifecycle.can_delete(doc.status)  # type: ignore[attr-defined]
        if doc.status == DocumentStatus.SPLIT:
            doc.part_count = Document.objects.filter(split_from=doc).count()  # type: ignore[attr-defined]
        doc.splitting = is_splitting(doc)  # type: ignore[attr-defined]
        doc.status_text = status_text(doc, doc.splitting)  # type: ignore[attr-defined]
    context = {
        "page": page,
        "form": form,
        "ordering": form.cleaned_data.get("ordering") if form.is_valid() else "",
        "filtered": bool(form.filters().keys() - {"ordering"}),
        # Keep asking for this table every few seconds while something is still processing.
        "poll": any(doc.status in IN_PROGRESS or doc.splitting for doc in page),  # type: ignore[attr-defined]
        "poll_seconds": POLL_SECONDS,
    }
    if is_htmx(request):
        return render(request, "document_intake/partials/documents_table.html", context)

    allowed: dict[str, tuple[str, ...]] = intake_settings.ALLOWED_MIME_TYPES
    extensions = sorted({ext for exts in allowed.values() for ext in exts})
    context.update(
        _page_context(
            statuses=DocumentStatus.choices,
            doc_types=DocType.choices,
            orderings=ORDERINGS,
            accept=",".join([*extensions, *allowed]),
            allowed_extensions_text=", ".join(e.lstrip(".").upper() for e in extensions),
            max_upload_mb=int(intake_settings.MAX_UPLOAD_BYTES) // (1024 * 1024),
        )
    )
    return render(request, "document_intake/document_list.html", context)


@intake_view
@require_POST
def upload_documents(request: HttpRequest) -> HttpResponse:
    """Save each chosen file through the upload service and report one line per file."""
    files = request.FILES.getlist("files")
    doc_type = request.POST.get("doc_type", DocType.AUTO)
    if doc_type not in DocType.values:
        doc_type = DocType.AUTO
    throttle = UploadRateThrottle()
    results = []
    for file in files:
        if not throttle.allow_request(request, None):  # type: ignore[arg-type]
            results.append({"name": file.name, "ok": False, "text": "Too many uploads. Try later."})
            continue
        try:
            document = upload.create_document(
                upload=file,
                uploaded_by=request.user,
                doc_type=doc_type,
                company_name=request.POST.get("company_name", "")[:255],
            )
        except IntakeError as exc:
            results.append({"name": file.name, "ok": False, "text": str(exc)})
            continue
        text = "Same file as an earlier upload" if document.duplicate_of_id else "Uploaded"
        results.append({"name": document.original_filename, "ok": True, "text": text})
    if not files:
        results.append({"name": "", "ok": False, "text": "Choose at least one file."})

    response = render(request, "document_intake/partials/upload_results.html", {"results": results})
    # The documents table listens for this event and reloads itself.
    response["HX-Trigger"] = "documents-changed"
    return response


MAX_BULK_DELETE = 100


@intake_view
@require_POST
def delete_document(request: HttpRequest, pk: Any) -> HttpResponse:
    """Delete one document. From the review page, go back to the list afterwards."""
    document = get_document(request, pk)
    try:
        lifecycle.delete_document(document, request.user)
    except IntakeError as exc:
        return show_message(request, str(exc))
    if request.POST.get("next") == "list":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = reverse("document_intake:document-list")
        return response
    return show_and_refresh_list(request, f"Deleted “{document.original_filename}”.", "ok")


@intake_view
@require_POST
def purge_document(request: HttpRequest, pk: Any) -> HttpResponse:
    """Delete one document permanently (reviewers only), then go back to the list."""
    from document_intake.services import purge

    document = get_document(request, pk, review_action=True)
    try:
        purge.purge_document(document, request.user)
    except IntakeError as exc:
        return show_message(request, str(exc))
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("document_intake:document-list")
    return response


def _uuids(values: list[str]) -> list[uuid.UUID]:
    ids = []
    for value in values[:MAX_BULK_DELETE]:
        try:
            ids.append(uuid.UUID(value))
        except ValueError:
            continue
    return ids


@intake_view
@require_POST
def delete_documents(request: HttpRequest) -> HttpResponse:
    """Delete the ticked documents. Each one is checked and deleted on its own."""
    ids = _uuids(request.POST.getlist("ids"))
    if not ids:
        return show_message(request, "Select at least one document to delete.", "warn")
    documents = access.visible_documents(request.user).filter(pk__in=ids)
    deleted, problems = 0, []
    for document in documents:
        if not is_allowed(request, document):
            problems.append(f"“{document.original_filename}”: not allowed.")
            continue
        try:
            lifecycle.delete_document(document, request.user)
        except IntakeError as exc:
            problems.append(str(exc))
            continue
        deleted += 1
    text = f"Deleted {deleted} document{'s' if deleted != 1 else ''}."
    if problems:
        text += " Not deleted: " + " ".join(problems)
    tone = "ok" if not problems else ("warn" if deleted else "err")
    return show_and_refresh_list(request, text, tone)


# -------------------------------------------------------------------- review page


def _latest_result(document: Document) -> ExtractionResult | None:
    return (
        ExtractionResult.objects.filter(document=document)
        .prefetch_related(
            "fields",
            "issues",
            Prefetch(
                "lines",
                queryset=ExtractedLine.objects.order_by("line_no").prefetch_related("receipts"),
            ),
        )
        .order_by("-version")
        .first()
    )


def _card_kind_label(line: Any) -> str:
    side = categories.side_of(line.debit, line.credit)
    return categories.KIND_LABELS[categories.card_kind(line.description, side)] if side else ""


def _account_hint(line: Any) -> str:
    """Where a proposed account came from; nothing once a person has edited the line."""
    source = (line.raw or {}).get("account_source", "") if line.edited_at is None else ""
    label = categories.SOURCE_LABELS.get(source, "")
    return f"Proposed from {label}." if label else ""


def card_tables(report: card_statement.CardReport, lines: list[Any]) -> dict[str, Any]:
    """Debits, Credits and (if any) rows without an amount, ready for the template."""
    by_id = {str(line.pk): line for line in lines}
    tax = CARD_TAX_COLUMNS if report.has_tax else []
    specs = [
        ("unclassified", "Rows without an amount", report.unclassified, [CARD_CHARGE]),
        ("debits", "Debits (purchases)", report.debits, [*tax, CARD_CHARGE]),
        ("credits", "Credits (payments and cashback)", report.credits, [CARD_PAYMENT]),
    ]
    tables = []
    for key, title, rows, extra in specs:
        if key == "unclassified" and not rows:
            continue
        columns = [*CARD_COLUMNS, *extra]
        entries = []
        for row in rows:
            line = by_id[row.id]
            amount = None if row.amount is None else abs(row.amount)
            values = {"charge": amount, "payment": amount, "kind": _card_kind_label(line)}
            entries.append(
                {
                    "line": line,
                    "cells": [
                        {
                            **col,
                            "value": values[col["key"]]
                            if col["key"] in values
                            else getattr(line, col["key"]),
                            "hint": _account_hint(line) if col["key"] == "category" else "",
                        }
                        for col in columns
                    ],
                }
            )
        totals: list[Any] = []
        if key == "debits":
            totals = [report.totals.total_debits]
            if report.has_tax:
                totals = [report.totals.total_pretax, report.totals.total_tax, *totals]
        elif key == "credits":
            totals = [report.totals.total_credits]
        tables.append(
            {"key": key, "title": title, "columns": columns, "rows": entries, "totals": totals}
        )
    return {
        "report": report,
        "tables": tables,
        "label_span": len(CARD_COLUMNS) + 1,
        "receipts_missing": len(report.debits) - report.receipts_attached,
    }


def review_context(document: Document, *, can_review: bool) -> dict[str, Any]:
    """Everything the review panels need, worked out on the server.

    ``can_review`` is False for users who may only look (e.g. a client in a portal that
    keeps approving to staff): then every edit control is hidden.
    """
    result = _latest_result(document)
    context: dict[str, Any] = {
        "document": document,
        "result": result,
        "can_review": can_review,
        "editable": can_review and document.status in EDITABLE,
        "in_progress": document.status in IN_PROGRESS,
        # Receipts may be attached by anyone who can see the statement (clients keep them).
        "can_attach": document.status not in IN_PROGRESS,
        "receipt_accept": _accept(),
        "poll_seconds": POLL_SECONDS,
        "doc_type_label": dict(DocType.choices).get(
            document.effective_doc_type or document.doc_type, ""
        ),
    }
    if result is None:
        return context

    fields = sorted(result.fields.all(), key=lambda f: f.position)
    lines = list(result.lines.all())
    values = {f.key: f.value for f in fields}
    statement = family(document.effective_doc_type) == "statement"
    issues = list(result.issues.all())
    open_issues = [i for i in issues if not i.resolved]
    open_errors = [i for i in open_issues if i.severity == "error"]
    labels = {f.key: f.label for f in fields}

    for field in fields:
        field.kind = (  # type: ignore[attr-defined]
            "money" if field.key in AMOUNT_KEYS else "date" if field.key in DATE_KEYS else "text"
        )
        field.reviewer_enters = field.key in REVIEWER_KEYS  # type: ignore[attr-defined]
    for issue in issues:
        issue.where = (  # type: ignore[attr-defined]
            f"Line {issue.line_no}" if issue.line_no else labels.get(issue.field_key, "Document")
        )
        issue.anchor = (  # type: ignore[attr-defined]
            f"line-{issue.line_no}" if issue.line_no else f"field-{issue.field_key}"
        )

    columns = STATEMENT_COLUMNS if statement else RECEIPT_COLUMNS
    found = same_value.decisions(result)
    marks = same_value.line_marks(found)
    for line in lines:
        line.cells = [  # type: ignore[attr-defined]
            {
                **col,
                "value": _cell_value(getattr(line, col["key"]), col["kind"]),
                "hint": _account_hint(line) if col["key"] == "category" else "",
            }
            for col in columns
        ]
        line.same_value = marks.get(line.line_no, "")  # type: ignore[attr-defined]
    # Lines the operator excluded stay in the table but not in any total (section 8.3).
    kept = [line for line in lines if not line.excluded_by_operator]

    if statement:
        credit_card = document.effective_doc_type == DocType.CREDIT_CARD_STATEMENT
        totals_rows = totals.statement_rows(values, kept, credit_card)
    else:
        totals_rows = totals.receipt_rows(values, kept)

    report = card_statement.build_report(result, fields, kept)
    context["card"] = card_tables(report, kept) if report is not None else None
    context["same_value"] = [
        _decision_view(document, decision, context["editable"]) for decision in found
    ]
    context["same_value_open"] = sum(1 for decision in found if decision.open)
    context["journal"] = None if statement else _journal_view(document, fields, kept)
    context.update(
        fields=fields,
        lines=lines,
        statement=statement,
        columns=columns,
        totals_rows=totals_rows,
        debit_total=sum((line.debit or 0 for line in kept), 0),
        credit_total=sum((line.credit or 0 for line in kept), 0),
        amount_total=sum((line.amount or 0 for line in kept), 0),
        issues=issues,
        open_issues=len(open_issues),
        open_errors=len(open_errors),
        open_warnings=len(open_issues) - len(open_errors),
        method_label=dict(ExtractionMethod.choices).get(result.extraction_method, ""),
    )
    return context


def _cell_value(value: Any, kind: str) -> Any:
    """Quantities and unit prices without trailing zeros: 2, 8.5, 1.459."""
    if kind == "number" and isinstance(value, Decimal):
        text = f"{value.normalize():f}"
        return text if "." not in text else text.rstrip("0").rstrip(".")
    return value


def _decision_view(document: Document, decision: Any, editable: bool) -> dict[str, Any]:
    """One same-value question for the prompt (sections 8.3 and 8.4)."""
    outcomes = same_value.balance_outcomes(decision) if decision.open else {}
    entries = []
    for letter, entry in same_value.letters(decision):
        link = ""
        if entry["this_document"] and entry.get("page"):
            link = reverse("document_intake:page-image", args=[document.pk, entry["page"]])
        elif not entry["this_document"]:
            link = reverse("document_intake:document-review", args=[entry["document_id"]])
        entries.append(
            {
                **entry,
                "letter": letter,
                "link": link,
                "amount": Decimal(entry["amount"]) if entry["amount"] else None,
                "side_label": same_value.SIDE_WORDS.get(entry["side"], ""),
                "kept": entry["key"] in decision.kept,
                "excluded": entry["key"] in decision.excluded,
            }
        )
    return {
        "decision": decision,
        "pk": decision.pk,
        "decision_id": decision.decision_id,
        "kind": same_value.kind_label(decision),
        "message": same_value.message(decision),
        "entries": entries,
        "two": len(entries) == 2,
        "choices": [
            {"value": value, "label": label, "allowed": allowed}
            for value, label, allowed in same_value.choices_for(decision)
        ],
        "balance_note": same_value.balance_note(outcomes),
        "editable": editable,
    }


def _journal_view(document: Document, fields: list[Any], lines: list[Any]) -> dict[str, Any] | None:
    """The proposed journal entry of a receipt or invoice (sections 6.3 and 7.3)."""
    from document_intake.services.validation import field_input, line_input

    doc_type = document.effective_doc_type
    inputs = {field.key: field_input(field) for field in fields}
    entries = journal.entries_for(
        doc_type,
        inputs,
        [line_input(line, doc_type) for line in lines],
        company_name=document.company_name,
    )
    if not entries:
        return None
    entry = entries[0]
    return {
        "entry": entry,
        "postings": entry.postings,
        "total_debit": entry.total_debit,
        "total_credit": entry.total_credit,
        "balanced": entry.balanced(Decimal("0.01")),
        "note": entry.note,
        # The payment an invoice shows as made ("Amount paid"), as its own entry.
        "payment": entries[1] if len(entries) > 1 else None,
    }


def render_review_body(request: HttpRequest, document: Document) -> HttpResponse:
    """The right-hand panels (details, lines, totals, validation), re-rendered."""
    document.refresh_from_db()
    context = review_context(document, can_review=is_allowed(request, document, review_action=True))
    context["clear_messages"] = True  # an edit worked, so remove any old error message
    return render(request, "document_intake/partials/review_body.html", context)


@intake_view
@require_GET
def document_review(request: HttpRequest, pk: Any) -> HttpResponse:
    document = get_document(request, pk)
    can_review = is_allowed(request, document, review_action=True)
    if can_review:
        same_value.recheck(document)
    context = review_context(document, can_review=can_review)
    splitting = is_splitting(document)
    context.update(
        _page_context(
            splitting=splitting,
            status_text=status_text(document, splitting),
            page_count=_page_count(document),
            page_number=1,
            can_reject=can_review and document.status in CAN_REJECT,
            can_reprocess=can_review
            and (document.status in CAN_REJECT or document.status == DocumentStatus.SPLIT),
            can_export=can_review and document.status in export.EXPORTABLE,
            # Excel / JSON / portal: at any status once there is data to show.
            can_download=can_review
            and context.get("result") is not None
            and document.status not in IN_PROGRESS,
            portal_enabled=export.portal_enabled(),
            portal_send=_portal_send_context(request, document),
            can_reopen=can_review and document.status in lifecycle.REOPENABLE,
            can_delete=lifecycle.can_delete(document.status),
            can_purge=can_review and lifecycle.can_delete(document.status),
            split_parts=list(
                Document.objects.filter(split_from=document).order_by("source_first_page")
            ),
        )
    )
    return render(request, "document_intake/document_review.html", context)


def _portal_send_context(request: HttpRequest, document: Document) -> dict[str, Any] | None:
    from .portal_views import send_context

    return send_context(request, document)


@intake_view
@require_GET
def review_status(request: HttpRequest, pk: Any) -> HttpResponse:
    """Polled while extraction runs. 204 = still running (HTMX does nothing)."""
    document = get_document(request, pk)
    if document.status in IN_PROGRESS or is_splitting(document):
        return HttpResponse(status=204)
    return refresh_page()


# --------------------------------------------------------------- edits (re-render panels)


def _edit(request: HttpRequest, pk: Any, change: Callable[[Document], Any]) -> HttpResponse:
    """Run one edit through the review service, then send back the fresh panels."""
    document = get_document(request, pk, review_action=True)
    try:
        change(document)
    except IntakeError as exc:
        return show_message(request, str(exc))
    except ObjectDoesNotExist:
        raise Http404("Not found.") from None
    return render_review_body(request, document)


@intake_view
@require_POST
def edit_field(request: HttpRequest, pk: Any, field_id: Any) -> HttpResponse:
    form = FieldForm(request.POST)
    if not form.is_valid():
        return show_message(request, "The value is too long.")
    return _edit(
        request,
        pk,
        lambda doc: review.edit_field(doc, field_id, form.cleaned_data["value"], request.user),
    )


@intake_view
@require_POST
def edit_line(request: HttpRequest, pk: Any, line_id: Any) -> HttpResponse:
    get_document(request, pk, review_action=True)  # 404 / 403 before looking at the values
    form = LineForm(request.POST)
    if not form.is_valid():
        return show_message(request, f"Not saved. {form.error_text()}")
    values = form.sent_values(request.POST)
    return _edit(request, pk, lambda doc: review.edit_line(doc, line_id, values, request.user))


@intake_view
@require_POST
def add_line(request: HttpRequest, pk: Any) -> HttpResponse:
    return _edit(request, pk, lambda doc: review.add_line(doc, {}, request.user))


@intake_view
@require_POST
def delete_line(request: HttpRequest, pk: Any, line_id: Any) -> HttpResponse:
    return _edit(request, pk, lambda doc: review.delete_line(doc, line_id, request.user))


@intake_view
@require_POST
def decide_same_value(request: HttpRequest, pk: Any, decision_id: Any) -> HttpResponse:
    """The operator's answer to a same-value question (section 8)."""
    document = get_document(request, pk, review_action=True)
    decision = get_object_or_404(SameValueDecision, pk=decision_id, document=document)
    choice = request.POST.get("choice", "")
    try:
        same_value.decide(decision, request.user, choice, keep=request.POST.getlist("keep"))
    except IntakeError as exc:
        return show_message(request, str(exc))
    document.refresh_from_db()
    if document.status not in EDITABLE:  # this document was the duplicate
        return refresh_page()
    return render_review_body(request, document)


@intake_view
@require_POST
def resolve_issue(request: HttpRequest, pk: Any, issue_id: Any) -> HttpResponse:
    resolved = request.POST.get("resolved") == "1"
    return _edit(
        request,
        pk,
        lambda doc: review.set_issue_resolved(doc, issue_id, resolved, request.user),
    )


# ------------------------------------------------------- actions (reload the whole page)


def _action(request: HttpRequest, pk: Any, change: Callable[[Document], Any]) -> HttpResponse:
    """Run one status change; on success reload the page so every part shows the new status."""
    document = get_document(request, pk, review_action=True)
    try:
        change(document)
    except IntakeError as exc:
        return show_message(request, str(exc))
    return refresh_page()


def _prompt(request: HttpRequest) -> str:
    """Text the user typed into an ``hx-prompt`` box (sent by HTMX in a header)."""
    return request.headers.get("HX-Prompt", "").strip()[:500]


@intake_view
@require_POST
def approve(request: HttpRequest, pk: Any) -> HttpResponse:
    acknowledge = request.POST.get("acknowledge_errors") == "on"
    return _action(
        request,
        pk,
        lambda doc: lifecycle.approve(
            doc, request.user, acknowledge_errors=acknowledge, note=_prompt(request)
        ),
    )


@intake_view
@require_POST
def reject(request: HttpRequest, pk: Any) -> HttpResponse:
    reason = _prompt(request)
    if not reason:
        return show_message(request, "Write a reason to reject the document.")
    return _action(request, pk, lambda doc: lifecycle.reject(doc, request.user, reason=reason))


@intake_view
@require_POST
def clarify(request: HttpRequest, pk: Any) -> HttpResponse:
    question = _prompt(request)
    if not question:
        return show_message(request, "Write the question for the client.")
    return _action(
        request,
        pk,
        lambda doc: lifecycle.request_clarification(doc, request.user, question=question),
    )


@intake_view
@require_POST
def resume_review(request: HttpRequest, pk: Any) -> HttpResponse:
    return _action(request, pk, lambda doc: lifecycle.resume_review(doc, request.user))


@intake_view
@require_POST
def reopen(request: HttpRequest, pk: Any) -> HttpResponse:
    """ "Edit again": an approved or exported document goes back to review."""
    return _action(request, pk, lambda doc: lifecycle.reopen(doc, request.user))


@intake_view
@require_POST
def mark_duplicate(request: HttpRequest, pk: Any) -> HttpResponse:
    return _action(
        request,
        pk,
        lambda doc: lifecycle.mark_duplicate(doc, request.user, of=doc.duplicate_of),
    )


@intake_view
@require_POST
def reprocess(request: HttpRequest, pk: Any) -> HttpResponse:
    return _action(request, pk, lambda doc: lifecycle.queue_reprocess(doc, request.user))


# ------------------------------------------------------------------- receipts


def _accept() -> str:
    allowed: dict[str, tuple[str, ...]] = intake_settings.ALLOWED_MIME_TYPES
    return ",".join([*sorted({ext for exts in allowed.values() for ext in exts}), *allowed])


@intake_view
@require_POST
def attach_receipt(request: HttpRequest, pk: Any, line_id: Any) -> HttpResponse:
    """Attach one receipt file to a purchase, then send back the fresh panels."""
    document = get_document(request, pk)
    upload_file = request.FILES.get("file")
    if upload_file is None:
        return show_message(request, "Choose a receipt file.")
    if not UploadRateThrottle().allow_request(request, None):  # type: ignore[arg-type]
        return show_message(request, "Too many uploads. Try later.")
    try:
        receipts.attach(document, line_id, upload_file, request.user)
    except IntakeError as exc:
        return show_message(request, str(exc))
    except ObjectDoesNotExist:
        raise Http404("Not found.") from None
    return render_review_body(request, document)


@intake_view
@require_POST
def remove_receipt(request: HttpRequest, pk: Any, receipt_id: Any) -> HttpResponse:
    document = get_document(request, pk)
    try:
        receipts.remove(document, receipt_id, request.user)
    except ObjectDoesNotExist:
        raise Http404("Not found.") from None
    return render_review_body(request, document)


@intake_view
@require_GET
def receipt_file(request: HttpRequest, pk: Any, receipt_id: Any) -> FileResponse:
    """The receipt file, after the permission check. Every view is in the audit log."""
    document = get_document(request, pk)
    try:
        receipt = receipts.get(document, receipt_id)
    except ObjectDoesNotExist:
        raise Http404("Not found.") from None
    download = request.GET.get("download") == "1"
    audit.record(
        AuditAction.DOWNLOAD,
        document,
        request.user,
        target="receipt",
        receipt=str(receipt.id),
        disposition="attachment" if download else "inline",
    )
    response = FileResponse(receipt.file.open("rb"), content_type=receipt.mime_type)
    response["Content-Disposition"] = (
        content_disposition_header(download, receipt.original_filename) or "inline"
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


# ------------------------------------------------------------ files, preview, activity


def _page_count(document: Document) -> int:
    if document.page_count:
        return int(document.page_count)
    try:
        with document.file.open("rb") as fp:
            return sources.page_count(fp.read(), document.mime_type)
    except Exception:
        return 1


@intake_view
@require_GET
def viewer(request: HttpRequest, pk: Any) -> HttpResponse:
    """The preview panel for one page (Previous / Next swap this panel)."""
    document = get_document(request, pk)
    count = _page_count(document)
    try:
        number = min(max(1, int(request.GET.get("page", "1"))), count)
    except ValueError:
        number = 1
    context: dict[str, Any] = {"document": document, "page_number": number, "page_count": count}
    # A row's number was clicked: its page, with the strip it is printed on above it.
    line = _line_of(document, request.GET.get("line", ""))
    if line is not None:
        context["line"] = line
        context["line_band"] = _line_band(document, line, number) is not None
    return render(request, "document_intake/partials/viewer.html", context)


def _line_of(document: Document, line_id: str) -> ExtractedLine | None:
    try:
        uuid.UUID(line_id)
    except ValueError:
        return None
    return ExtractedLine.objects.filter(pk=line_id, result__document=document).first()


def _line_band(document: Document, line: ExtractedLine, page: int) -> tuple[float, float] | None:
    """Where ``line`` is printed on ``page`` of a digital PDF; None for scans and photos."""
    amount = line.debit or line.credit or line.amount
    if document.mime_type != "application/pdf" or amount is None:
        return None
    with document.file.open("rb") as fp:
        data = fp.read()
    day = line.date.day if line.date else None
    return sources.row_band(data, page, amount, line.description, day)


@intake_view
@require_GET
def line_snippet(request: HttpRequest, pk: Any, line_id: Any) -> HttpResponse:
    """The strip of the original page a row is printed on (digital PDFs), as PNG."""
    document = get_document(request, pk)
    line = _line_of(document, str(line_id))
    page = (line.page or 1) if line is not None else 1
    band = _line_band(document, line, page) if line is not None else None
    if band is None:
        raise Http404("This row's place on the page is not known.")
    with document.file.open("rb") as fp:
        png = sources.render_band(fp.read(), page, band[0], band[1], 150)
    response = HttpResponse(png, content_type="image/png")
    response["Cache-Control"] = "private, no-store"
    return response


@intake_view
@require_GET
def page_image(request: HttpRequest, pk: Any, number: int) -> HttpResponse:
    """One page rendered to PNG (PDFs and photos alike)."""
    document = get_document(request, pk)
    try:
        with document.file.open("rb") as fp:
            data = fp.read()
        png = sources.render_preview(data, document.mime_type, number, 110)
    except (FileNotFoundError, IndexError):
        raise Http404("No such page.") from None
    response = HttpResponse(png, content_type="image/png")
    response["Cache-Control"] = "private, no-store"
    return response


@intake_view
@require_GET
def original_file(request: HttpRequest, pk: Any) -> FileResponse:
    """The uploaded file, after the permission check. Every view is written to the audit log."""
    document = get_document(request, pk)
    download = request.GET.get("download") == "1"
    audit.record(
        AuditAction.DOWNLOAD,
        document,
        request.user,
        disposition="attachment" if download else "inline",
    )
    response = FileResponse(document.file.open("rb"), content_type=document.mime_type)
    response["Content-Disposition"] = (
        content_disposition_header(download, document.original_filename) or "inline"
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@intake_view
@require_GET
def export_csv(request: HttpRequest, pk: Any) -> HttpResponse:
    document = get_document(request, pk, review_action=True)
    layout = request.GET.get("layout", "default") or "default"
    try:
        filename, text = export.export_csv(document, request.user, layout)
    except IntakeError as exc:
        return HttpResponse(str(exc), status=409, content_type="text/plain")
    kind = (
        "application/json"
        if filename.endswith(".json")
        else "text/plain"
        if filename.endswith(".iif")
        else "text/csv"
    )
    response = HttpResponse(text, content_type=f"{kind}; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(True, filename) or "attachment"
    response["Cache-Control"] = "private, no-store"
    return response


def _download(filename: str, content: str | bytes, kind: str) -> HttpResponse:
    response = HttpResponse(content, content_type=kind)
    response["Content-Disposition"] = content_disposition_header(True, filename) or "attachment"
    response["Cache-Control"] = "private, no-store"
    return response


@intake_view
@require_GET
def export_xlsx(request: HttpRequest, pk: Any) -> HttpResponse:
    """The document's data as an Excel file, at any status once it has data."""
    document = get_document(request, pk, review_action=True)
    try:
        filename, content = export.export_xlsx(document, request.user)
    except IntakeError as exc:
        return HttpResponse(str(exc), status=409, content_type="text/plain")
    return _download(
        filename, content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


@intake_view
@require_GET
def export_parts_zip(request: HttpRequest, pk: Any) -> HttpResponse:
    """A split file: every part's Excel file, in one zip."""
    document = get_document(request, pk, review_action=True)
    try:
        filename, content = export.export_parts_zip(document, request.user)
    except IntakeError as exc:
        return HttpResponse(str(exc), status=409, content_type="text/plain")
    return _download(filename, content, "application/zip")


@intake_view
@require_GET
def export_json(request: HttpRequest, pk: Any) -> HttpResponse:
    """The document's data as JSON: the same JSON "Send to portal" sends."""
    document = get_document(request, pk, review_action=True)
    try:
        filename, text = export.export_json(document, request.user)
    except IntakeError as exc:
        return HttpResponse(str(exc), status=409, content_type="text/plain")
    return _download(filename, text, "application/json; charset=utf-8")


@intake_view
@require_POST
def send_to_portal(request: HttpRequest, pk: Any) -> HttpResponse:
    """POST the document's JSON to the portal; say how it went in the message area."""
    document = get_document(request, pk, review_action=True)
    try:
        code = export.send_to_portal(document, request.user)
    except IntakeError as exc:
        return show_message(request, str(exc))
    return show_message(request, f"Sent to the portal (HTTP {code}).", "ok")


@intake_view
@require_GET
def activity_list(request: HttpRequest, pk: Any) -> HttpResponse:
    document = get_document(request, pk)
    entries = document.audit_entries.select_related("actor").order_by("-timestamp")[:200]
    rows = [
        {"when": e.timestamp, "who": activity.actor_name(e), "what": activity.describe(e)}
        for e in entries
    ]
    return render(request, "document_intake/partials/activity.html", {"rows": rows})


# ------------------------------------------------------------------- ask about documents


@intake_view
@require_GET
def chat_page(request: HttpRequest) -> HttpResponse:
    """Ask about your documents. The conversation lives in the page, not on the server."""
    context = _page_context(enabled=bool(intake_settings.CHAT_ENABLED))
    context["nav_active"] = "chat"
    return render(request, "document_intake/chat.html", context)


@intake_view
@require_POST
def chat_ask(request: HttpRequest) -> HttpResponse:
    """One question: the answer, what was looked up, and the conversation so far."""
    question = request.POST.get("message", "").strip()
    try:
        history = json.loads(request.POST.get("history") or "[]")
    except json.JSONDecodeError:
        history = []
    history = chat.clean_history(history)
    if not question:
        return show_message(request, "Type a question.")
    if not ChatRateThrottle().allow_request(request, None):  # type: ignore[arg-type]
        return show_message(request, "Too many questions. Wait a minute and ask again.")
    try:
        answer = chat.ask(request.user, question, history)
    except IntakeError as exc:
        return show_message(request, f"No answer: {exc}")
    history += [
        {"role": "user", "content": question},
        chat.history_entry(answer),
    ]
    context = {
        "question": question,
        "answer": answer.answer,
        "sources": [source_view(source) for source in answer.sources],
        "unverified": answer.unverified_numbers,
        "table": answer.table,
        "history_json": json.dumps(chat.clean_history(history)),
    }
    return render(request, "document_intake/partials/chat_turn.html", context)
