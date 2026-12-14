"""Versioned prompts. Bump PROMPT_VERSION on any wording change; it is stored per result."""

from __future__ import annotations

from document_intake.models import DocType

PROMPT_VERSION = "2026-12-07.1"

SYSTEM_PROMPT = """You extract data from Canadian accounting documents for a bookkeeper.
Rules:
- Return only JSON that matches the provided schema.
- Copy values exactly as printed. Never guess, infer, calculate or fill in a value.
- If a value is missing, cut off, blurry or not clearly legible, return null for it.
- Amounts: plain decimal strings with a dot and no currency symbol or thousands separator,
  for example "1234.56". Use a leading minus only when the document shows a negative amount.
- Dates: ISO-8601 YYYY-MM-DD. If the year is not printed, return null.
- Currency: an ISO code. Use {default_currency} only when the document is clearly
  Canadian and shows no other currency.
- Never output full account or card numbers; only the last 4 digits."""

# Card statements are copied as printed; code does the rest (``statement_processor``).
CARD_SYSTEM_PROMPT = """You copy data from Canadian credit card statements for a bookkeeper.
Rules:
- Return only JSON that matches the provided schema.
- Copy values exactly as printed. Never guess, infer, calculate or fill in a value.
- If a value is missing, cut off, blurry or not clearly legible, return null for it.
- Currency: an ISO code. Use {default_currency} only when the document is clearly
  Canadian and shows no other currency.
- Never output full account or card numbers; only the last 4 digits."""

BANK_SYSTEM_PROMPT = """You copy data from Canadian bank account statements for a bookkeeper.
Rules:
- Return only JSON that matches the provided schema.
- Copy values exactly as printed. Never guess, infer, calculate or fill in a value.
- If a value is missing, cut off, blurry or not clearly legible, return null for it.
- Currency: an ISO code. Use {default_currency} only when the document is clearly
  Canadian and shows no other currency.
- Never output full account numbers; only the last 4 digits."""

BANK_PAGE_TASK = (
    "This is one page of a bank account statement. Copy what is printed on this page.\n"
    "- transactions: every row of the account's transaction list, in printed order. Do not "
    "add anything up.\n"
    "- withdrawal: the row's amount if it is printed under the withdrawals, debits or cheques "
    "column; deposit: if it is printed under the deposits or credits column. Fill only one "
    "of them; the other is null. Copy the amount exactly as printed.\n"
    "- balance: only if a balance is printed on that same row, exactly as printed with any "
    'minus ("-8,140.95", "66473.65-"). Most rows have no balance: then null. Never copy a '
    "balance from another row.\n"
    '- date: exactly as printed on the row ("02 Jan", "Jan03", "0102", "07/02/2023"); null '
    "if the row has no date of its own.\n"
    "- A description over several lines is one row. Reference numbers or names on the lines "
    "under a row belong to that row.\n"
    "- Opening balance, balance forward and closing balance lines: one row each with only "
    "the description and the balance.\n"
    "- Not transactions: totals (TOTAL AMOUNT - DEBITS, Closing totals, number of items), "
    "column headers, service charge breakdowns, cheque images, messages and notes.\n"
    "- summary: what this page prints: institution, account_holder (the name in the address "
    "block), last 4 digits of the account number (its end; it can go over two lines), currency, "
    "period_start and period_end as YYYY-MM-DD, opening_balance, closing_balance, "
    "total_debits and total_credits as printed, debit_count and credit_count "
    "only if the page prints how many there are. null when not printed."
)


def bank_system_prompt(default_currency: str) -> str:
    return BANK_SYSTEM_PROMPT.format(default_currency=default_currency)


def bank_page_prompt(number: int, count: int) -> str:
    return f"{BANK_PAGE_TASK}\n\nThis is page {number} of {count}."


# Statements often list several accounts or cardholders, each with its own subtotals.
# Small models tend to stop at the first "TOTAL" line, so say plainly that it is not the end.
STATEMENT_RULES = (
    " The statement may have several sections, one per account, card or cardholder, each "
    "ending with its own TOTAL, subtotal or summary lines. Those lines are not the end of the "
    "statement and are not transactions: keep going and extract the transactions of every "
    "section on every page, in the order printed."
)

TASK_PROMPTS: dict[str, str] = {
    DocType.RECEIPT: (
        "This is a receipt. Extract the vendor (merchant), its tax or GST/HST number if "
        "printed (vendor_tax_id), the receipt number (invoice_number), date, subtotal, discount, "
        "each tax shown (GST, HST, PST separately, as printed), tip or service charge, total, "
        "payment method (cash, debit or credit card with its last 4 digits only) and the line "
        "items. For each line item: description, quantity, unit_price and amount (the line "
        "total), as printed; null when not printed. Write a discount as a positive amount. "
        "subtotal is the amount printed next to a Subtotal label: if none is printed, it is "
        "null; never copy the total into it."
    ),
    DocType.INVOICE: (
        "This is an invoice or bill. Extract the seller (vendor_name) and its tax or GST/HST "
        "number (vendor_tax_id), the Bill To name (buyer_name), invoice number, invoice date, "
        "due date, PO number, payment terms (for example Net 30), subtotal, discount, each tax "
        "shown (GST, HST, PST separately), shipping or other charges, total, amount paid and "
        "balance due, payment details printed in the footer (payment_instructions), and the "
        "line items with description, quantity, unit_price (rate) and amount. Null when not "
        "printed. Write a discount as a positive amount. subtotal is the amount printed next "
        "to a Subtotal label: if none is printed, it is null; never copy the total into it."
    ),
    DocType.BANK_STATEMENT: (
        "This is a bank statement. Extract the institution, the account holder's name, last 4 "
        "digits of the account, the "
        "statement period, opening and closing balance, and every transaction in order. "
        "Money leaving the account is a debit; money coming in is a credit." + STATEMENT_RULES
    ),
    DocType.CREDIT_CARD_STATEMENT: (
        "This is one page of a credit card statement. Copy what is printed on this page.\n"
        "- transactions: every dated row, in printed order, including payments, cashback and "
        "refunds. Do not decide debit or credit and do not add anything up.\n"
        "- amount_raw: the row's final amount (including tax), exactly as printed with its "
        'sign, for example "-$2,000.00" or "$ -613.03". amount: the same value as a plain '
        'decimal with the same sign, for example "-2000.00".\n'
        '- Most rows are purchases and have no minus: "$ 14.98" stays "$ 14.98". Write a '
        "minus only if the minus is printed on that row.\n"
        "- If other text follows the amount on the same line (a side box such as CashAdvances "
        "$0.00), it is not part of the row: use the first amount after the description.\n"
        '- trans_date and posting_date: exactly as printed ("12/03", "OCT6"). Do not add a '
        "year.\n"
        "- transaction_number: the Trans ID or reference printed with the row. auth_number: the "
        "Auth # printed with the row. They may be on the line below; they are not new rows.\n"
        '- If there is a tax column, tax_amount is the tax without its note ("1.72 (e)" is '
        '"1.72") and pre_tax_amount is the amount before tax. Otherwise both are null.\n'
        "- A line with only a phone number or city belongs to the row above it.\n"
        "- Not transactions: PREVIOUS STATEMENT BALANCE, TOTAL NEW BALANCE, NEW BALANCE, TOTAL "
        "CREDITS, TOTAL DEBITS, Sub-total, rewards lines, headers, legal text and ads.\n"
        "- Rewards or points summaries, spend reports and interest-rate tables repeat "
        "purchases: they are not transactions. Return each transaction once.\n"
        "- section_totals: the TOTAL CREDITS and TOTAL DEBITS lines printed per card.\n"
        "- summary: the statement summary if it is on this page, every amount with its printed "
        "sign. statement_date, period_start, period_end and payment_due_date as YYYY-MM-DD. "
        "credit_limit and available_credit only from lines labelled Credit limit and Available "
        "credit; minimum_payment only from Minimum payment. The minimum payment is not a "
        "payment made: never put it in payments.\n"
        "- The page may start in the middle of a card's section. A TOTAL line is not the end of "
        "the page: keep going.\n"
        "- rows_detected_in_text: how many transaction rows you see; rows_returned: how many you "
        "returned."
    ),
}

CLASSIFY_PROMPT = (
    "Classify this accounting document as exactly one of: bank_statement, "
    "credit_card_statement, receipt, invoice."
)


def system_prompt(default_currency: str) -> str:
    return SYSTEM_PROMPT.format(default_currency=default_currency)


def text_user_prompt(task: str, document_text: str) -> str:
    return f"{task}\n\nDocument text (extracted from the PDF):\n<<<\n{document_text}\n>>>"


def ocr_user_prompt(task: str, document_text: str) -> str:
    """A scan sent as its OCR text (SCAN_INPUT "ocr_text") instead of page images."""
    return (
        f"{task}\n\nDocument text (read by OCR from scanned pages; a character can be misread "
        "and table columns may not line up, so take each amount from its own line):"
        f"\n<<<\n{document_text}\n>>>"
    )


def image_user_prompt(task: str, page_count: int) -> str:
    pages = "the attached page image" if page_count == 1 else f"the {page_count} page images"
    return f"{task}\n\nThe document is {pages}, in page order."


def card_system_prompt(default_currency: str) -> str:
    return CARD_SYSTEM_PROMPT.format(default_currency=default_currency)


def missed_lines_prompt(task: str, number: int, lines: list[str]) -> str:
    """A second, small request for printed rows the first answer left out."""
    text = "\n".join(lines)
    return (
        f"{task}\n\nThese lines are from page {number}. They are transactions that were left out "
        "of the first answer. Return each of them as a transaction, exactly as printed. A line "
        "of numbers under a row is that row's Trans ID and Auth #, not a new row. Leave "
        f"summary and section_totals empty.\n\nLines:\n<<<\n{text}\n>>>"
    )


def summary_prompt(task_text: str) -> str:
    """A second, small request when the balances do not add up."""
    return (
        "Read only the statement's account summary: previous balance, payments and credits, "
        "purchases and charges, cash advances, interest, fees and new balance. Copy each "
        "amount exactly as printed, with any minus, plus or CR; null if it is not printed. "
        "Return them in summary; leave transactions and section_totals empty."
        f"\n\nStatement text:\n<<<\n{task_text}\n>>>"
    )


def card_page_prompt(task: str, number: int, count: int, card_last4: str) -> str:
    """The task for one page, with the card whose section is still open from the page before."""
    text = f"{task}\n\nThis is page {number} of {count}."
    if card_last4:
        text += f" It starts inside the section of card {card_last4}."
    return text
