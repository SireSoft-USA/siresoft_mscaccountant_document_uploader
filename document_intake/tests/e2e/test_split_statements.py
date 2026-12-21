"""Several bank or card statements in one PDF become one document per statement.

A new statement starts only where the bank, the account number or the statement period
changes; the cases where a statement must stay whole are tested as carefully as the
splits. Banks, names, numbers and amounts are invented.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.extraction import sources
from document_intake.extraction import statement_split as ss
from document_intake.models import DocType, Document, DocumentStatus
from document_intake.services import splitting
from document_intake.services.extraction import run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import FakeProvider


def bank_page(
    bank: str = "Lakeshore Bank",
    account: str = "0123-4567-8901",
    period: str = "Jun 1 - Jun 30, 2025",
    page: str = "Page 1 of 1",
    rows: str = "06-02-2025 Coffee 4.50 995.50",
) -> str:
    return f"""{bank}
Chequing Account Statement {page}
Account Number: {account}
Statement Period: {period}
Opening Balance $1,000.00
Date Description Withdrawals Deposits Balance
{rows}
Closing Balance $995.50"""


def card_page(card: str = "4520 11XX XXXX 1234", page: str = "Page 1 of 2") -> str:
    return f"""Harbour Bank Visa
Statement Date: Jul 3, 2025 {page}
Account Number: {card}
Previous Balance $500.00
Minimum Payment Due $10.00
Trans date Description Amount
Jun 4 Grocery Mart 52.10"""


ROWS_ONLY = """06-15-2025 Fuel Station 60.00 875.50
06-16-2025 Payroll Deposit 2,000.00 2,875.50
06-17-2025 Hydro Bill 120.00 2,755.50"""


def groups(pages: list[str], **kwargs: Any) -> list[list[int]]:
    return ss.statement_groups(pages, **kwargs)


# ------------------------------------------------------------------ what a page says


def test_a_page_header_gives_bank_account_and_period() -> None:
    page = ss.identity(bank_page())
    assert page.bank == "lakeshore bank"
    assert page.account == "8901"
    assert page.period == "06-30-2025"
    assert page.page_of == (1, 1)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Statement Period 1 Jul 2018 - 30 Dec 2018", "30-12-2018"),
        ("Statement Period 1Jul 2018 - 30 Dec 2018", "30-12-2018"),
        ("Period: 2025-06-01 to 2025-06-30", "2025-06-30"),
        ("From June 1, 2025 through June 30, 2025", "06-30-2025"),
        ("Statement date: Jul 3, 2025", "07-3-2025"),
        ("Thank you for banking with us", None),
    ],
)
def test_the_period_end_in_the_ways_it_is_printed(text: str, key: str | None) -> None:
    assert ss.period_end(text) == key


@pytest.mark.parametrize(
    ("line", "bank"),
    [
        ("Division of Lakeshore Bank", "lakeshore bank"),
        ("Royal Bank of Canada", "rbc"),
        ("TD Canada Trust", "td"),
        ("Bank of Nova Scotia", "scotiabank"),
        ("Harbour Bank of Avalon", "harbour bank"),
        ("Transfer to another bank", None),
        ("Payment Harbour Bank Visa 120.00", None),  # a transaction row, not the header
    ],
)
def test_the_bank_name(line: str, bank: str | None) -> None:
    assert ss.bank_name([line]) == bank


# ------------------------------------------------------------------ split


def test_two_banks_are_two_statements() -> None:
    assert groups([bank_page(), bank_page(bank="Harbour Bank", account="9999-1111")]) == [
        [1],
        [2],
    ]


def test_one_bank_two_accounts_as_two_statements_are_split() -> None:
    first = bank_page(page="Page 1 of 2")
    second = bank_page(page="Page 2 of 2", rows=ROWS_ONLY)
    other = bank_page(account="0123-4567-5555", page="Page 1 of 1")
    assert groups([first, second, other]) == [[1, 2], [3]]


def test_the_same_account_over_three_months_is_three_statements() -> None:
    pages = [
        bank_page(period="Apr 1 - Apr 30, 2025"),
        bank_page(period="May 1 - May 31, 2025"),
        bank_page(period="Jun 1 - Jun 30, 2025"),
    ]
    assert groups(pages) == [[1], [2], [3]]


def test_a_bank_statement_then_a_card_statement_of_another_bank() -> None:
    assert groups([bank_page(), card_page()]) == [[1], [2]]


def test_interleaved_statements_get_their_own_pages_back() -> None:
    a1 = bank_page(page="Page 1 of 2")
    b1 = bank_page(bank="Harbour Bank", account="7777-2222", page="Page 1 of 1")
    a2 = bank_page(page="Page 2 of 2", rows=ROWS_ONLY)
    assert groups([a1, b1, a2]) == [[1, 3], [2]]


def test_pages_scanned_in_reverse_are_put_in_printed_order() -> None:
    a2 = bank_page(page="Page 2 of 2", rows=ROWS_ONLY)
    a1 = bank_page(page="Page 1 of 2")
    b1 = bank_page(bank="Harbour Bank", account="7777-2222")
    assert groups([a2, a1, b1]) == [[2, 1], [3]]


# ------------------------------------------------------------------ never split


def test_a_card_statement_with_supplementary_cards_stays_whole() -> None:
    main = card_page(card="4520 11XX XXXX 1234", page="Page 1 of 2")
    second_card = card_page(card="4520 11XX XXXX 9876", page="Page 2 of 2")
    assert groups([main, second_card], card=True) == [[1, 2]]
    # Even when the second card's page says "page 1": one account, one balance.
    second_card = card_page(card="4520 11XX XXXX 9876", page="Page 1 of 1")
    assert groups([main, second_card], card=True) == [[1, 2]]


def test_one_bank_statement_listing_several_accounts_stays_whole() -> None:
    chequing = bank_page(page="Page 1 of 2")
    savings = bank_page(account="0123-4567-5555", page="Page 2 of 2", rows=ROWS_ONLY)
    assert groups([chequing, savings]) == [[1, 2]]


@pytest.mark.parametrize(
    "page",
    [
        ROWS_ONLY,  # transactions only
        "Balance forward $995.50\n" + ROWS_ONLY,
        "Rewards summary\nPoints earned 1,250\nPoints redeemed 0",
        "Terms and conditions\nInterest is charged on the daily balance.",
        "This page intentionally left blank",
        "",
    ],
)
def test_pages_that_name_no_statement_stay_with_the_one_before(page: str) -> None:
    assert groups([bank_page(page="Page 1 of 3"), page, bank_page(page="Page 3 of 3")]) == [
        [1, 2, 3]
    ]


def test_a_statement_without_page_numbers_stays_whole() -> None:
    first = bank_page(page="")
    second = bank_page(page="", rows=ROWS_ONLY)
    assert groups([first, second]) == [[1, 2]]


def test_on_a_scan_one_changed_value_is_not_enough() -> None:
    first = bank_page(page="Page 1 of 2")
    misread = bank_page(account="0123-4567-8907", page="Page 2 of 2")  # OCR: 1 as 7
    assert groups([first, misread], scanned=True) == [[1, 2]]
    other_month = bank_page(period="Jul 1 - Jul 31, 2025", page="Page 2 of 2")
    assert groups([first, other_month], scanned=True) == [[1, 2]]


def test_on_a_scan_two_signs_split() -> None:
    first = bank_page(page="Page 1 of 1")
    other_bank = bank_page(bank="Harbour Bank", account="7777-2222", page="Page 1 of 1")
    assert groups([first, other_bank], scanned=True) == [[1], [2]]
    next_month = bank_page(period="Jul 1 - Jul 31, 2025", page="Page 1 of 1")
    assert groups([first, next_month], scanned=True) == [[1], [2]]


# ------------------------------------------------------------------ in the pipeline


def text_pdf(pages: list[str]) -> bytes:
    out = io.BytesIO()
    sheet = canvas.Canvas(out, pagesize=letter)
    for text in pages:
        for i, line in enumerate(text.splitlines()):
            sheet.drawString(40, 750 - 16 * i, line)
        sheet.showPage()
    sheet.save()
    return out.getvalue()


@pytest.mark.django_db
def test_a_pdf_of_two_bank_statements_becomes_two_documents(user) -> None:
    pages = [bank_page(), bank_page(bank="Harbour Bank", account="9999-1111")]
    parent = DocumentFactory(
        uploaded_by=user,
        content=text_pdf(pages),
        doc_type=DocType.BANK_STATEMENT,
        original_filename="two statements.pdf",
    )

    assert run_extraction(parent.id, FakeProvider()) is None

    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    parts = Document.objects.filter(split_from=parent).order_by("source_first_page")
    assert [part.source_page_numbers for part in parts] == [[1], [2]]
    assert all(part.doc_type == DocType.BANK_STATEMENT for part in parts)


@pytest.mark.django_db
def test_statements_are_not_split_when_turned_off(user, settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SPLIT_STATEMENTS": False}
    pages = [bank_page(), bank_page(bank="Harbour Bank", account="9999-1111")]
    document = DocumentFactory(
        uploaded_by=user, content=text_pdf(pages), doc_type=DocType.BANK_STATEMENT
    )
    assert splitting.parts_of(document, DocType.BANK_STATEMENT, "") == []
    text = sources.joined_pages(pages)
    assert splitting.parts_of(document, DocType.BANK_STATEMENT, text) == []


@pytest.mark.django_db
def test_a_part_is_never_split_again(user) -> None:
    parent = DocumentFactory(uploaded_by=user)
    part = DocumentFactory(uploaded_by=user, split_from=parent)
    text = sources.joined_pages([bank_page(), bank_page(bank="Harbour Bank")])
    assert splitting.parts_of(part, DocType.BANK_STATEMENT, text) == []


# ------------------------------------------------------------------ hidden OCR text


def fake_page(fonts: list[str], image_share: float = 0.0, content: bytes = b"") -> SimpleNamespace:
    width, height = 600.0, 800.0
    side = (image_share**0.5) if image_share else 0
    images = (
        [{"x0": 0, "top": 0, "x1": width * side, "bottom": height * side}] if image_share else []
    )
    stream = SimpleNamespace(get_data=lambda: content)
    return SimpleNamespace(
        chars=[{"fontname": font, "text": "a"} for font in fonts],
        images=images,
        width=width,
        height=height,
        page_obj=SimpleNamespace(contents=[stream]),
    )


def test_tesseract_glyphless_text_is_a_hidden_layer() -> None:
    assert sources.hidden_text_layer(fake_page(["AAAAAA+GlyphLessFont"], image_share=1.0))
    assert sources.hidden_text_layer(fake_page(["GlyphLessFont"]))


def test_invisible_text_over_a_full_page_image_is_a_hidden_layer() -> None:
    page = fake_page(["Arial"], image_share=1.0, content=b"BT 3 Tr /F1 9 Tf (x) Tj ET")
    assert sources.hidden_text_layer(page)


def test_visible_text_over_a_background_picture_is_real_text() -> None:
    page = fake_page(["Arial"], image_share=1.0, content=b"BT 0 Tr /F1 9 Tf (x) Tj ET")
    assert not sources.hidden_text_layer(page)
    small_logo = fake_page(["Arial"], image_share=0.05, content=b"BT 3 Tr ET")
    assert not sources.hidden_text_layer(small_logo)
    assert not sources.hidden_text_layer(fake_page([]))


def test_a_scan_with_hidden_text_is_read_as_a_scan(settings) -> None:
    pdf = sources.PdfText(2, ("x" * 200, "y" * 200), hidden_pages=(True, True))
    assert not pdf.has_text_layer()
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "IGNORE_HIDDEN_TEXT_LAYER": False}
    assert pdf.has_text_layer()


def test_a_digital_pdf_keeps_its_text(settings) -> None:
    data = text_pdf([bank_page()])
    pdf = sources.read_pdf_text(io.BytesIO(data))
    assert pdf.hidden_pages == (False,)
    assert pdf.has_text_layer()


def test_a_later_page_naming_the_bank_in_a_notice_is_not_a_new_statement() -> None:
    # Seen on a real card statement: page 1 "Harbour Bank of Avalon", page 7 a notice
    # "please call Harbour Financial" and page 9 the card's full name.
    first = card_page(page="Page 1 of 3")
    notice = "Page 2 of 3\nQuestions - please call Lakeshore Bank at the number below"
    short_name = "Page 3 of 3\nAMEX\nInterest rates"
    assert groups([first, notice, short_name], card=True) == [[1, 2, 3]]


def test_one_bank_under_two_names_is_one_bank() -> None:
    assert ss.bank_name(["Amex Bank of Canada"]) == ss.bank_name(["American Express"])


# --------------------------------------------- two card statements from different banks

MAPLE_FIRST = """Maple Rewards Visa Card
Previous balance $400.00
Account number
4500 XXXX XXXX 7104
Statement Date
January 27, 2025
January statement period
December 28, 2024 to January 27, 2025
Total balance $380.00
Please turn over - Transactions begin on page 2 Page 1 of 2"""

MAPLE_SECOND = """Page 2 of 2
Transactions from December 28, 2024 to January 27, 2025
Prepared for: A CLIENT Account number: 4500 XXXX
XXXX 7104
Jan 14 Jan 16 PAYMENT THANK YOU 400.00
Jan 15 Jan 16 Coffee House 4.50"""

CEDAR_FIRST = """TOTAL CREDITS xxxx-xxxx-xxxx-6915 $ -50.00
Statement
Account Name: A COMPANY Card Number: xxxx-xxxx-xxxx-6915
Statement Date (MM/DD/YYYY): 01/03/2026 Currency: CANADIAN DOLLAR
Previous Balance: $ 50.00
Card Number xxxx-xxxx-xxxx-3664 A HOLDER
12/04 12/08 Grocery Mart $ 14.98
Page 1 of 2"""

CEDAR_LAST = """CUSTOMER SERVICE:
Cedar Card Services
Telephone Inquiries: 1-800-000-0000
Page 2 of 2"""


def test_masked_numbers_and_foot_page_numbers_are_read() -> None:
    assert ss.identity(MAPLE_FIRST) == ss.PageIdentity(None, "7104", "01-27-2025", (1, 2))
    assert ss.identity(MAPLE_SECOND).account == "7104"  # cut over two lines
    cedar = ss.identity(CEDAR_FIRST)
    assert (cedar.account, cedar.period, cedar.page_of) == ("6915", "01-03-2026", (1, 2))


def test_two_card_statements_without_bank_names_split_on_the_period() -> None:
    pages = [MAPLE_FIRST, MAPLE_SECOND, CEDAR_FIRST, CEDAR_LAST]
    assert groups(pages, card=True) == [[1, 2], [3, 4]]
    assert groups(pages, card=True, scanned=True) == [[1, 2], [3, 4]]


@pytest.mark.parametrize(
    ("text", "last4"),
    [
        ("Account number: 4500 XXXX XXXX 7104", "7104"),
        ("Card Number: xxxx-xxxx-xxxx-6915", "6915"),
        ("Account Number 06 3167 10781391", "1391"),
        ("Account Number: 5111-1111-1111-1111", "1111"),
        ("Account number: 4500 XXXX\nXXXX 7104", "7104"),
        ("Account number: 4500 XXXX XXXX XXXX", None),  # ends masked: not known
        ("Account number: see below", None),
    ],
)
def test_account_last_four(text, last4) -> None:
    assert ss.identity(text).account == last4


OAK_BUSINESS_FIRST = """Page 1 of 3
Your branch address:
1 MAIN ST
Business Banking
A COMPANY INC.
Business Banking statement
For the period ending January 31, 2023
Summary of account
Dec 31 Opening balance -100.00"""

OAK_BUSINESS_LATER = """Page 2 of 3
Business Banking statement
A COMPANY INC. Business Banking
For the period ending January 31, 2023
Cheque #316 620.01"""


def test_period_ending_is_read_and_splits_a_bank_statement_after_cards() -> None:
    assert ss.identity(OAK_BUSINESS_FIRST).period == "01-31-2023"
    pages = [
        MAPLE_FIRST,
        MAPLE_SECOND,
        CEDAR_FIRST,
        CEDAR_LAST,
        OAK_BUSINESS_FIRST,
        OAK_BUSINESS_LATER,
        "Page 3 of 3\nCheque #317 282.50",
    ]
    for card in (False, True):
        assert groups(pages, card=card) == [[1, 2], [3, 4], [5, 6, 7]]


# ------------------------------------------- printed page numbers starting again at 1


def plain_page(page: str, words: str = "Date Description Amount") -> str:
    """A page whose bank, account and period are printed in a form not read here."""
    return f"{words}\nJan 03 Deposit 100.00 1,100.00\n{page}"


def test_page_numbers_starting_again_split_unread_statements() -> None:
    pages = [
        plain_page("Page 1 of 2", "Opening balance 1,000.00"),
        plain_page("Page 2 of 2"),
        plain_page("Page 1 of 3", "Previous balance 50.00"),
        plain_page("Page 2 of 3"),
        plain_page("Page 3 of 3"),
        plain_page("Page 1 of 1", "Business Banking statement"),
    ]
    assert groups(pages) == [[1, 2], [3, 4, 5], [6]]
    assert groups(pages, card=True, scanned=True) == [[1, 2], [3, 4, 5], [6]]
    assert ss.restarted_pages(pages) == [3, 6]


def test_a_section_numbered_from_one_without_statement_words_stays() -> None:
    # Cheque images after the statement, numbered on their own.
    cheques = "ISN: 4315474208\nCheque #316 620.01"
    pages = [
        plain_page("Page 1 of 2", "Opening balance 1,000.00"),
        plain_page("Page 2 of 2"),
        f"{cheques}\nPage 1 of 2",
        f"{cheques}\nPage 2 of 2",
    ]
    assert groups(pages) == [[1, 2, 3, 4]]
    assert ss.restarted_pages(pages) == [3]  # the reviewer is warned instead


def test_page_one_in_the_middle_of_a_numbering_does_not_split() -> None:
    pages = [
        plain_page("Page 1 of 3", "Opening balance 1,000.00"),
        plain_page("Page 1 of 3", "Opening balance 1,000.00"),  # a repeated page
        plain_page("Page 3 of 3"),
    ]
    assert groups(pages) == [[1, 2, 3]]
    assert ss.restarted_pages(pages) == []


def test_page_numbers_are_not_a_sign_when_turned_off(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SPLIT_ON_PAGE_RESTART": False}
    pages = [
        plain_page("Page 1 of 1", "Opening balance 1,000.00"),
        plain_page("Page 1 of 1", "Previous balance 50.00"),
    ]
    assert groups(pages) == [[1, 2]]


def test_the_reviewer_is_warned_when_numbering_starts_again() -> None:
    from document_intake.services.validation import page_numbering_restarts

    assert page_numbering_restarts({}) == []
    [issue] = page_numbering_restarts({"page_numbering_restarts": [3, 6]})
    assert issue.rule_code == "page_numbering_restarts"
    assert "pages 3, 6" in issue.message
