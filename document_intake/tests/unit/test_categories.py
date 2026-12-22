"""Row kinds, proposed accounts, journal entries from them, long invoices read in parts and
where a row is printed. Names and amounts are invented."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pytest
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.extraction import categories, chunks, sources
from document_intake.extraction.categories import IN, OUT
from document_intake.models import DocType
from document_intake.services import journal
from document_intake.validators.types import FieldInput, LineInput

NAMES = journal.accounts()
RULES = [
    {"match": r"hydro|electricity", "account": "Utilities"},
    {"match": r"stripe", "account": "Sales", "side": "in"},
]


@pytest.mark.parametrize(
    ("description", "side", "kind"),
    [
        ("COFFEE SHOP TORONTO", OUT, categories.PURCHASE),
        ("PURCHASE INTEREST", OUT, categories.INTEREST),
        ("ANNUAL FEE", OUT, categories.FEE),
        ("CASH ADVANCE ATM", OUT, categories.CASH_ADVANCE),
        ("PAYMENT - THANK YOU", IN, categories.PAYMENT),
        ("RETURN SHOE STORE", IN, categories.REFUND),
    ],
)
def test_card_kind(description: str, side: str, kind: str) -> None:
    assert categories.card_kind(description, side) == kind


def test_side_of() -> None:
    assert categories.side_of(Decimal("5"), None) == OUT
    assert categories.side_of(None, Decimal("5")) == IN
    assert categories.side_of(None, None) is None
    assert categories.side_of(Decimal("5"), Decimal("5")) is None


def test_merchant_key_ignores_case_numbers_and_noise_words() -> None:
    assert categories.merchant_key("POS PURCHASE Sample Foods Inc. 0042 Toronto ON") == (
        "SAMPLE FOODS TORONTO"
    )
    assert categories.merchant_key("SAMPLE FOODS INC TORONTO") == "SAMPLE FOODS TORONTO"
    assert categories.merchant_key("12345") == ""


def suggest(description: str, side: str, *, card: bool = False, history=None):
    return categories.suggest_account(
        description, side, card=card, names=NAMES, rules=RULES, history=history
    )


def test_suggestion_order_history_then_rule_then_kind_then_default() -> None:
    history = {("CITY HYDRO", OUT): "Office Utilities"}
    assert suggest("City Hydro 0042", OUT, history=history) == (
        "Office Utilities",
        categories.FROM_HISTORY,
    )
    assert suggest("City Hydro 0042", OUT) == ("Utilities", categories.FROM_RULE)
    assert suggest("Monthly service fee", OUT) == ("Bank Charges", categories.FROM_KIND)
    assert suggest("Coffee shop", OUT) == ("Uncategorized Expense", categories.FROM_DEFAULT)
    assert suggest("Transfer from client", IN) == (
        "Uncategorized Income",
        categories.FROM_DEFAULT,
    )


def test_a_rule_for_money_in_is_not_used_for_money_out() -> None:
    assert suggest("STRIPE PAYOUT", IN)[0] == "Sales"
    assert suggest("STRIPE PAYOUT", OUT)[0] == "Uncategorized Expense"


def test_card_rows_by_kind() -> None:
    assert suggest("PAYMENT THANK YOU", IN, card=True)[0] == "Bank"
    assert suggest("INTEREST CHARGES", OUT, card=True)[0] == "Interest Expense"
    assert suggest("RETURN SHOE STORE", IN, card=True)[0] == "Uncategorized Expense"
    assert suggest("SHOE STORE", OUT, card=True)[0] == "Uncategorized Expense"


def test_uncategorized() -> None:
    assert categories.is_uncategorized("uncategorized expense", NAMES)
    assert not categories.is_uncategorized("Utilities", NAMES)


# ------------------------------------------------------------------ journal


def test_statement_entries_use_the_reviewers_account_else_a_proposal() -> None:
    lines = [
        LineInput(1, date(2026, 11, 3), "Hydro bill", debit=Decimal("250.00")),
        LineInput(2, date(2026, 11, 4), "Hydro bill", debit=Decimal("90.00"), category="Rent"),
        LineInput(3, date(2026, 11, 5), "Deposit", credit=Decimal("500.00")),
    ]
    entries = journal.statement_entries(DocType.BANK_STATEMENT, lines, NAMES)
    postings = [[(p.account, p.debit, p.credit) for p in e.postings] for e in entries]
    assert postings[1] == [("Rent", Decimal("90.00"), None), ("Bank", None, Decimal("90.00"))]
    assert postings[2] == [
        ("Bank", Decimal("500.00"), None),
        ("Uncategorized Income", None, Decimal("500.00")),
    ]
    assert all(e.balanced(Decimal("0.01")) for e in entries)


def field(key: str, value: object) -> FieldInput:
    return FieldInput(key, str(value), value)


def invoice(paid: str, **extra: object) -> dict[str, FieldInput]:
    values: dict[str, object] = {
        "vendor_name": "Sample Supplies Ltd",
        "invoice_number": "INV-7",
        "invoice_date": date(2026, 10, 1),
        "total": Decimal("113.00"),
        "amount_paid": Decimal(paid),
        **extra,
    }
    return {key: field(key, value) for key, value in values.items()}


def test_payment_entry_for_an_amount_paid() -> None:
    entry = journal.payment_entry(invoice("50.00"), DocType.INVOICE, names=NAMES)
    assert entry is not None
    assert entry.key == "payment"
    assert entry.date == date(2026, 10, 1)
    assert [(p.account, p.debit, p.credit) for p in entry.postings] == [
        ("Accounts Payable", Decimal("50.00"), None),
        ("Bank", None, Decimal("50.00")),
    ]


def test_payment_entry_for_a_sales_invoice() -> None:
    fields = invoice("113.00", buyer_name="Client X")
    entry = journal.payment_entry(fields, DocType.INVOICE, company_name="Sample Supplies Ltd")
    assert entry is not None
    assert [(p.account, p.debit, p.credit) for p in entry.postings] == [
        ("Bank", Decimal("113.00"), None),
        ("Accounts Receivable", None, Decimal("113.00")),
    ]


def test_no_payment_entry_when_nothing_is_paid_or_for_a_receipt() -> None:
    assert journal.payment_entry(invoice("0.00"), DocType.INVOICE, names=NAMES) is None
    assert journal.payment_entry(invoice("50.00"), DocType.RECEIPT, names=NAMES) is None


# ------------------------------------------------------------------ long invoices


def test_pages_grouped_to_fit_the_limit() -> None:
    pages = ["a" * 40, "b" * 40, "c" * 40]
    groups = chunks.page_groups(pages, 120)
    assert groups == [[1, 2], [3]]
    assert chunks.group_text(pages, [3]).startswith("--- Page 3 ---\nccc")
    assert chunks.page_groups(["x" * 500], 120) is None


def test_part_note_names_the_pages() -> None:
    assert "part 2 of 3 (pages 4 to 6)" in chunks.part_note(2, 3, [4, 5, 6])
    assert "(page 7)" in chunks.part_note(3, 3, [7])


def test_merge_joins_items_and_keeps_header_first_and_totals_last() -> None:
    first = {
        "vendor_name": "Sample Supplies Ltd",
        "invoice_number": "INV-7",
        "total": None,
        "line_items": [{"description": "Paper", "amount": "10.00"}],
    }
    middle = {"vendor_name": None, "invoice_number": "INV-7", "total": None, "line_items": []}
    last = {
        "vendor_name": "Other name in a footer",
        "invoice_number": None,
        "total": "25.00",
        "line_items": [{"description": "Ink", "amount": "15.00"}],
    }
    merged = chunks.merge([first, middle, last])
    assert merged["vendor_name"] == "Sample Supplies Ltd"
    assert merged["invoice_number"] == "INV-7"
    assert merged["total"] == "25.00"
    assert [item["description"] for item in merged["line_items"]] == ["Paper", "Ink"]


# ------------------------------------------------------------------ where a row is printed


def rows_pdf() -> bytes:
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=letter)
    rows = [
        (700, "Nov 03 Cheque 316 620.01"),
        (650, "Nov 04 Coffee shop 12.50"),
        (600, "Nov 05 Cheque 306 620.01"),
    ]
    for y, text in rows:
        pdf.drawString(72, y, text)
    pdf.showPage()
    pdf.save()
    return out.getvalue()


def test_row_band_finds_the_line_by_amount_and_description() -> None:
    data = rows_pdf()
    height = float(letter[1])
    band = sources.row_band(data, 1, Decimal("12.50"), "Coffee shop", 4)
    assert band is not None
    assert band[0] < height - 650 < band[1] + 2
    first = sources.row_band(data, 1, Decimal("620.01"), "Cheque 316")
    second = sources.row_band(data, 1, Decimal("620.01"), "Cheque 306")
    assert first is not None
    assert second is not None
    assert first[0] < second[0]  # cheque 306 is printed lower on the page
    assert sources.row_band(data, 1, Decimal("999.99")) is None
    assert sources.row_band(b"not a pdf", 1, Decimal("12.50")) is None


def test_render_band_is_a_thin_strip_of_the_page() -> None:
    data = rows_pdf()
    band = sources.row_band(data, 1, Decimal("12.50"), "Coffee shop")
    assert band is not None
    png = sources.render_band(data, 1, band[0], band[1], 100)
    image = Image.open(io.BytesIO(png))
    assert image.format == "PNG"
    assert image.width > image.height * 5
