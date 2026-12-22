"""Proposed accounts (rules and the reviewer's history), the QuickBooks exports, the row
snippet on the review page and long invoices read in parts. Names and amounts are invented.
"""

from __future__ import annotations

import copy
import csv
import dataclasses
import io
import uuid
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.exceptions import DocumentTooLarge
from document_intake.extraction import schemas
from document_intake.models import DocType, DocumentStatus, ExtractedLine
from document_intake.services import export, lifecycle
from document_intake.services.extraction import run_extraction
from document_intake.tests.conftest import make_pdf
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import BANK_STATEMENT, RECEIPT, FakeProvider
from document_intake.tests.unit.test_sources import statement_pdf

pytestmark = pytest.mark.django_db
CLIENT = uuid.UUID("00000000-0000-4000-8000-000000000001")

PRINTED = make_pdf(
    [
        "Sample Bank  Account 1234  September 2026",
        "Sep 03  Rent                     1,500.00            3,500.00",
        "Sep 15  Client payment                      700.00   4,200.00",
        "Closing balance 4,200.00",
    ]
)


def extracted(user, data=BANK_STATEMENT, doc_type=DocType.BANK_STATEMENT, content=None):
    doc = DocumentFactory(
        uploaded_by=user,
        content=content or statement_pdf(),
        doc_type=doc_type,
        owner_reference=CLIENT,
    )
    run_extraction(doc.id, FakeProvider(copy.deepcopy(data)))
    doc.refresh_from_db()
    return doc


def accounts(doc) -> dict[str, tuple[str, str]]:
    return {
        line.description: (line.category, line.raw.get("account_source", ""))
        for line in doc.latest_result().lines.order_by("line_no")
    }


def test_rows_get_a_proposed_account(user, settings) -> None:
    rules = [{"match": "rent", "account": "Rent"}]
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "ACCOUNT_RULES": rules}
    doc = extracted(user)
    assert accounts(doc) == {
        "Rent": ("Rent", "rule"),
        "Client payment": ("Uncategorized Income", "default"),
    }


def test_the_reviewers_account_is_proposed_on_the_next_statement(user, staff_user) -> None:
    first = extracted(user)
    ExtractedLine.objects.filter(result__document=first, description="Client payment").update(
        category="Consulting Revenue"
    )
    lifecycle.approve(first, staff_user, acknowledge_errors=True)
    second = extracted(user)
    assert accounts(second)["Client payment"] == ("Consulting Revenue", "history")
    other_client = DocumentFactory(
        uploaded_by=user, content=statement_pdf(), doc_type=DocType.BANK_STATEMENT
    )
    run_extraction(other_client.id, FakeProvider(copy.deepcopy(BANK_STATEMENT)))
    assert accounts(other_client)["Client payment"][1] == "default"


def test_quickbooks_exports(user, staff_user) -> None:
    doc = lifecycle.approve(extracted(user), staff_user, acknowledge_errors=True)
    name, text = export.export_csv(doc, staff_user, "qbo_journal")
    assert name.endswith(".csv")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == export.QBO_JOURNAL_COLUMNS
    assert len(rows) == 1 + 4  # two entries, two postings each
    assert rows[1][1] == "09/03/2026"
    assert rows[1][0] == rows[2][0] != rows[3][0]  # one Journal No per entry
    debits = sum(Decimal(row[3] or 0) for row in rows[1:])
    assert debits == sum(Decimal(row[4] or 0) for row in rows[1:]) == Decimal("2200.00")

    doc.refresh_from_db()  # now exported
    name, text = export.export_csv(doc, staff_user, "iif")
    assert name.endswith(".iif")
    lines = text.split("\r\n")
    assert lines[0].split("\t")[:3] == ["!TRNS", "TRNSID", "TRNSTYPE"]
    assert lines[2] == "!ENDTRNS"
    body = [line.split("\t") for line in lines[3:] if line and line != "ENDTRNS"]
    assert [cells[0] for cells in body] == ["TRNS", "SPL", "TRNS", "SPL"]
    assert body[0][2] == "GENERAL JOURNAL"
    assert body[0][3] == "09/03/2026"
    assert sum(Decimal(cells[6]) for cells in body) == 0  # debits = credits
    assert text.count("ENDTRNS") == 1 + 2


def test_card_rows_are_exported_with_their_type(user, staff_user) -> None:
    doc = lifecycle.approve(extracted(user), staff_user, acknowledge_errors=True)
    found = export.records(doc, doc.latest_result())
    assert "transaction_type" in found[0]


def test_row_snippet_and_viewer_mark_the_row(user, staff_user) -> None:
    doc = extracted(user, content=PRINTED)
    rent = doc.latest_result().lines.get(description="Rent")
    client = Client()
    client.force_login(staff_user)
    url = reverse("document_intake:line-snippet", args=[doc.pk, rent.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert response["Content-Type"] == "image/png"
    viewer = client.get(
        reverse("document_intake:viewer", args=[doc.pk]), {"page": 1, "line": str(rent.pk)}
    )
    assert url in viewer.content.decode()


def test_no_snippet_when_the_row_is_not_on_the_page(user, staff_user) -> None:
    doc = extracted(user)  # the PDF does not print these amounts
    rent = doc.latest_result().lines.get(description="Rent")
    client = Client()
    client.force_login(staff_user)
    url = reverse("document_intake:line-snippet", args=[doc.pk, rent.pk])
    assert client.get(url).status_code == 404
    viewer = client.get(
        reverse("document_intake:viewer", args=[doc.pk]), {"page": 1, "line": str(rent.pk)}
    )
    assert "digital PDFs only" in viewer.content.decode()


# ------------------------------------------------------------------ long invoices


def long_invoice_pdf(pages: int) -> bytes:
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=letter)
    for page in range(1, pages + 1):
        pdf.drawString(72, 750, f"Sample Supplies Ltd  Invoice No: 10077  Page {page} of {pages}")
        for row in range(20):
            pdf.drawString(72, 720 - 18 * row, f"Item {page}-{row} sample hardware part 5.00")
        pdf.showPage()
    pdf.save()
    return out.getvalue()


class PartsProvider(FakeProvider):
    """Answers each part with one line item and the total on the last part only."""

    def complete_json(self, request):
        response = super().complete_json(request)
        if request.schema is schemas.CLASSIFICATION_SCHEMA:
            return response
        part = sum(1 for r in self.requests if r.schema is not schemas.CLASSIFICATION_SCHEMA)
        data = copy.deepcopy(RECEIPT)
        data["line_items"] = [{**RECEIPT["line_items"][0], "description": f"Part {part}"}]
        data["total"] = "113.00" if part == 3 else None
        return dataclasses.replace(response, data=data)


def test_a_long_invoice_is_read_in_parts(user, settings) -> None:
    limit = 1100  # a little more than one page of text
    # SPLIT_BY "invoice" keeps an invoice's pages together ("page", the default, would make
    # each page a document of its own).
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "MAX_TEXT_CHARS": limit,
        "SPLIT_BY": "invoice",
    }
    doc = DocumentFactory(uploaded_by=user, content=long_invoice_pdf(3), doc_type=DocType.INVOICE)
    provider = PartsProvider()
    result = run_extraction(doc.id, provider)
    doc.refresh_from_db()
    assert doc.status == DocumentStatus.NEEDS_REVIEW
    asked = [r for r in provider.requests if r.schema is not schemas.CLASSIFICATION_SCHEMA]
    assert len(asked) == 3
    assert all(len(r.user) < limit + 1500 for r in asked)  # the task and one part
    assert "--- Page 3 ---" in asked[2].user
    assert "--- Page 1 ---" not in asked[2].user
    assert result.structured_data["read_in_parts"] == 3
    assert result.structured_data["total"] == "113.00"
    items = [item["description"] for item in result.structured_data["line_items"]]
    assert items == ["Part 1", "Part 2", "Part 3"]
    codes = {issue.rule_code for issue in result.issues.all()}
    assert "read_in_parts" in codes


def test_a_long_statement_is_still_too_large(user, settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "MAX_TEXT_CHARS": 1100}
    doc = DocumentFactory(
        uploaded_by=user, content=long_invoice_pdf(3), doc_type=DocType.BANK_STATEMENT
    )
    with pytest.raises(DocumentTooLarge):
        run_extraction(doc.id, FakeProvider(copy.deepcopy(BANK_STATEMENT)))
