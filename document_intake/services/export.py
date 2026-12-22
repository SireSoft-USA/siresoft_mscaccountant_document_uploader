"""Export of approved data.

Default CSV (unchanged), in QuickBooks-Desktop-friendly columns:
  Statements: one row per transaction  -> Date, Description, Debit, Credit, Balance
  Receipts / invoices: one row per doc -> Date, Vendor, Account, Description, Subtotal, Tax,
                                          Total, Currency
Other layouts (specification, section 10), chosen with ``layout``:
  records       one common record per journal line (CSV), the same for all four types
  records_json  the same records as JSON
  bank3         bank-feed CSV: Date, Description, Amount (money out negative)
  bank4         bank-feed CSV: Date, Description, Debit, Credit (as the review screen)
  qbo_journal   QuickBooks Online "Import journal entries" CSV, one row per posting
  iif           QuickBooks Desktop IIF general journal (tab-separated TRNS / SPL lines)
Lines an operator excluded (same-value decision) are left out of the default and bank-feed
files; in the common records they are listed with review_status "excluded_by_operator".
The target accounting system's exact import format must still be confirmed with its own
documentation.

Only approved (or already exported) documents can be exported.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import uuid
from decimal import Decimal
from typing import Any

from django.db import transaction

from document_intake.conf import intake_settings
from document_intake.exceptions import InvalidTransition
from document_intake.extraction import categories
from document_intake.extraction.schemas import SALES_INVOICE, family
from document_intake.models import AuditAction, DocType, Document, DocumentStatus, ExtractionResult
from document_intake.validators.common import money

from . import audit, journal, lifecycle, same_value

EXPORTABLE = (DocumentStatus.APPROVED, DocumentStatus.EXPORTED)
STATEMENT_COLUMNS = ["Date", "Description", "Debit", "Credit", "Balance"]
RECEIPT_COLUMNS = [
    "Date",
    "Vendor",
    "Account",
    "Description",
    "Subtotal",
    "Tax",
    "Total",
    "Currency",
]
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_text(value: str) -> str:
    """Neutralise spreadsheet formula injection in free-text cells."""
    return f"'{value}" if value.startswith(_FORMULA_PREFIXES) else value


def _money(value: Decimal | None) -> str:
    return "" if value is None else f"{value:.2f}"


def _statement_rows(result: ExtractionResult) -> list[list[str]]:
    return [
        [
            line.date.isoformat() if line.date else "",
            safe_text(line.description),
            _money(line.debit),
            _money(line.credit),
            _money(line.balance),
        ]
        for line in result.lines.filter(excluded_by_operator=False).order_by("line_no")
    ]


def _receipt_rows(result: ExtractionResult, currency_default: str) -> list[list[str]]:
    rows = list(result.fields.all())
    text = {f.key: f.value for f in rows}
    # Amounts and dates come from the normalised column only; an unreadable value that a
    # reviewer acknowledged exports as blank rather than as garbage.
    norm = {f.key: f.normalized_value for f in rows}
    taxes = [Decimal(norm[k]) for k in ("gst", "hst", "pst") if norm.get(k)]
    return [
        [
            norm.get("invoice_date", ""),
            safe_text(text.get("vendor_name", "")),
            safe_text(text.get("account", "")),
            safe_text(text.get("description", "")),
            norm.get("subtotal", ""),
            _money(sum(taxes, Decimal("0.00"))) if taxes else "",
            norm.get("total", ""),
            norm.get("currency", "") or currency_default,
        ]
    ]


LAYOUTS = ("default", "records", "records_json", "bank3", "bank4", "qbo_journal", "iif")
# QuickBooks Online "Import journal entries" (Settings > Import data > Journal entries):
# one row per posting, the rows of one entry share a Journal No.
QBO_JOURNAL_COLUMNS = [
    "Journal No",
    "Journal Date",
    "Account Name",
    "Debits",
    "Credits",
    "Description",
    "Name",
]
RECORD_COLUMNS = [
    "transaction_id",
    "entry_id",
    "document_type",
    "document_id",
    "page",
    "line",
    "date",
    "description",
    "debit",
    "credit",
    "account",
    "counterparty",
    "tax_amount",
    "tax_rate",
    "currency",
    "confidence",
    "review_status",
    # Card rows: purchase, refund, payment, fee, interest or cash_advance (added last, so
    # earlier columns keep their place).
    "transaction_type",
]
DOCUMENT_TYPES = {
    "bank_statement": "bank_statement",
    "credit_card_statement": "credit_card",
    "receipt": "receipt",
    "invoice": "invoice_bill",
}
# Fixed namespace: the same document, version, line and posting always get the same id.
_ID_NAMESPACE = uuid.UUID("6f1d2a8e-4f3b-5c1a-9d7e-2b8c0e4a7f15")


def confidence(status: str, edited: bool, method: str) -> float:
    """Extraction confidence 0-1 from the evidence the checks give, not a model probability:
    1.0 typed or confirmed by a person, 0.95 read from the PDF text and every check passes,
    0.9 read by OCR or the model and every check passes, 0.6 with a warning or a missing
    value, 0.3 with an error."""
    if edited:
        return 1.0
    if status == "error":
        return 0.3
    if status in ("warning", "missing"):
        return 0.6
    return 0.95 if method == "pdf_text" else 0.9


def _currency(result: ExtractionResult) -> str:
    field = result.fields.filter(key="currency").first()
    value = field.normalized_value if field is not None else ""
    return value or str(intake_settings.DEFAULT_CURRENCY)


def records(document: Document, result: ExtractionResult) -> list[dict[str, Any]]:
    """Common records (section 10): one per journal line, for every document type."""
    from .validation import field_input, line_input

    doc_type = document.effective_doc_type
    approved = document.status in EXPORTABLE
    rows = list(result.lines.order_by("line_no"))
    field_rows = list(result.fields.all())
    fields = {row.key: field_input(row) for row in field_rows}
    lines = [line_input(row, doc_type) for row in rows]
    entries = journal.entries_for(doc_type, fields, lines, company_name=document.company_name)
    by_no = {row.line_no: row for row in rows}
    currency = _currency(result)
    method = result.extraction_method
    out: list[dict[str, Any]] = []
    for entry in entries:
        row = by_no.get(entry.line_no) if entry.line_no is not None else None
        excluded = bool(row is not None and row.excluded_by_operator)
        if row is not None:
            score = confidence(row.status, row.edited_at is not None, method)
        else:
            figures = [f for f in field_rows if f.key in _RECEIPT_FIGURES and f.value.strip()]
            score = min(
                (confidence(f.status, f.edited_at is not None, method) for f in figures),
                default=0.3,
            )
        status = "excluded_by_operator" if excluded else "approved" if approved else "pending"
        entry_id = uuid.uuid5(
            _ID_NAMESPACE, f"{document.pk}:{result.version}:{entry.line_no}{entry.key}"
        )
        # A receipt's vendor, or an invoice's vendor or customer; statements do not say.
        counterparty = "" if row is not None else entry.description
        taxes, base = _tax_figures(fields)
        for index, posting in enumerate(entry.postings):
            tax_posting = posting.account in (
                journal.accounts()["input_tax"],
                journal.accounts()["output_tax"],
            )
            out.append(
                {
                    "transaction_id": str(uuid.uuid5(_ID_NAMESPACE, f"{entry_id}:{index}")),
                    "entry_id": str(entry_id),
                    "document_type": DOCUMENT_TYPES.get(doc_type, doc_type),
                    "document_id": str(document.pk),
                    "page": row.page if row is not None and row.page else None,
                    "line": entry.line_no,
                    "date": entry.date.isoformat() if entry.date else "",
                    "description": entry.description,
                    "debit": _money(posting.debit),
                    "credit": _money(posting.credit),
                    "account": posting.account,
                    "counterparty": counterparty,
                    "tax_amount": _money(taxes) if tax_posting and taxes else "",
                    "tax_rate": f"{taxes / base:.4f}" if tax_posting and taxes and base else "",
                    "currency": currency,
                    "confidence": score,
                    "review_status": status,
                    "transaction_type": _card_kind(doc_type, row),
                }
            )
    return out


def _card_kind(doc_type: str, row: Any) -> str:
    if doc_type != DocType.CREDIT_CARD_STATEMENT or row is None:
        return ""
    side = categories.side_of(row.debit, row.credit)
    return categories.card_kind(row.description, side) if side else ""


_RECEIPT_FIGURES = ("subtotal", "discount", "gst", "hst", "pst", "tip", "shipping", "total")


def _tax_figures(fields: dict[str, Any]) -> tuple[Decimal, Decimal | None]:
    taxes = sum((money(fields, key) or Decimal("0") for key in ("gst", "hst", "pst")), Decimal(0))
    subtotal = money(fields, "subtotal")
    discount = abs(money(fields, "discount") or Decimal("0"))
    base = subtotal - discount if subtotal is not None else None
    return taxes, base if base else None


def _bank_feed(document: Document, result: ExtractionResult, columns: int) -> list[list[str]]:
    """Statement lines (or the receipt / invoice total) as a bank feed: money out is a
    negative amount (3 columns) or in the Debit column (4 columns)."""
    doc_type = document.effective_doc_type
    found: list[tuple[str, str, Decimal, Decimal]] = []  # date, description, out, in
    if family(doc_type) == "statement":
        for line in result.lines.filter(excluded_by_operator=False).order_by("line_no"):
            found.append(
                (
                    line.date.isoformat() if line.date else "",
                    line.description,
                    line.debit or Decimal("0"),
                    line.credit or Decimal("0"),
                )
            )
    else:
        from .validation import field_input

        fields = {row.key: field_input(row) for row in result.fields.all()}
        entry = journal.receipt_entry(fields, doc_type, company_name=document.company_name)
        total = fields["total"].parsed if "total" in fields else None
        if entry is not None and isinstance(total, Decimal):
            direction, _ = journal.invoice_direction(fields, document.company_name)
            sales = doc_type == DocType.INVOICE and direction == SALES_INVOICE
            out, into = (Decimal("0"), total) if sales else (total, Decimal("0"))
            if total < 0:
                out, into = -into, -out
            found.append(
                (entry.date.isoformat() if entry.date else "", entry.description, out, into)
            )
    if columns == 3:
        return [[day, safe_text(text), _money(into - out)] for day, text, out, into in found]
    return [
        [day, safe_text(text), _money(out) if out else "", _money(into) if into else ""]
        for day, text, out, into in found
    ]


def export_csv(document: Document, actor: Any, layout: str = "default") -> tuple[str, str]:
    """Return (filename, file text). The first export moves the document to ``exported``.
    ``layout``: one of LAYOUTS (the default CSV when not given)."""
    if layout not in LAYOUTS:
        raise InvalidTransition(f"Unknown export layout {layout!r}.")
    if document.status not in EXPORTABLE:
        raise InvalidTransition("Only approved documents can be exported.")
    result = document.latest_result()
    if result is None:  # pragma: no cover - approved always has a result
        raise InvalidTransition("There is no extraction result to export.")
    if same_value.open_decisions(document):  # pragma: no cover - approval already requires it
        raise InvalidTransition("A same-value question is still open.")

    statement = family(document.effective_doc_type) == "statement"
    suffix = "csv"
    if layout in ("records", "records_json"):
        found = records(document, result)
        count = len(found)
        if layout == "records_json":
            text = json.dumps({"records": found}, indent=2)
            suffix = "json"
        else:
            text = _csv(
                RECORD_COLUMNS, [[_cell(item[key]) for key in RECORD_COLUMNS] for item in found]
            )
    elif layout in ("qbo_journal", "iif"):
        entries = _kept_entries(records(document, result))
        count = sum(len(postings) for postings in entries.values())
        if layout == "iif":
            text, suffix = _iif(document, entries), "iif"
        else:
            text = _csv(QBO_JOURNAL_COLUMNS, _qbo_rows(document, entries))
    elif layout in ("bank3", "bank4"):
        rows = _bank_feed(document, result, 3 if layout == "bank3" else 4)
        columns = (
            ["Date", "Description", "Amount"]
            if layout == "bank3"
            else ["Date", "Description", "Debit", "Credit"]
        )
        text, count = _csv(columns, rows), len(rows)
    else:
        columns = STATEMENT_COLUMNS if statement else RECEIPT_COLUMNS
        rows = (
            _statement_rows(result)
            if statement
            else _receipt_rows(result, str(intake_settings.DEFAULT_CURRENCY))
        )
        text, count = _csv(columns, rows), len(rows)

    with transaction.atomic():
        if document.status == DocumentStatus.APPROVED:
            lifecycle.mark_exported(document, actor)
        audit.record(
            AuditAction.EXPORT,
            document,
            actor,
            format="csv" if layout == "default" else layout,
            rows=count,
            version=result.version,
        )
    stem = document.original_filename.rsplit(".", 1)[0] or "document"
    name = "" if layout == "default" else f"-{layout.replace('_json', '')}"
    return f"{stem}-v{result.version}{name}.{suffix}", text


def _kept_entries(found: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The common records grouped by journal entry, without excluded lines."""
    entries: dict[str, list[dict[str, Any]]] = {}
    for item in found:
        if item["review_status"] != "excluded_by_operator":
            entries.setdefault(item["entry_id"], []).append(item)
    return entries


def _qb_date(iso: str) -> str:
    """A date the way QuickBooks reads it (QUICKBOOKS_DATE_FORMAT, default MM/DD/YYYY)."""
    if not iso:
        return ""
    return dt.date.fromisoformat(iso).strftime(str(intake_settings.QUICKBOOKS_DATE_FORMAT))


def _journal_numbers(document: Document, entries: dict[str, Any]) -> dict[str, str]:
    """A short, readable Journal No per entry: the file's first letters and a count."""
    stem = re.sub(r"[^A-Za-z0-9]", "", document.original_filename.rsplit(".", 1)[0])[:8]
    return {entry_id: f"{stem or 'DOC'}-{n}" for n, entry_id in enumerate(entries, 1)}


def _qbo_rows(document: Document, entries: dict[str, list[dict[str, Any]]]) -> list[list[str]]:
    numbers = _journal_numbers(document, entries)
    return [
        [
            numbers[entry_id],
            _qb_date(item["date"]),
            safe_text(item["account"]),
            item["debit"],
            item["credit"],
            safe_text(item["description"]),
            safe_text(item["counterparty"]),
        ]
        for entry_id, postings in entries.items()
        for item in postings
    ]


def _iif(document: Document, entries: dict[str, list[dict[str, Any]]]) -> str:
    """QuickBooks Desktop IIF: tab-separated; per entry one TRNS line (the first posting),
    SPL lines for the others and ENDTRNS. Debits are positive, credits negative, so each
    entry adds up to zero."""
    numbers = _journal_numbers(document, entries)
    columns = ["TRNSTYPE", "DATE", "ACCNT", "NAME", "AMOUNT", "DOCNUM", "MEMO"]
    lines = [
        "\t".join(["!TRNS", "TRNSID", *columns]),
        "\t".join(["!SPL", "SPLID", *columns]),
        "!ENDTRNS",
    ]
    for entry_id, postings in entries.items():
        for index, item in enumerate(postings):
            amount = Decimal(item["debit"] or "0") - Decimal(item["credit"] or "0")
            cells = [
                "TRNS" if index == 0 else "SPL",
                "",
                "GENERAL JOURNAL",
                _qb_date(item["date"]),
                _iif_text(item["account"]),
                _iif_text(item["counterparty"]),
                f"{amount:.2f}",
                numbers[entry_id],
                _iif_text(item["description"]),
            ]
            lines.append("\t".join(cells))
        lines.append("ENDTRNS")
    return "\r\n".join(lines) + "\r\n"


def _iif_text(value: str) -> str:
    """IIF cells cannot hold tabs, line breaks or double quotes."""
    return " ".join(str(value).replace('"', "'").split())


def _csv(columns: list[str], rows: list[list[str]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(columns)
    writer.writerows(rows)
    return out.getvalue()


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return safe_text(value)
    return str(value)


# ----------------------------------------------- Excel, JSON and "Send to portal"
#
# Unlike the files above, these work at any status once there is extracted data: a
# reviewer may look at the data in Excel, or hand it to the portal, before approving.
# Every file and message says whether the data is approved ("review_status"). An approved
# document becomes "exported" when its JSON is downloaded or sent, as with the CSV; the
# Excel download changes no status.

EXPORT_SCHEMA = "msc-intake-export/1"
_LINE_MONEY = ("debit", "credit", "amount", "balance", "tax", "pre_tax")


def _latest(document: Document) -> ExtractionResult:
    result: ExtractionResult | None = document.latest_result()
    if result is None:
        raise InvalidTransition("There is no extracted data to export yet.")
    return result


def review_status(document: Document) -> str:
    return "approved" if document.status in EXPORTABLE else "pending"


def _field_values(result: ExtractionResult) -> list[tuple[Any, Any]]:
    """(field row, its value: Decimal, date or text as typed)."""
    from .validation import field_input

    found = []
    for row in sorted(result.fields.all(), key=lambda f: f.position):
        parsed = field_input(row).parsed
        found.append((row, parsed if parsed is not None else row.value))
    return found


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _lines(result: ExtractionResult) -> list[Any]:
    return list(result.lines.order_by("line_no"))


def payload(document: Document, result: ExtractionResult) -> dict[str, Any]:
    """Everything the review page shows of ``document``, as JSON for the portal."""
    from django.utils import timezone

    return {
        "schema": EXPORT_SCHEMA,
        "exported_at": timezone.now().isoformat(),
        "document": {
            "id": str(document.pk),
            "filename": document.original_filename,
            "document_type": DOCUMENT_TYPES.get(
                document.effective_doc_type, document.effective_doc_type
            ),
            "status": document.status,
            "review_status": review_status(document),
            "company_name": document.company_name,
            "owner_reference": str(document.owner_reference or ""),
            "request_reference": str(document.request_reference or ""),
            "split_from": str(document.split_from_id or ""),
            "source_pages": document.source_page_numbers
            or (
                list(range(document.source_first_page, document.source_last_page + 1))
                if document.source_first_page and document.source_last_page
                else []
            ),
            "page_count": document.page_count,
            "version": result.version,
            "extraction_method": result.extraction_method,
            "model": result.model_name,
        },
        "fields": [
            {
                "key": row.key,
                "label": row.label,
                "value": _json_value(value),
                "as_printed": row.value,
                "status": row.status,
            }
            for row, value in _field_values(result)
        ],
        "lines": [
            {
                "line": line.line_no,
                "page": line.page,
                "date": _json_value(line.date) or "",
                "posting_date": _json_value(line.posting_date) or "",
                "description": line.description,
                **{key: _money(getattr(line, key)) for key in _LINE_MONEY},
                "quantity": "" if line.quantity is None else str(line.quantity.normalize()),
                "unit_price": _money(line.unit_price),
                "transaction_number": line.transaction_number,
                "card_last4": line.card_last4,
                "excluded_by_operator": line.excluded_by_operator,
                "status": line.status,
            }
            for line in _lines(result)
        ],
        "records": records(document, result),
        "issues": [
            {
                "severity": issue.severity,
                "rule": issue.rule_code,
                "field": issue.field_key,
                "line": issue.line_no,
                "message": issue.message,
                "resolved": issue.resolved,
            }
            for issue in result.issues.order_by("created_at")
        ],
    }


# Line columns for the Excel file, by family: (header, attribute). Columns with no value
# in any line are left out.
_STATEMENT_LINE_COLUMNS = [
    ("Line", "line_no"),
    ("Page", "page"),
    ("Date", "date"),
    ("Posting date", "posting_date"),
    ("Description", "description"),
    ("Debit", "debit"),
    ("Credit", "credit"),
    ("Amount", "amount"),
    ("Balance", "balance"),
    ("Transaction no.", "transaction_number"),
    ("Card", "card_last4"),
]
_BANK_HEADERS = {"debit": "Withdrawal", "credit": "Deposit"}
_ITEM_LINE_COLUMNS = [
    ("Line", "line_no"),
    ("Page", "page"),
    ("Date", "date"),
    ("Description", "description"),
    ("Quantity", "quantity"),
    ("Unit price", "unit_price"),
    ("Pre-tax", "pre_tax"),
    ("Tax", "tax"),
    ("Amount", "amount"),
]


def workbook_sheets(document: Document, result: ExtractionResult) -> list[tuple[str, list[Any]]]:
    """The Excel sheets: the lines (Transactions or Line items), Summary, Journal, Issues."""
    statement = family(document.effective_doc_type) == "statement"
    summary: list[list[Any]] = [
        ["Field", "Value"],
        ["Document", document.original_filename],
        ["Type", dict(DocType.choices).get(document.effective_doc_type, "")],
        ["Status", document.get_status_display()],
        ["Review status", review_status(document)],
        ["Company", document.company_name or "Not provided"],
        ["Extraction version", result.version],
    ]
    if document.split_from_id:
        summary.append(["Pages of the uploaded file", document.source_pages])
    summary += [[row.label, value] for row, value in _field_values(result)]

    lines = _lines(result)
    columns = _STATEMENT_LINE_COLUMNS if statement else _ITEM_LINE_COLUMNS
    if document.effective_doc_type == DocType.BANK_STATEMENT:
        # Not "Debit" and "Credit": the Journal sheet uses those from the company's side,
        # where they are the other way round from the bank's.
        columns = [(_BANK_HEADERS.get(attr, header), attr) for header, attr in columns]
    kept = [
        (header, attr)
        for header, attr in columns
        if attr in ("line_no", "description")
        or any(getattr(line, attr) not in (None, "") for line in lines)
    ]
    excluded = any(line.excluded_by_operator for line in lines)
    line_rows: list[list[Any]] = [
        [header for header, _ in kept] + (["Excluded by operator"] if excluded else [])
    ]
    for line in lines:
        row = [getattr(line, attr) for _, attr in kept]
        line_rows.append(row + (["yes" if line.excluded_by_operator else ""] if excluded else []))

    journal_rows: list[list[Any]] = [list(RECORD_COLUMNS)]
    for item in records(document, result):
        journal_rows.append(
            [
                Decimal(item[key])
                if key in ("debit", "credit", "tax_amount") and item[key]
                else item[key]
                for key in RECORD_COLUMNS
            ]
        )

    issue_rows: list[list[Any]] = [["Severity", "Field", "Line", "Message", "Resolved"]]
    for issue in result.issues.order_by("created_at"):
        issue_rows.append(
            [
                issue.severity,
                issue.field_key,
                issue.line_no,
                issue.message,
                "yes" if issue.resolved else "",
            ]
        )
    # The lines come first: a spreadsheet opens on its first sheet, and the lines are
    # what the reader opens the file for.
    return [
        ("Transactions" if statement else "Line items", line_rows),
        ("Summary", summary),
        ("Journal", journal_rows),
        ("Issues", issue_rows),
    ]


def merged_sheets(
    parts: list[tuple[str, list[tuple[str, list[Any]]]]],
) -> list[tuple[str, list[Any]]]:
    """The sheets of several documents (the invoices of one split file) as one workbook.

    ``parts`` is (label, sheets) per document, label as "pages 1-2". Sheets of the same
    name become one, with a first column "Invoice" holding the label; their columns are
    every column any part has, in the order first seen.
    """
    names: list[str] = []
    headers: dict[str, list[str]] = {}
    for _, sheets in parts:
        for name, rows in sheets:
            if name not in headers:
                names.append(name)
                headers[name] = []
            for column in rows[0] if rows else []:
                if column not in headers[name]:
                    headers[name].append(column)
    merged: list[tuple[str, list[Any]]] = []
    for name in names:
        columns = headers[name]
        rows_out: list[list[Any]] = [["Invoice", *columns]]
        for label, sheets in parts:
            for sheet_name, rows in sheets:
                if sheet_name != name or not rows:
                    continue
                position = {column: i for i, column in enumerate(rows[0])}
                for row in rows[1:]:
                    rows_out.append(
                        [
                            label,
                            *(
                                row[position[c]]
                                if c in position and position[c] < len(row)
                                else None
                                for c in columns
                            ),
                        ]
                    )
        merged.append((name, rows_out))
    return merged


def _at(row: list[Any], index: int | None) -> Any:
    return row[index] if index is not None and index < len(row) else None


def _stem(document: Document, result: ExtractionResult) -> str:
    return f"{document.original_filename.rsplit('.', 1)[0] or 'document'}-v{result.version}"


def _exported(
    document: Document, actor: Any, result: ExtractionResult, fmt: str, *, mark: bool, **extra: Any
) -> None:
    with transaction.atomic():
        if mark and document.status == DocumentStatus.APPROVED:
            lifecycle.mark_exported(document, actor)
        audit.record(
            AuditAction.EXPORT,
            document,
            actor,
            format=fmt,
            version=result.version,
            review_status=review_status(document),
            **extra,
        )


def export_xlsx(document: Document, actor: Any) -> tuple[str, bytes]:
    """(filename, .xlsx bytes) of the document's data, at any status with data."""
    from . import xlsx

    result = _latest(document)
    content = xlsx.workbook(workbook_sheets(document, result))
    _exported(document, actor, result, "xlsx", mark=False)
    return f"{_stem(document, result)}.xlsx", content


def export_parts_zip(document: Document, actor: Any) -> tuple[str, bytes]:
    """(filename, .zip bytes): one Excel file per document made from a split file.

    Raises InvalidTransition while a part is still being read, or when none has data.
    A part that failed or was rejected has no Excel in the zip.
    """
    import zipfile

    from . import xlsx

    parts = list(Document.objects.filter(split_from=document).order_by("source_first_page"))
    reading = [p for p in parts if p.status in (DocumentStatus.UPLOADED, DocumentStatus.PROCESSING)]
    if reading:
        raise InvalidTransition(
            f"{len(reading)} of the {len(parts)} documents are still being read: "
            "download them when they are done."
        )
    buffer = io.BytesIO()
    names: set[str] = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for part in parts:
            result = part.latest_result()
            if result is None:
                continue
            name = f"{_stem(part, result)}.xlsx"
            while name in names:
                name = f"{name[:-5]}-{part.pk.hex[:6]}.xlsx"
            names.add(name)
            archive.writestr(name, xlsx.workbook(workbook_sheets(part, result)))
            _exported(part, actor, result, "xlsx", mark=False, zip_of=str(document.pk))
    if not names:
        raise InvalidTransition("None of the documents made from this file has data yet.")
    stem = document.original_filename.rsplit(".", 1)[0] or "documents"
    return f"{stem} - Excel files.zip", buffer.getvalue()


def export_json(document: Document, actor: Any) -> tuple[str, str]:
    """(filename, JSON text) of the document's data, the same JSON the portal receives."""
    result = _latest(document)
    text = json.dumps(payload(document, result), indent=2, ensure_ascii=False)
    _exported(document, actor, result, "json", mark=True)
    return f"{_stem(document, result)}-data.json", text


def portal_enabled() -> bool:
    return bool(str(intake_settings.PORTAL_EXPORT_URL or "").strip())


def send_to_portal(document: Document, actor: Any) -> int:
    """POST the document's JSON to PORTAL_EXPORT_URL; the portal's HTTP status.

    Raises PortalExportFailed when the portal cannot be reached or answers with an error;
    the message names the status only, never what the portal sent back. The same document
    and version always carry the same Idempotency-Key, so a portal can ignore a resend.
    """
    import httpx

    from document_intake.exceptions import PortalExportFailed

    url = str(intake_settings.PORTAL_EXPORT_URL or "").strip()
    if not url:
        raise InvalidTransition("Sending to the portal is not set up (INTAKE_PORTAL_EXPORT_URL).")
    result = _latest(document)
    headers = {"Idempotency-Key": f"{document.pk}:{result.version}"}
    token = str(intake_settings.PORTAL_EXPORT_TOKEN or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = httpx.post(
            url,
            json=payload(document, result),
            headers=headers,
            timeout=float(intake_settings.PORTAL_EXPORT_TIMEOUT_SECONDS),
        )
    except httpx.HTTPError as exc:
        raise PortalExportFailed("The portal could not be reached; nothing was sent.") from exc
    if response.status_code >= 300:
        raise PortalExportFailed(
            f"The portal did not accept the data (HTTP {response.status_code})."
        )
    _exported(document, actor, result, "portal", mark=True, http_status=response.status_code)
    return response.status_code
