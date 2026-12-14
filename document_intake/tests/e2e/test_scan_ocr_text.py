"""SCAN_INPUT="ocr_text": a scan's OCR text goes to the model in place of its page images.

Text needs no vision model, so the call is faster and can run on the GPU when page images
cannot. A page whose OCR text is too short still goes as an image. Names and amounts are
invented.
"""

from __future__ import annotations

import io
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest
from PIL import Image

from document_intake.exceptions import ProviderUnavailable
from document_intake.extraction import quality, schemas, sources
from document_intake.models import DocType, Document, DocumentStatus, ExtractionMethod
from document_intake.services import bank_extraction, card_extraction, extraction, purge
from document_intake.services.extraction import PreparedInput, run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import FakeProvider

ANSWER: dict[str, Any] = {
    "vendor_name": "Maple Foods Inc.",
    "invoice_number": "P10400",
    "invoice_date": "2025-09-15",
    "total": "95.00",
    "line_items": [],
}

PAGE_ONE = "Maple Foods Inc. Invoice\nInvoice # P10400\nMarinate 4 95.00\nBalance Due $95.00"
PAGE_TWO = "Maple Foods Inc. Statement page two\nBalance Due 1,250.00 on 2025-09-30"


@pytest.fixture
def ocr_text_mode(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SCAN_INPUT": "ocr_text"}


def scan(pages: int) -> bytes:
    """An image-only PDF (no text layer), like a scanner produces."""
    images = [Image.new("RGB", (300, 400), "white") for _ in range(pages)]
    out = io.BytesIO()
    images[0].save(out, format="PDF", save_all=True, append_images=images[1:])
    return out.getvalue()


def prepared(pages: list[str], method: str = ExtractionMethod.VISION_OCR) -> PreparedInput:
    return PreparedInput(
        ExtractionMethod(method),
        len(pages),
        images=tuple(f"png{n}".encode() for n in range(1, len(pages) + 1)),
        ocr_text=sources.joined_pages(pages),
    )


# ------------------------------------------------------------------ which pages go as text


def test_images_are_sent_unless_the_setting_says_ocr_text() -> None:
    assert prepared([PAGE_ONE]).ocr_pages([1]) is None


def test_ocr_text_mode_gives_the_text_of_the_pages_asked(ocr_text_mode) -> None:
    assert prepared([PAGE_ONE, PAGE_TWO]).ocr_pages([2]) == [PAGE_TWO]
    assert prepared([PAGE_ONE, PAGE_TWO]).ocr_pages([1, 2]) == [PAGE_ONE, PAGE_TWO]


def test_a_page_with_too_little_ocr_text_goes_as_an_image(ocr_text_mode) -> None:
    assert prepared([PAGE_ONE, "12.00"]).ocr_pages([2]) is None
    assert prepared([PAGE_ONE, "12.00"]).ocr_pages([1, 2]) is None
    assert prepared([PAGE_ONE, "12.00"]).ocr_pages([1]) == [PAGE_ONE]


def test_no_ocr_or_a_page_ocr_did_not_read_goes_as_an_image(ocr_text_mode) -> None:
    assert prepared([PAGE_ONE]).ocr_pages([2]) is None
    assert replace_ocr(prepared([PAGE_ONE]), "").ocr_pages([1]) is None


def test_text_longer_than_the_model_takes_goes_as_images(settings, ocr_text_mode) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "MAX_TEXT_CHARS": 100}
    assert prepared([PAGE_ONE, PAGE_TWO]).ocr_pages([1, 2]) is None


def test_a_digital_pdf_is_not_affected(ocr_text_mode) -> None:
    digital = PreparedInput(ExtractionMethod.PDF_TEXT, 1, text=PAGE_ONE)
    assert digital.ocr_pages([1]) is None


def replace_ocr(given: PreparedInput, ocr: str) -> PreparedInput:
    return replace(given, ocr_text=ocr)


# ------------------------------------------------------------------ invoices and receipts


def upload(user, monkeypatch, pages: list[str]):
    monkeypatch.setattr(sources, "ocr_pdf_text", lambda data: sources.joined_pages(pages))
    return DocumentFactory(
        uploaded_by=user,
        content=scan(len(pages)),
        doc_type=DocType.INVOICE,
        original_filename="scan.pdf",
    )


@pytest.mark.django_db
def test_a_scanned_invoice_is_read_from_its_ocr_text(user, monkeypatch, ocr_text_mode):
    document = upload(user, monkeypatch, [PAGE_ONE])
    provider = FakeProvider(dict(ANSWER))

    result = run_extraction(document.id, provider)

    assert result is not None
    document.refresh_from_db()
    assert document.status == DocumentStatus.NEEDS_REVIEW
    request = provider.requests[-1]
    assert request.images == ()
    assert request.vision is False
    assert "read by OCR" in request.user
    assert "Invoice # P10400" in request.user
    # Still recorded as a scan: the checks made for OCR text stay as they were.
    assert result.extraction_method == ExtractionMethod.VISION_OCR


@pytest.mark.django_db
def test_by_default_a_scanned_invoice_is_read_from_its_images(user, monkeypatch):
    document = upload(user, monkeypatch, [PAGE_ONE])
    provider = FakeProvider(dict(ANSWER))

    run_extraction(document.id, provider)

    request = provider.requests[-1]
    assert len(request.images) == 1
    assert request.vision is True


@pytest.mark.django_db
def test_a_scan_ocr_could_not_read_is_still_read_from_its_images(user, monkeypatch, ocr_text_mode):
    document = upload(user, monkeypatch, ["   "])
    provider = FakeProvider(dict(ANSWER))

    run_extraction(document.id, provider)

    assert len(provider.requests[-1].images) == 1


def test_auto_detect_also_reads_the_ocr_text(ocr_text_mode) -> None:
    provider = FakeProvider(doc_type=DocType.INVOICE)
    assert extraction.classify(provider, prepared([PAGE_ONE])) == DocType.INVOICE
    assert provider.requests[0].images == ()
    assert provider.requests[0].schema is schemas.CLASSIFICATION_SCHEMA


# ------------------------------------------------------------------ statements, page by page


def test_a_bank_statement_page_goes_as_text_or_as_an_image(ocr_text_mode) -> None:
    given = prepared([PAGE_ONE, "1"])
    reader = bank_extraction._Pages(FakeProvider(), given, [PAGE_ONE, "1"])

    as_text = reader._request(1)
    assert as_text.images == ()
    assert "Invoice # P10400" in as_text.user
    assert "This is page 1 of 2." in as_text.user

    as_image = reader._request(2)
    assert as_image.images == (b"png2",)
    assert as_image.vision is True


def test_a_card_statement_page_goes_as_text(ocr_text_mode) -> None:
    provider = FakeProvider(error=ProviderUnavailable("stop after the first request"))
    with pytest.raises(ProviderUnavailable):
        card_extraction._extract(
            provider, prepared([PAGE_TWO]), quality.ExtractionRecord(primary="vision")
        )

    request = provider.requests[0]
    assert request.images == ()
    assert "Balance Due 1,250.00" in request.user
    assert "This is page 1 of 1." in request.user


# ------------------------------------------------------------------ split parts: OCR once


@pytest.mark.django_db
def test_split_parts_keep_their_ocr_text_and_are_not_read_again(user, monkeypatch):
    reads: list[int] = []

    def ocr(data: bytes) -> str:
        reads.append(1)
        return sources.joined_pages([PAGE_ONE, PAGE_TWO, "Third page of the scan, 3.00"])

    monkeypatch.setattr(sources, "ocr_pdf_text", ocr)
    parent = DocumentFactory(
        uploaded_by=user, content=scan(3), doc_type=DocType.INVOICE, original_filename="s.pdf"
    )

    assert run_extraction(parent.id, FakeProvider(dict(ANSWER))) is None
    assert len(reads) == 1
    parts = list(Document.objects.filter(split_from=parent).order_by("source_first_page"))
    assert [part.ocr_text for part in parts] == [
        sources.joined_pages([PAGE_ONE]),
        sources.joined_pages([PAGE_TWO]),
        sources.joined_pages(["Third page of the scan, 3.00"]),
    ]

    result = run_extraction(parts[1].id, FakeProvider(dict(ANSWER)))

    assert len(reads) == 1  # the part was not read by OCR again
    assert result is not None
    assert result.extraction_method == ExtractionMethod.VISION_OCR
    assert "Balance Due 1,250.00" in result.raw_text


def test_ocr_text_for_another_page_count_is_not_reused(monkeypatch) -> None:
    monkeypatch.setattr(sources, "ocr_pdf_text", lambda data: sources.joined_pages(["a", "b"]))
    given = sources.joined_pages([PAGE_ONE])
    assert extraction.prepare_input(scan(2), "application/pdf", given).ocr_text != given


@pytest.mark.django_db
def test_purge_clears_the_kept_ocr_text(staff_user) -> None:
    document = DocumentFactory(uploaded_by=staff_user, ocr_text=sources.joined_pages([PAGE_ONE]))
    with patch("django.db.transaction.on_commit", lambda fn: fn()):
        purge.purge_document(document, staff_user)
    assert Document.all_objects.get(pk=document.pk).ocr_text == ""
