"""Run the validation engine on a stored result and persist issues and statuses.

Called after extraction and again after every reviewer edit. Issues that persist across
runs keep their ``resolved`` flag; issues that no longer apply are removed (they are
derived data, regenerated from the fields and lines, not financial records).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone

from document_intake.conf import intake_settings
from document_intake.extraction import bank_processor, parsing
from document_intake.extraction import statement_processor as processor
from document_intake.extraction.schemas import OPTIONAL_KEYS, REVIEWER_KEYS, family
from document_intake.models import (
    DocType,
    Document,
    ExtractedField,
    ExtractedLine,
    ExtractionResult,
    FieldStatus,
    ValidationIssue,
)
from document_intake.validators import (
    FieldInput,
    Issue,
    LineInput,
    RuleConfig,
    derive_statuses,
    validate,
)
from document_intake.validators.types import Sev

from . import card_statement, journal, same_value

IssueKey = tuple[str, str, int | None, str]
EXCLUDED_REASON = "Excluded by operator (same-value decision)."


def rule_config() -> RuleConfig:
    return RuleConfig(
        today=timezone.localdate(),
        tolerance=Decimal(str(intake_settings.AMOUNT_TOLERANCE)),
        expected_tax_rate=Decimal(str(intake_settings.EXPECTED_TAX_RATE)),
    )


def field_input(row: ExtractedField) -> FieldInput:
    currency = str(intake_settings.DEFAULT_CURRENCY)
    return parsing.parse_header(row.key, row.value, currency).as_input(row.key)


def line_input(row: ExtractedLine, doc_type: str) -> LineInput:
    """Unedited lines are re-parsed from the model's raw values (keeping parse problems);
    edited lines are checked from their typed columns."""
    statement = family(doc_type) == "statement"
    if row.edited_at is None and row.raw:
        rebuilt = parsing.build_lines(
            doc_type, {"transactions" if statement else "line_items": [row.raw]}
        )[0]
        rebuilt.line_no = row.line_no
        return replace(rebuilt.as_input(), category=row.category)
    line = parsing.LineRow(
        line_no=row.line_no,
        raw=row.raw,
        date=row.date,
        description=row.description,
        debit=row.debit,
        credit=row.credit,
        amount=row.amount,
        balance=row.balance,
        tax=row.tax,
        posting_date=row.posting_date,
        quantity=row.quantity,
        unit_price=row.unit_price,
    )
    if doc_type == DocType.CREDIT_CARD_STATEMENT:
        line.problems = parsing.card_line_problems(line)
    elif statement:
        line.problems = parsing.statement_line_problems(line)
    else:
        line.problems = parsing.item_line_problems(line)
    return replace(line.as_input(), category=row.category)


RECEIPT_AMOUNTS = ("subtotal", "gst", "hst", "pst", "total")


def amounts_not_in_text(
    raw_text: str, rows: list[ExtractedField], fields: dict[str, FieldInput]
) -> list[Issue]:
    """Receipt and invoice amounts that the document's own text does not show.

    The text is the PDF's text layer or, for scans and photos, what OCR read: a second
    reading, independent of the model. Without any text (OCR off) nothing is checked.
    """
    pages = processor.split_pages(raw_text)
    if not pages:
        return []
    printed = processor.printed_amounts(pages)
    labels = {row.key: row.label for row in rows}
    issues = []
    for key in RECEIPT_AMOUNTS:
        value = fields[key].parsed if key in fields else None
        if isinstance(value, Decimal) and value != 0 and abs(value) not in printed:
            issues.append(
                Issue(
                    "value_not_in_text",
                    Sev.WARNING,
                    f"{labels.get(key, key)} {value:,.2f} is not in the document text "
                    "(PDF text or OCR); check it against the document.",
                    key,
                )
            )
    return issues


def subtotal_set_aside(data: Mapping[str, Any], fields: Mapping[str, FieldInput]) -> list[Issue]:
    """Say so when extraction set the model's subtotal aside (``invoice_text``) and the
    field is still blank: the reviewer sees what the model said and what is used instead."""
    check = data.get("subtotal_check") or {}
    item = fields.get("subtotal")
    if not check or (item is not None and not item.is_blank):
        return []
    said = Decimal(str(check.get("model_subtotal") or "0"))
    why = (
        "the document does not print a subtotal"
        if check.get("reason") == "not_printed"
        else "it is the total itself, and the line items plus tax give the total"
    )
    lines = check.get("line_total")
    used = (
        f"the line items ({Decimal(str(lines)):,.2f}) are used instead"
        if lines is not None
        else "the total less the taxes is used instead"
    )
    return [
        Issue(
            "subtotal_not_printed",
            Sev.INFO,
            f"The reading gave a subtotal of {said:,.2f}, but {why}: it was left blank and "
            f"{used}. Type a subtotal if the document shows one.",
            "subtotal",
        )
    ]


def bank_totals(data: Mapping[str, Any], lines: Sequence[LineInput]) -> list[Issue]:
    """Withdrawals and deposits against the totals and counts the statement prints."""
    info = data.get("bank") or {}
    totals = info.get("printed_totals") or {}
    if not totals:
        return []
    debits = sum((line.debit or Decimal("0") for line in lines), Decimal("0"))
    credits = sum((line.credit or Decimal("0") for line in lines), Decimal("0"))
    problems = bank_processor.totals_problems(
        totals,
        debits,
        credits,
        sum(1 for line in lines if line.debit),
        sum(1 for line in lines if line.credit),
    )
    # Totals read from a scan by the model can be misread themselves: a warning only.
    severity = Sev.ERROR if info.get("rows_from_text") else Sev.WARNING
    return [Issue("bank_totals_mismatch", severity, message) for message in problems]


def _pages_text(pages: Sequence[int]) -> str:
    numbers = [str(page) for page in pages]
    if not numbers:
        return "Some pages"
    if len(numbers) == 1:
        return f"Page {numbers[0]}"
    return f"Pages {', '.join(numbers[:-1])} and {numbers[-1]}"


# Problems that other checks do not already report on the review page.
OWN_PROBLEMS = {
    "lines_not_understood": "Some lines with amounts were not understood",
    "duplicate_rows": "A row repeats the row before it, printed balance included",
}


def extraction_issues(data: Mapping[str, Any]) -> list[Issue]:
    """How the statement was read, when a person should know: the model read some pages of
    a digital PDF, the model could not be reached, or the text reading has gaps no other
    check reports."""
    record = data.get("extraction") or {}
    fallback = record.get("fallback") or {}
    final = (record.get("quality") or {}).get("problems") or []
    first = (record.get("primary_quality") or {}).get("problems") or []
    reasons = "; ".join(
        problem["message"].rstrip(".")
        for problem in first
        if problem["code"] in fallback.get("reasons", [])
    )
    where = _pages_text(fallback.get("pages") or [])
    source = "the scan's OCR text" if record.get("primary") == "ocr_positions" else "the PDF text"
    issues: list[Issue] = []
    outcome = fallback.get("outcome")
    if outcome == "used":
        issues.append(
            Issue(
                "extraction_fallback",
                Sev.WARNING,
                f"{where} could not be read reliably from {source} ({reasons}). The model "
                "read them and its reading fits the balances better. Check those rows.",
            )
        )
    elif outcome == "kept_text":
        issues.append(
            Issue(
                "extraction_fallback",
                Sev.WARNING,
                f"{where} could not be read reliably from {source} ({reasons}). The "
                f"model's reading was not better, so {source} was kept. Check those rows.",
            )
        )
    elif outcome == "failed":
        issues.append(
            Issue(
                "extraction_fallback_failed",
                Sev.WARNING,
                f"{where} could not be read reliably from {source} ({reasons}), and the "
                f"model could not be asked. Only {source} was used: check those rows or "
                "reprocess later.",
            )
        )
    for problem in final:
        if problem["code"] in OWN_PROBLEMS:
            issues.append(
                Issue(
                    f"extraction_{problem['code']}",
                    Sev.WARNING,
                    f"{OWN_PROBLEMS[problem['code']]} ({_pages_text(problem['pages']).lower()}"
                    "). Check them against the document.",
                )
            )
    return issues


def classification_issues(classification: Mapping[str, Any]) -> list[Issue]:
    """The model's document type, when the document's words point to another type."""
    suggested = str(classification.get("words_suggest") or "")
    if not suggested:
        return []
    label = dict(DocType.choices).get(suggested, suggested).lower()
    return [
        Issue(
            "classification_unsure",
            Sev.WARNING,
            f"The document type was detected by the model, but the document's words look more "
            f"like a {label}. Check the type; reprocess with the right type if it is wrong.",
        )
    ]


def pages_not_read(data: Mapping[str, Any]) -> list[Issue]:
    """A long scan read from its first pages only (extraction ``pages_not_read``): the rest
    is not in this result and is uploaded as a document of its own."""
    unread = data.get("pages_not_read") or {}
    if not unread:
        return []
    first, last, read = unread.get("first"), unread.get("last"), unread.get("read")
    pages = f"Page {first}" if first == last else f"Pages {first}-{last}"
    return [
        Issue(
            "pages_not_read",
            Sev.WARNING,
            f"{pages} of this scan were not read: the model takes {read} page images at "
            "once. Anything printed only there (more items, the totals) is missing here. "
            "Upload those pages separately as a document of their own.",
        )
    ]


def read_in_parts(data: Mapping[str, Any]) -> list[Issue]:
    """A long digital invoice read in parts (extraction ``read_in_parts``): the line items
    were joined from several readings, so a reviewer checks the totals against them."""
    parts = data.get("read_in_parts") or 0
    if not parts:
        return []
    return [
        Issue(
            "read_in_parts",
            Sev.WARNING,
            f"This invoice is too long for one reading: it was read in {parts} parts and "
            "the line items joined. Check that no item is missing or repeated where one "
            "part ends and the next begins.",
        )
    ]


def page_numbering_restarts(data: Mapping[str, Any]) -> list[Issue]:
    """A statement read as one whose printed page numbers start again at 1 (extraction
    ``page_numbering_restarts``): the file may hold more than one statement."""
    restarts = data.get("page_numbering_restarts") or []
    if not restarts:
        return []
    pages = ", ".join(str(page) for page in restarts)
    word = "page" if len(restarts) == 1 else "pages"
    return [
        Issue(
            "page_numbering_restarts",
            Sev.WARNING,
            f"The printed page numbers start again at 1 on {word} {pages} of this file: it "
            "may hold more than one statement. Check; if it does, upload each statement as "
            "a file of its own.",
        )
    ]


# Receipts and invoices are told apart loosely, by the model and by people alike: either is
# a bill, so one taken for the other is not worth a warning.
_KIND: dict[str, str] = {DocType.RECEIPT: "bill", DocType.INVOICE: "bill"}
_A_TYPE: dict[str, str] = {
    DocType.BANK_STATEMENT: "a bank statement",
    DocType.CREDIT_CARD_STATEMENT: "a credit card statement",
    DocType.RECEIPT: "a receipt",
    DocType.INVOICE: "an invoice or bill",
}


def doc_type_mismatch(document: Document) -> list[Issue]:
    """The type was given by someone else (the portal's category) and the model reads the
    file as another kind of document: certificates filed as bank statements, and such."""
    split_from = document.split_from
    checked = document.verify_doc_type or bool(split_from and split_from.verify_doc_type)
    given, seen = document.doc_type, document.detected_doc_type
    if not checked or given == DocType.AUTO or not seen or given == seen:
        return []
    if given not in _A_TYPE or seen not in _A_TYPE:
        return []
    if _KIND.get(given, given) == _KIND.get(seen, seen):
        return []
    return [
        Issue(
            "doc_type_mismatch",
            Sev.WARNING,
            f"This doesn't look like {_A_TYPE[given]}: it reads as {_A_TYPE[seen]}. "
            "Check the category in the portal before going on.",
        )
    ]


def _key(issue: Issue | ValidationIssue) -> IssueKey:
    return (issue.rule_code, issue.field_key or "", issue.line_no, issue.message)


def validate_result(result: ExtractionResult) -> list[ValidationIssue]:
    """Validate ``result``, store its issues and update every field and line status."""
    doc_type = result.document.effective_doc_type
    field_rows = list(result.fields.all())
    # Soft-deleted lines are excluded; receipts are needed by the card report.
    line_rows = list(result.lines.prefetch_related("receipts"))
    fields = {row.key: field_input(row) for row in field_rows}
    # Same-value entries (section 8): the operator's decisions say which lines are left out.
    same_value.sync(result, same_value.find(result, fields, line_rows), line_rows)
    kept_rows = [row for row in line_rows if not row.excluded_by_operator]
    lines = [line_input(row, doc_type) for row in kept_rows]

    report = card_statement.build_report(result, field_rows, kept_rows)
    found = validate(doc_type, fields, lines, rule_config(), check_balance=report is None)
    if report is not None:
        removed = result.structured_data.get("removed_rows") or []
        found += card_statement.report_issues(report, removed)
    if family(doc_type) == "receipt_invoice":
        found += amounts_not_in_text(result.raw_text, field_rows, fields)
        found += subtotal_set_aside(result.structured_data, fields)
    found += pages_not_read(result.structured_data or {})
    found += read_in_parts(result.structured_data or {})
    found += page_numbering_restarts(result.structured_data or {})
    found += doc_type_mismatch(result.document)
    if doc_type == DocType.BANK_STATEMENT:
        found += bank_totals(result.structured_data, lines)
    if family(doc_type) == "statement":
        found += extraction_issues(result.structured_data)
    found += classification_issues(result.classification or {})
    found += journal.journal_issues(
        doc_type,
        fields,
        lines,
        rule_config().tolerance,
        company_name=result.document.company_name,
    )
    optional = REVIEWER_KEYS | OPTIONAL_KEYS
    if (result.structured_data or {}).get("subtotal_check"):
        optional |= {"subtotal"}  # left blank on purpose: not "missing"
    field_status, line_status = derive_statuses(fields, lines, found, reviewer_keys=optional)

    with transaction.atomic():
        existing = {_key(issue): issue for issue in result.issues.all()}
        wanted = {_key(issue): issue for issue in found}
        stale = [issue.pk for key, issue in existing.items() if key not in wanted]
        if stale:
            ValidationIssue.objects.filter(pk__in=stale).delete()
        ValidationIssue.objects.bulk_create(
            ValidationIssue(
                result=result,
                rule_code=issue.rule_code,
                severity=issue.severity.value,
                field_key=issue.field_key,
                line_no=issue.line_no,
                message=issue.message[:500],
            )
            for key, issue in wanted.items()
            if key not in existing
        )

        for row in field_rows:
            state = field_status[row.key]
            row.status, row.status_reason = state.status, state.reason[:255]
            row.normalized_value = parsing.parse_header(
                row.key, row.value, str(intake_settings.DEFAULT_CURRENCY)
            ).normalized_value
        ExtractedField.objects.bulk_update(
            field_rows, ["status", "status_reason", "normalized_value"]
        )
        for line in line_rows:
            if line.excluded_by_operator:
                line.status, line.status_reason = FieldStatus.OK, EXCLUDED_REASON
                continue
            state = line_status[line.line_no]
            line.status, line.status_reason = state.status, state.reason[:255]
        ExtractedLine.objects.bulk_update(line_rows, ["status", "status_reason"])

    return list(result.issues.all())
