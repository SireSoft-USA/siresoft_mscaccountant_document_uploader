"""SPLIT_BY="page" (the default): every page of a PDF of invoices is a document of its
own, and the split file offers every part's Excel in one zip. Names are invented."""

from __future__ import annotations

import io
import zipfile

import pytest
from django.urls import reverse

from document_intake.models import AuditAction, AuditLog, DocType, Document, DocumentStatus
from document_intake.services.extraction import run_extraction
from document_intake.tests.e2e.test_split_documents import ANSWER, FOUR, upload
from document_intake.tests.fakes import FakeProvider

pytestmark = pytest.mark.django_db


def review(doc) -> str:
    return reverse("document_intake:document-review", args=[doc.pk])


def zip_url(doc) -> str:
    return reverse("document_intake:export-parts-zip", args=[doc.pk])


def test_every_page_is_a_document_even_an_invoice_over_two_pages(user) -> None:
    first = "Maple Foods Inc. Invoice\nInvoice # P10400\nMarinate 4 95.00 380.00"
    second = "Invoice  Page 2 of 2\nInvoice # P10400\nTotal $650.00"
    parent = upload(user, [FOUR[0], first, second])
    assert run_extraction(parent.id, FakeProvider(dict(ANSWER))) is None
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    parts = Document.objects.filter(split_from=parent).order_by("source_first_page")
    assert [(p.source_first_page, p.source_last_page) for p in parts] == [(1, 1), (2, 2), (3, 3)]


def test_one_page_and_statements_are_not_split(user) -> None:
    one = upload(user, FOUR[:1])
    assert run_extraction(one.id, FakeProvider(dict(ANSWER))) is not None
    statement = upload(user, FOUR, doc_type=DocType.BANK_STATEMENT)
    from document_intake.services import splitting

    assert (
        splitting.parts_of(
            statement, DocType.BANK_STATEMENT, "--- Page 1 ---\nx\n--- Page 2 ---\ny"
        )
        == []
    )


def test_every_parts_excel_in_one_zip(client, staff_user, user) -> None:
    client.force_login(staff_user)
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    parts = list(Document.objects.filter(split_from=parent).order_by("source_first_page"))
    assert len(parts) == 4

    # Still being read: no button, and the zip is refused.
    html = client.get(review(parent)).content.decode()
    assert 'id="download-all-excel"' not in html
    assert client.get(zip_url(parent)).status_code == 409

    for part in parts:
        run_extraction(part.id, FakeProvider(dict(ANSWER)))
    assert 'id="download-all-excel"' in client.get(review(parent)).content.decode()
    response = client.get(zip_url(parent))
    assert response.status_code == 200
    assert response["Content-Type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert len(names) == 4
    assert all(name.endswith(".xlsx") for name in names)
    assert len(set(names)) == 4
    exports = AuditLog.objects.filter(action=AuditAction.EXPORT, document__split_from=parent)
    assert exports.count() == 4


def test_only_reviewers_download_the_zip(client, user) -> None:
    client.force_login(user)
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    assert client.get(zip_url(parent)).status_code == 403
