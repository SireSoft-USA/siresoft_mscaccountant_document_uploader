"""Scans longer than the model takes at once: split first, else read the first pages.

The model gets at most MAX_VISION_PAGES page images, and no more than its context window
holds. OCR reads every page, so a file of several invoices is still split into one
document per invoice. A single document that is still too long is read from its first
pages, and the pages left out are reported to be uploaded separately. Names and amounts
are invented.
"""

from __future__ import annotations

import io
from typing import Any

import httpx
import pytest
from django.urls import reverse
from PIL import Image

from document_intake.exceptions import ContextTooSmall, DocumentTooLarge
from document_intake.extraction import sources
from document_intake.models import DocType, Document, DocumentStatus
from document_intake.providers.base import ModelRequest, ModelResponse
from document_intake.providers.ollama import OllamaProvider
from document_intake.services import extraction
from document_intake.services.extraction import pages_that_fit, run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import FakeProvider

ANSWER: dict[str, Any] = {
    "vendor_name": "Maple Foods Inc.",
    "invoice_number": "P10400",
    "invoice_date": "2025-09-15",
    "total": "650.00",
    "line_items": [],
}


@pytest.fixture(autouse=True)
def _split_by_invoice(settings) -> None:
    """One long invoice: its pages stay together (SPLIT_BY="invoice")."""
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SPLIT_BY": "invoice"}


def scan(pages: int) -> bytes:
    """An image-only PDF (no text layer), like a scanner produces."""
    images = [Image.new("RGB", (300, 400), "white") for _ in range(pages)]
    out = io.BytesIO()
    images[0].save(out, format="PDF", save_all=True, append_images=images[1:])
    return out.getvalue()


def ocr_reads(monkeypatch, pages: list[str]) -> None:
    """OCR (not run in the tests) reads these pages."""
    monkeypatch.setattr(sources, "ocr_pdf_text", lambda data: sources.joined_pages(pages))


@pytest.fixture
def vision_pages(settings):
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "MAX_VISION_PAGES": 4}


def invoice(number: str, total: str) -> str:
    return f"Maple Foods Inc. Invoice\nInvoice # {number}\nMarinate 4 95.00\nBalance Due ${total}"


def one_long_invoice(pages: int) -> list[str]:
    return [
        f"Maple Foods Inc. Invoice  Page {n} of {pages}\nInvoice # P10400\nItem {n} 10.00"
        for n in range(1, pages + 1)
    ]


def upload(user, pages: int, doc_type: str = DocType.INVOICE) -> Document:
    return DocumentFactory(
        uploaded_by=user,
        content=scan(pages),
        doc_type=doc_type,
        original_filename="long scan.pdf",
    )


class SmallContext(FakeProvider):
    """A model whose context window holds ``fits`` page images: more are refused the way
    Ollama refuses them."""

    def __init__(self, fits: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.fits = fits

    def complete_json(self, request: ModelRequest) -> ModelResponse:
        if len(request.images) > self.fits:
            self.requests.append(request)
            requested = 1000 * len(request.images)
            raise ContextTooSmall(
                "too large", requested=requested, available=int(1000 * self.fits / 0.75) + 1
            )
        return super().complete_json(request)


# ------------------------------------------------------------------ several invoices


@pytest.mark.django_db
def test_a_scan_longer_than_the_limit_is_split_into_its_invoices(user, vision_pages, monkeypatch):
    numbers = [f"P10{n:03d}" for n in range(1, 7)]
    ocr_reads(monkeypatch, [invoice(number, "100.00") for number in numbers])
    parent = upload(user, 6)
    provider = FakeProvider(dict(ANSWER))

    assert run_extraction(parent.id, provider) is None

    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    assert provider.requests == []
    assert Document.objects.filter(split_from=parent).count() == 6


# ------------------------------------------------------------------ one long document


@pytest.mark.django_db
def test_one_long_invoice_is_read_from_its_first_pages(user, vision_pages, monkeypatch):
    ocr_reads(monkeypatch, one_long_invoice(6))
    document = upload(user, 6)
    provider = FakeProvider(dict(ANSWER))

    result = run_extraction(document.id, provider)

    assert result is not None
    document.refresh_from_db()
    assert document.status == DocumentStatus.NEEDS_REVIEW
    assert document.page_count == 6
    assert len(provider.requests[-1].images) == 4
    assert result.structured_data["pages_not_read"] == {"first": 5, "last": 6, "read": 4}
    # The answer is checked against the pages the model saw.
    assert "Item 4 " in result.raw_text
    assert "Item 5 " not in result.raw_text
    issue = result.issues.get(rule_code="pages_not_read")
    assert issue.severity == "warning"
    assert issue.message.startswith("Pages 5-6 of this scan were not read")
    assert "Upload those pages separately" in issue.message


@pytest.mark.django_db
def test_a_scan_within_the_limit_is_read_whole(user, vision_pages, monkeypatch):
    ocr_reads(monkeypatch, one_long_invoice(4))
    document = upload(user, 4)
    provider = FakeProvider(dict(ANSWER))
    result = run_extraction(document.id, provider)
    assert result is not None
    assert len(provider.requests[-1].images) == 4
    assert "pages_not_read" not in result.structured_data
    assert not result.issues.filter(rule_code="pages_not_read").exists()


@pytest.mark.django_db
def test_pages_the_context_window_cannot_hold_are_left_out(user, monkeypatch):
    ocr_reads(monkeypatch, one_long_invoice(6))
    document = upload(user, 6)
    provider = SmallContext(3, data=dict(ANSWER))

    result = run_extraction(document.id, provider)

    assert result is not None
    assert [len(request.images) for request in provider.requests] == [6, 3]
    assert result.structured_data["pages_not_read"] == {"first": 4, "last": 6, "read": 3}


@pytest.mark.django_db
def test_auto_detect_sends_only_what_fits_and_extraction_follows(user, monkeypatch):
    ocr_reads(monkeypatch, one_long_invoice(6))
    document = upload(user, 6, doc_type=DocType.AUTO)
    provider = SmallContext(2, data=dict(ANSWER), doc_type="invoice")

    result = run_extraction(document.id, provider)

    assert result is not None
    # Classified on 2 pages after one refusal; extraction then sends the same 2 pages.
    assert [len(request.images) for request in provider.requests] == [6, 2, 2]
    assert result.structured_data["pages_not_read"]["first"] == 3


@pytest.mark.django_db
def test_one_page_that_does_not_fit_still_fails(user, monkeypatch):
    ocr_reads(monkeypatch, one_long_invoice(2))
    document = upload(user, 2)
    with pytest.raises(ContextTooSmall):
        run_extraction(document.id, SmallContext(0, data=dict(ANSWER)))


@pytest.mark.django_db
def test_a_long_scanned_statement_still_needs_every_page(user, vision_pages, monkeypatch):
    ocr_reads(monkeypatch, [f"Sample Bank statement page {n}" for n in range(1, 7)])
    document = upload(user, 6, doc_type=DocType.BANK_STATEMENT)
    with pytest.raises(DocumentTooLarge, match="has 6 pages; vision extraction is limited to 4"):
        run_extraction(document.id, FakeProvider())


@pytest.mark.django_db
def test_the_review_page_highlights_the_pages_to_upload(
    client, staff_user, vision_pages, monkeypatch
):
    ocr_reads(monkeypatch, one_long_invoice(6))
    document = upload(staff_user, 6)
    run_extraction(document.id, FakeProvider(dict(ANSWER)))
    client.force_login(staff_user)
    page = client.get(reverse("document_intake:document-review", args=[document.pk]))
    html = page.content.decode()
    assert "notice--warn" in html
    assert "Pages 5-6" in html
    assert "Upload those pages separately" in html


# ------------------------------------------------------------------ parts


def test_pages_that_fit_counts_with_room_for_the_answer() -> None:
    # Seen on the server: 16 pages came to 17444 tokens in a 12288 window.
    assert pages_that_fit(16, 17444, 12288) == 8
    assert pages_that_fit(1, 5000, 4096) == 0
    assert pages_that_fit(0, 100, 4096) == 0


def test_first_pages_keeps_the_ocr_of_those_pages() -> None:
    prepared = extraction.PreparedInput(
        extraction.ExtractionMethod.VISION_OCR,
        3,
        images=(b"1", b"2", b"3"),
        ocr_text=sources.joined_pages(["one", "two", "three"]),
    )
    assert prepared.pages_not_read is None
    first = prepared.first_pages(2)
    assert first.images == (b"1", b"2")
    assert first.ocr_text == sources.joined_pages(["one", "two"])
    assert first.pages_not_read == (3, 3)


def test_render_pdf_pages_can_render_the_first_pages_only(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "MAX_VISION_PAGES": 1}
    assert len(sources.render_pdf_pages(scan(3), first=2)) == 2
    with pytest.raises(DocumentTooLarge):
        sources.render_pdf_pages(scan(3))


def test_ocr_reads_pages_past_the_vision_limit(settings, monkeypatch) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "MAX_VISION_PAGES": 1,
        "OCR_ENABLED": True,
        "OCR_ENGINE": "tesseract",
    }
    monkeypatch.setattr(sources, "each_page", lambda read, pngs: [f"page {len(list(pngs))}"])
    assert "page 3" in sources.ocr_pdf_text(scan(3))


def test_ollama_says_when_the_images_do_not_fit_its_context() -> None:
    error = (
        "request (17444 tokens) exceeds the available context size (12288 tokens), "
        "try increasing it"
    )
    client = httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"error": error})),
    )
    request = ModelRequest(system="s", user="u", schema={"type": "object"}, vision=True)
    with pytest.raises(ContextTooSmall, match=r"HTTP 400\): request \(17444 tokens\)") as info:
        OllamaProvider(client=client).complete_json(request)
    assert (info.value.requested, info.value.available) == (17444, 12288)
