"""Several invoices scanned into one PDF become one document each.

The pages follow the layout of a real client file (four supplier invoices, one per page);
names, numbers and amounts are invented.
"""

from __future__ import annotations

import io
from typing import Any

import pypdfium2 as pdfium
import pytest
from django.urls import reverse
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.extraction import page_split
from document_intake.models import AuditAction, AuditLog, DocType, Document, DocumentStatus
from document_intake.services.extraction import run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import FakeProvider


def invoice_page(number: str, day: str, total: str) -> str:
    return f"""Maple Foods Inc. Invoice
Toronto, ON M1M 1M1
Date Invoice #
2025-09-{day} {number}
Invoice To Ship To
Store 12 Maple Grill Store 12 Maple Grill
P.O. No. Terms Rep Ship Via F.O.B. Project
Due on receipt 2025-09-{day} 1- Product Sales
Item Description Quantity U/M Price Each Amount
Marinate Marinate (Pail) 4 95.00 380.00
Falafel Falafel / Kg 28 8.50 238.00
Sales Tax Summary
Total Tax 0.00
Payments/Credits $0.00
Total
Phone # 905-555-0100 ${total}
GST/HST No. 800000000 Balance Due ${total}
"""


@pytest.fixture(autouse=True)
def _split_by_invoice(settings) -> None:
    """These tests are about keeping an invoice's pages together (SPLIT_BY="invoice");
    every page on its own is tested in test_split_every_page.py."""
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SPLIT_BY": "invoice"}


FOUR = [
    invoice_page("P10321", "15", "829.50"),
    invoice_page("P10265", "08", "1,125.50"),
    invoice_page("P10210", "01", "955.50"),
    invoice_page("P10154", "25", "1,322.50"),
]


# ------------------------------------------------------------------ which pages go together


def test_four_invoices_one_per_page_are_four_documents() -> None:
    assert page_split.page_groups(FOUR) == [[1], [2], [3], [4]]


def test_the_invoice_number_is_read_below_its_label() -> None:
    assert page_split.invoice_number(FOUR[0]) == "P10321"
    assert page_split.invoice_number("Invoice No: INV-20391 Date 2025-01-02") == "INV-20391"
    assert page_split.invoice_number("Thank you") == ""


def test_an_invoice_over_two_pages_stays_one_document() -> None:
    first = """Maple Foods Inc. Invoice
Invoice # P10400
Item Description Qty Price Line Total
Marinate 4 95.00 380.00
Falafel 28 8.50 238.00"""
    second = """Maple Foods Inc. Invoice  Page 2 of 2
Invoice # P10400
Souvlaki 2 16.00 32.00
Total $650.00"""
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_a_page_repeating_the_invoice_number_is_not_a_new_invoice() -> None:
    first = "Invoice # P10500\nItems 100.00\nPage total 100.00"
    second = "Invoice # P10500\nItems 50.00\nTotal 150.00"
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_a_new_invoice_over_two_pages_follows_a_one_page_invoice() -> None:
    first = "Maple Foods Inc. Invoice\nInvoice # P10600\nMarinate 4 95.00 380.00"
    second = "Maple Foods Inc. Invoice\nInvoice # P10600\nTotal $650.00"
    assert page_split.page_groups([FOUR[0], first, second]) == [[1], [2, 3]]


def test_terms_printed_on_the_back_belong_to_the_invoice() -> None:
    terms = "Terms and conditions: this invoice is payable on receipt. Interest 2% a month."
    assert page_split.page_groups([FOUR[0], terms, FOUR[1]]) == [[1, 2], [3]]


def test_a_total_column_heading_is_not_a_total() -> None:
    assert not page_split.has_total("Item Description Qty Price Total\nMarinate 4 95.00 380.00")
    assert page_split.has_total("Balance Due $829.50")
    assert page_split.has_total("Total\n$829.50")


# ------------------------------------------------------------------ end to end


def pdf(pages: list[str]) -> bytes:
    out = io.BytesIO()
    sheet = canvas.Canvas(out, pagesize=letter)
    for text in pages:
        for i, line in enumerate(text.splitlines()):
            sheet.drawString(40, 750 - 16 * i, line)
        sheet.showPage()
    sheet.save()
    return out.getvalue()


def page_count(data: bytes) -> int:
    document = pdfium.PdfDocument(data)
    try:
        return len(document)
    finally:
        document.close()


ANSWER: dict[str, Any] = {
    "vendor_name": "Maple Foods Inc.",
    "invoice_number": "P10321",
    "invoice_date": "2025-09-15",
    "total": "829.50",
    "line_items": [],
}


def upload(user, pages: list[str], doc_type: str = DocType.INVOICE) -> Document:
    return DocumentFactory(
        uploaded_by=user,
        content=pdf(pages),
        doc_type=doc_type,
        original_filename="supplier invoices.pdf",
        company_name="Store 12 Maple Grill",
    )


@pytest.mark.django_db
def test_the_file_is_split_into_one_document_per_invoice(user, django_capture_on_commit_callbacks):
    parent = upload(user, FOUR)
    provider = FakeProvider(dict(ANSWER))
    with django_capture_on_commit_callbacks() as queued:
        assert run_extraction(parent.id, provider) is None
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    assert not parent.results.exists()
    assert provider.requests == []  # nothing was asked of the model for the whole file

    parts = list(Document.objects.filter(split_from=parent).order_by("source_first_page"))
    assert [part.original_filename for part in parts] == [
        f"supplier invoices (page {n}).pdf" for n in (1, 2, 3, 4)
    ]
    assert [(p.source_first_page, p.source_last_page) for p in parts] == [
        (n, n) for n in range(1, 5)
    ]
    for part in parts:
        assert part.status == DocumentStatus.UPLOADED
        assert (part.doc_type, part.company_name, part.uploaded_by) == (
            DocType.INVOICE,
            "Store 12 Maple Grill",
            user,
        )
        with part.file.open("rb") as fp:
            assert page_count(fp.read()) == 1
    assert len(queued) == 1  # the parts are queued once the split is saved

    actions = set(AuditLog.objects.filter(document=parent).values_list("action", flat=True))
    assert AuditAction.SPLIT in actions


@pytest.mark.django_db
def test_each_part_is_read_alone_and_not_split_again(user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    part = Document.objects.get(split_from=parent, source_first_page=1)
    result = run_extraction(part.id, FakeProvider(dict(ANSWER)))
    assert result is not None
    part.refresh_from_db()
    assert part.status == DocumentStatus.NEEDS_REVIEW
    assert "P10321" in result.raw_text
    assert "P10265" not in result.raw_text


@pytest.mark.django_db
def test_one_invoice_over_two_pages_is_read_as_before(user):
    first = "Maple Foods Inc. Invoice\nInvoice # P10400\nMarinate 4 95.00 380.00"
    second = "Invoice  Page 2 of 2\nInvoice # P10400\nTotal $650.00"
    document = upload(user, [first, second])
    assert run_extraction(document.id, FakeProvider(dict(ANSWER))) is not None
    assert not Document.objects.filter(split_from=document).exists()


@pytest.mark.django_db
def test_statements_are_never_split(user):
    document = upload(user, FOUR, doc_type=DocType.BANK_STATEMENT)
    from document_intake.services import splitting

    assert splitting.parts_of(document, DocType.BANK_STATEMENT, "--- Page 1 ---\nx") == []


@pytest.mark.django_db
def test_the_setting_turns_splitting_off(user, settings):
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SPLIT_MULTI_DOCUMENT_PDFS": False}
    document = upload(user, FOUR)
    assert run_extraction(document.id, FakeProvider(dict(ANSWER))) is not None
    assert not Document.objects.filter(split_from=document).exists()


# ------------------------------------------------------------------ the list and review pages


@pytest.mark.django_db
def test_the_list_shows_each_invoice_with_its_date(client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    for part in Document.objects.filter(split_from=parent):
        day = {1: "2025-09-15", 2: "2025-09-08", 3: "2025-09-01", 4: "2025-08-25"}
        run_extraction(
            part.id,
            FakeProvider({**ANSWER, "invoice_date": day[part.source_first_page or 0]}),
        )
    client.force_login(user)
    page = client.get(reverse("document_intake:document-list")).content.decode()
    assert '<th scope="col" class="num">Date</th>' in page
    for day in ("2025-09-15", "2025-09-08", "2025-09-01", "2025-08-25"):
        assert f'<td class="num">{day}</td>' in page
    assert "Page 2 of supplier invoices.pdf" in page
    assert "4 documents found in this file, each listed on its own" in page
    assert '<span class="badge badge--ok">Split complete</span>' in page


@pytest.mark.django_db
def test_a_split_file_reads_splitting_until_every_part_is_read(client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    parts = list(Document.objects.filter(split_from=parent))
    client.force_login(user)
    listing = reverse("document_intake:document-list")
    review = reverse("document_intake:document-review", args=[parent.pk])
    status = reverse("document_intake:review-status", args=[parent.pk])

    def pages():
        return [client.get(url).content.decode() for url in (listing, review)]

    for part in parts[:-1]:
        run_extraction(part.id, FakeProvider(dict(ANSWER)))
    for page in pages():  # one invoice is still waiting
        assert "Splitting</span>" in page
        assert "Split complete" not in page
        assert 'every 4s"' in page  # the page asks again by itself
    assert "HX-Refresh" not in client.get(status, HTTP_HX_REQUEST="true")

    # One that failed is finished too: nothing is being read any more.
    Document.objects.filter(pk=parts[-1].pk).update(status="failed")
    for page in pages():
        assert "Split complete</span>" in page
        assert "Splitting" not in page
        assert "every 4s" not in page
    assert client.get(status, HTTP_HX_REQUEST="true")["HX-Refresh"] == "true"


@pytest.mark.django_db
def test_the_review_pages_link_the_file_and_its_parts(client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    part = Document.objects.get(split_from=parent, source_first_page=3)
    client.force_login(user)
    review = reverse("document_intake:document-review", args=[parent.pk])
    page = client.get(review).content.decode()
    assert "This file holds 4 separate documents" in page
    assert "supplier invoices (page 3).pdf" in page
    page = client.get(reverse("document_intake:document-review", args=[part.pk])).content.decode()
    assert "Page 3 of" in page
    assert review in page


@pytest.mark.django_db
def test_the_api_names_the_file_a_part_came_from(auth_client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    part = Document.objects.get(split_from=parent, source_first_page=2)
    data = auth_client.get(reverse("document_intake_api:document-detail", args=[part.pk])).json()
    assert (data["split_from"], data["source_first_page"], data["source_last_page"]) == (
        str(parent.pk),
        2,
        2,
    )
    assert auth_client.get(reverse("document_intake_api:document-detail", args=[parent.pk])).json()[
        "status"
    ] == ("split")


# ------------------------------------------------------------------ page counts (second file)

# A wholesaler's invoices: some on one page, some on two (items, then the totals block on
# "Page 2 of 2"), and a back-order list after one of them. OCR put every total's label and
# amount on lines of their own, so only the page counts tell the invoices apart.
HEAD = """SALES .IVOICE
Invoice To Ship To Date SO No. Terms
Store 12 Maple Grill 2025/08/25 10100001 7 Days
Invoice Picker Customer
HST No.
10100002
1 BEV1 1.00 12X473ml Mango Nectar 14.99 0.00 14.99 14.99 T
Total Quantity: 1 Beverages
"""
FOOT = """Balance due as on date :
Sub Total :
Grand Total :
CAD 4,101.51
CAD 850.71
CAD 869.29
"""
BACK_ORDER = "BACK ORDER LIST\n1 WTR1 4 3 1 40X500ml Water\nTotal Quantity: 3 Water"


def test_page_counts_split_invoices_when_ocr_parts_totals_from_amounts() -> None:
    one_page = HEAD + FOOT + "Page 1 of 1"
    second_page = FOOT + "Page 2 of 2"
    pages = [one_page, one_page, BACK_ORDER, HEAD, second_page, HEAD, second_page]
    assert page_split.page_groups(pages) == [[1], [2, 3], [4, 5], [6, 7]]


def test_a_back_order_list_with_its_own_page_count_stays_with_the_invoice() -> None:
    one_page = HEAD + FOOT + "Page 1 of 1"
    pages = [one_page, BACK_ORDER + "\nPage 1 of 1", one_page]
    assert page_split.page_groups(pages) == [[1, 2], [3]]


def test_page_counts() -> None:
    assert page_split.page_of("Page 2 of 2") == (2, 2)
    assert page_split.page_of("PAGE 1/3") == (1, 3)
    assert page_split.page_of("Page 4 of 2") is None
    assert page_split.first_page("Page 1 of 2")
    assert page_split.last_page("Page 1 of 1")


def test_a_total_label_on_a_line_with_other_words_still_counts() -> None:
    assert page_split.has_total("Balance due as on date : Grand Total :\nCAD 869.29")


# ------------------------------------------------------------------ split again


@pytest.mark.django_db
def test_split_again_replaces_the_parts(user):
    from document_intake.services import lifecycle

    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    old = set(Document.objects.filter(split_from=parent).values_list("pk", flat=True))
    lifecycle.queue_reprocess(parent, user)
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.UPLOADED
    assert not Document.objects.filter(pk__in=old).exists()  # soft deleted, audited
    assert AuditLog.objects.filter(document_id__in=old, action=AuditAction.DELETE).count() == 4
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    new = Document.objects.filter(split_from=parent)
    assert new.count() == 4
    assert not set(new.values_list("pk", flat=True)) & old


@pytest.mark.django_db
def test_a_file_with_an_approved_part_is_not_split_again(user):
    from document_intake.exceptions import InvalidTransition
    from document_intake.services import lifecycle

    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    Document.objects.filter(split_from=parent, source_first_page=1).update(
        status=DocumentStatus.APPROVED
    )
    with pytest.raises(InvalidTransition, match="cannot be split again"):
        lifecycle.queue_reprocess(parent, user)
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    assert Document.objects.filter(split_from=parent).count() == 4


@pytest.mark.django_db
def test_the_review_page_offers_split_again(client, staff_user):
    parent = upload(staff_user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    client.force_login(staff_user)
    page = client.get(reverse("document_intake:document-review", args=[parent.pk]))
    assert "Split again" in page.content.decode()


def test_the_inspect_command_shows_the_split(tmp_path) -> None:
    from django.core.management import call_command

    path = tmp_path / "invoices.pdf"
    path.write_bytes(pdf(FOUR))
    out = io.StringIO()
    call_command("inspect_split", str(path), stdout=out)
    text = out.getvalue()
    assert "Read from: PDF text layer" in text
    assert "invoice number: P10265" in text
    assert "Result: 4 documents: page 1, page 2, page 3, page 4" in text


def scanned_page(number: str, total: str, label: str = "Invoice #") -> str:
    """How OCR set out such a page: boxes on one row become one line, and a slightly
    lower amount gets a line of its own."""
    return f"""Maple Foods Inc. Invoice
Date {label}
2025-09-15 {number}
Invoice To Ship To
Item Description Quantity U/M Price Each Amount
Marinate Marinate (Pail) 4 95.00 380.00
Sales Tax Summary
Total Tax
0.00
Payments/Credits $0.00
Phone # 905-555-0100 Total
${total}
GST/HST No. 800000000 Balance Due
${total}
"""


def test_a_total_whose_amount_sits_a_little_lower_counts() -> None:
    assert page_split.has_total(scanned_page("P10321", "829.50"))
    assert not page_split.has_total("Item Description Qty Price Total\nMarinate 4 95.00 380.00")


def test_another_invoice_number_starts_a_document_when_ocr_missed_the_totals() -> None:
    # A pen circle over the amounts: OCR read no total on the first two pages.
    blotted = [
        scanned_page(number, "829.50").replace("$829.50", "S8Z9.5O")
        for number in ("P10321", "P10265")
    ]
    assert not page_split.has_total(blotted[0])
    pages = [*blotted, scanned_page("P10210", "955.50"), scanned_page("P10154", "1,322.50")]
    assert page_split.page_groups(pages) == [[1], [2], [3], [4]]


def test_a_pen_line_through_the_label_still_gives_the_number() -> None:
    assert page_split.invoice_number(scanned_page("P10321", "829.50", "/nvoice #")) == "P10321"


def test_a_totals_block_ends_an_invoice_even_without_readable_amounts() -> None:
    # Page 1: the pen crossed the amounts and the invoice number ("/P10321").
    first = scanned_page("/P10321", "829.50", "/nvoice #").replace("$829.50", "S8Z9.5O")
    first = first.replace("Total Tax\n0.00", "Total Tax\nO.OO")
    assert not page_split.has_total(first)
    assert page_split.invoice_number(first) == "P10321"
    pages = [first, scanned_page("P10265", "1,125.50"), scanned_page("P10210", "955.50")]
    assert page_split.page_groups(pages) == [[1], [2], [3]]
    no_number = first.replace("/P10321", "")
    assert page_split.page_groups([no_number, *pages[1:]]) == [[1], [2], [3]]


def test_an_items_page_without_a_totals_block_does_not_end_the_invoice() -> None:
    assert not page_split.ends_document(HEAD)  # "Total Quantity" is not a totals block


# A meat supplier's invoices, one per page, each with a pen circle over the invoice number
# and the total. Tesseract read the printed labels but not, on most pages, the number or
# the amount: the header block alone must tell the invoices apart.
def header_page(number: str, total: str) -> str:
    return f"""INVOICE
NORTHFIELD MEATS LTD.
BILL TO INVOICE # {number}
Cedar Grill INVOICE DATE 31/08/2025
QTY DESCRIPTION UNIT PRICE AMOUNT
100 4 Boxes Chicken 10.70 1,070.00
TOTAL {total}
TERMS & CONDITIONS
Payment is due on delivery.
"""


def test_a_header_block_starts_an_invoice_when_number_and_total_are_not_read() -> None:
    blotted = header_page("", "")  # neither the number nor the amount read
    assert not page_split.has_total(blotted)
    assert page_split.invoice_number(blotted) == ""
    assert page_split.header_block(blotted)
    pages = [
        header_page("", "$1,070.00"),
        header_page("19185", ""),
        header_page("19144", ""),
        blotted,
        blotted,
        blotted,
        header_page("19028", "$535.00"),
    ]
    assert page_split.page_groups(pages) == [[n] for n in range(1, 8)]


def test_a_header_block_repeating_the_number_is_the_same_invoice() -> None:
    first = header_page("19185", "")
    second = header_page("19185", "$802.50")
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_a_later_page_with_the_header_is_the_same_invoice() -> None:
    first = header_page("", "")
    second = header_page("", "$802.50") + "Page 2 of 2"
    assert not page_split.header_block(second)
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_terms_on_the_back_are_not_a_header_block() -> None:
    terms = "Terms: this invoice is payable on receipt. Invoice date is the date of delivery."
    assert not page_split.header_block(terms)
    pages = [header_page("19185", "$802.50"), terms, header_page("19144", "$535.00")]
    assert page_split.page_groups(pages) == [[1, 2], [3]]


def test_the_ocr_resolution_comes_from_the_environment(monkeypatch) -> None:
    import importlib

    from config.settings import base

    monkeypatch.setenv("INTAKE_OCR_DPI", "200")
    try:
        assert importlib.reload(base).DOCUMENT_INTAKE["OCR_DPI"] == 200
    finally:
        monkeypatch.delenv("INTAKE_OCR_DPI")
        importlib.reload(base)


# A cash-and-carry's invoices, as a client scanned them: one invoice's first page ("Page 1
# of 2") came last in the file and its second page ("Page 2 of 2", with the totals) second.
def wholesale_page(number: str, page: int, of: int, total: str = "") -> str:
    totals = f"SubTotal: {total}\nTotal: {total}" if total else ""
    return f"""Page {page} of {of}
BAYVIEW CASH & CARRY INVOICE#
{number}
SHIP TO: BILL TO: DATE
Cedar Grill 12 Lake Rd 08/21/2025
QTY Code Product Description UOM Price Extension Tax
{"5.00 OIL087 Vegetable Oil Box [16 Lt] $34.99 $174.95 $0.00" if page == 1 else ""}
{totals}
"""


SCANNED_APART = [
    wholesale_page("93495506", 1, 1, "$1,056.35"),
    wholesale_page("93446042", 2, 2, "$1,274.40"),
    wholesale_page("93422784", 1, 2),
    wholesale_page("93422784", 2, 2, "$1,332.42"),
    wholesale_page("93406763", 1, 1, "$152.49"),
    wholesale_page("93471585", 1, 2),
    wholesale_page("93471585", 2, 2, "$1,390.27"),
    wholesale_page("93446042", 1, 2),
]


def test_an_invoice_scanned_apart_is_put_together_in_its_own_order() -> None:
    assert page_split.page_groups(SCANNED_APART) == [[1], [3, 4], [5], [6, 7], [8, 2]]


def test_a_later_page_of_another_invoice_does_not_join_the_one_before() -> None:
    pages = [SCANNED_APART[0], SCANNED_APART[1]]  # its first page is not in the file
    assert page_split.page_groups(pages) == [[1], [2]]


def test_one_misread_character_is_still_the_same_invoice() -> None:
    first = wholesale_page("93422784", 1, 2)
    second = wholesale_page("93422764", 2, 2, "$1,332.42")  # OCR: 8 read as 6
    assert page_split.page_groups([first, second]) == [[1, 2]]
    assert page_split.nearly_same("18876", "1887")
    assert not page_split.nearly_same("93495506", "93446042")


def test_pages_apart_are_not_joined_when_their_counts_do_not_fit() -> None:
    # The same number on two "Page 2 of 2" pages: not one invoice's first and second page.
    pages = [
        wholesale_page("93446042", 1, 2),
        wholesale_page("93446042", 2, 2, "$1,274.40"),
        wholesale_page("93495506", 1, 1, "$1,056.35"),
        wholesale_page("93446042", 2, 2, "$1,274.40"),
    ]
    assert page_split.page_groups(pages) == [[1, 2], [3], [4]]


def test_pages_not_in_a_row_are_labelled_one_by_one() -> None:
    assert page_split.pages_label([8, 2]) == "pages 8, 2"
    assert page_split.pages_label([3, 4]) == "pages 3-4"


@pytest.mark.django_db
def test_the_part_of_pages_scanned_apart_holds_them_in_order(user):
    parent = upload(user, SCANNED_APART)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    parts = Document.objects.filter(split_from=parent)
    assert parts.count() == 5
    part = parts.get(source_first_page=8)
    assert part.source_page_numbers == [8, 2]
    assert part.source_pages == "pages 8, 2"
    assert part.original_filename == "supplier invoices (pages 8, 2).pdf"
    with part.file.open("rb") as fp:
        data = fp.read()
    assert page_count(data) == 2
    from document_intake.extraction import sources

    text = sources.read_pdf_text(io.BytesIO(data)).text
    assert text.index("Page 1 of 2") < text.index("Page 2 of 2")


# A food distributor's invoices: three or four pages each, every page with the full header,
# "PAGE 1" only in a box, and "CONTINUED" at the foot of every page but the last, which has
# the order total instead. The number is printed "INVOICE 06344713" and, on some pages, is
# hidden under a black mark.
def distributor_page(number: str, page: int, last: bool, total: str = "3279.72") -> str:
    head = f"INVOICE {number}" if number else "INVOIC"
    foot = f"ORDER TOTAL\nTOTAL COMMANDE $ {total}" if last else "ORDER TOTAL\nCONTINUED"
    return f"""{head}
NORTHWAY FOODS 7055 KENNEDY ROAD
CUSTOMER PURCHASE ORDER NO. TERMS MEMO CODE INVOICE DATE PAGE
NET 01 001 1000136048 KLD 2025 09 23 {page}
SOLD TO: 1921770 ONTARIO INC SHIP TO: CEDAR GRILL
INVOICE ATTENTION NOTE:
ITEM NO. QTY DESCRIPTION PRICE EXTENSION
7333647 1 1 CHEESE FETA HARD 32.01 32.01
Total 32.01
7301359 3 3 CONTAINER 8X8 36.00 108.00
PICK CHECK ROUTE STOP
2469 12
{foot}
"""


def distributor_file() -> list[str]:
    pages = []
    for number, count in (("06344713", 3), ("06338175", 3), ("6331004", 3), ("6324764", 4)):
        for page in range(1, count + 1):
            pages.append(distributor_page(number, page, last=page == count))
    pages[1] = pages[1].replace("06344713", "106344713")  # OCR: one character more
    pages[4] = distributor_page("", 2, last=False)  # number under a black mark
    return pages


def test_continued_at_the_foot_keeps_the_next_page_in_the_invoice() -> None:
    pages = distributor_file()
    assert page_split.continues_on_next(pages[0])
    assert not page_split.later_page(pages[0])
    assert page_split.page_groups(pages) == [[1, 2, 3], [4, 5, 6], [7, 8, 9], [10, 11, 12, 13]]


def test_continued_without_any_invoice_number_still_groups_the_pages() -> None:
    pages = [distributor_page("", n % 3 + 1, last=n % 3 == 2) for n in range(6)]
    assert page_split.page_groups(pages) == [[1, 2, 3], [4, 5, 6]]


def test_continued_at_the_top_is_a_later_page() -> None:
    first = "Northway Foods Invoice\nInvoice # P20001\nItem 10.00\nItem 12.00\nItem 13.00"
    second = "Invoice P20001 - continued\nItem 14.00\nItem 15.00\nItem 16.00\nTotal $49.00"
    assert page_split.later_page(second)
    assert not page_split.continues_on_next(second)
    assert page_split.page_groups([first, second, FOUR[0]]) == [[1, 2], [3]]


def test_the_number_after_a_bare_invoice_label() -> None:
    assert page_split.invoice_number("INVOICE 06344713\nNORTHWAY FOODS") == "06344713"
    assert page_split.invoice_number("INVOICE: 6331004") == "6331004"
    assert page_split.invoice_number("INVOICE\n06344713\nNORTHWAY FOODS") == "06344713"
    assert page_split.invoice_number("Invoice No.\n93495506") == "93495506"
    assert page_split.invoice_number("Invoice Number: INV-20391") == "INV-20391"
    # Not a number: a word after the label, or an address or phone under it.
    assert page_split.invoice_number("Invoice To Ship To\nStore 12 10100001") == ""
    assert page_split.invoice_number("INVOICE\nTel 647-719-7005") == ""


def test_one_character_more_is_the_same_number_a_changed_one_is_not() -> None:
    assert page_split.same_number("06344713", "106344713")
    assert not page_split.same_number("19218", "19219")
    sequential = [header_page("19218", "$535.00"), header_page("19219", "$545.00")]
    assert page_split.page_groups(sequential) == [[1], [2]]
