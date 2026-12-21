"""Credit card statements: everything that is decided by code and not by the model.

The model only copies what is printed. This module (pure Python, no Django, no model calls)
reads the sections and row count from the PDF text, merges the pages, splits debits from
credits by the printed sign, adds up, and checks the result against the statement.
All money is ``Decimal``.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .parsing import (
    ParseError,
    numeric_date_order,
    parse_iso_date,
    parse_printed_amount,
    parse_printed_date,
)

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

# ------------------------------------------------------------- what the model returns


class _Printed(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class PrintedSummary(_Printed):
    institution: str | None = None
    card_last4: str | None = None
    currency: str | None = None
    statement_date: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    payment_due_date: str | None = None
    previous_balance: str | None = None
    new_balance: str | None = None
    payments: str | None = None
    payments_and_credits: str | None = None
    purchases_and_other_charges: str | None = None
    net_purchases: str | None = None
    cash_advances: str | None = None
    interest: str | None = None
    fees: str | None = None
    adjustments: str | None = None
    other_charges: str | None = None
    other_credits: str | None = None
    # Not part of any check: what the card allows, and what of it is still free.
    credit_limit: str | None = None
    available_credit: str | None = None
    cash_advance_limit: str | None = None
    minimum_payment: str | None = None


# Summary values that are amounts (the rest are names and dates).
SUMMARY_AMOUNT_KEYS = (
    "previous_balance",
    "new_balance",
    "payments",
    "payments_and_credits",
    "purchases_and_other_charges",
    "net_purchases",
    "cash_advances",
    "interest",
    "fees",
    "adjustments",
    "other_charges",
    "other_credits",
    "credit_limit",
    "available_credit",
    "cash_advance_limit",
    "minimum_payment",
)


class PrintedSection(_Printed):
    card_last4: str | None = None
    total_credits: str | None = None
    total_debits: str | None = None


class PrintedTransaction(_Printed):
    trans_date: str | None = None
    posting_date: str | None = None
    transaction_number: str | None = None
    auth_number: str | None = None
    description: str | None = None
    card_last4: str | None = None
    pre_tax_amount: str | None = None
    tax_amount: str | None = None
    amount: str | None = None
    amount_raw: str | None = None


class PrintedPage(_Printed):
    """One page of a card statement, exactly as printed."""

    summary: PrintedSummary
    section_totals: list[PrintedSection]
    transactions: list[PrintedTransaction]
    rows_detected_in_text: int | None = None
    rows_returned: int | None = None


# ---------------------------------------------------------------------- PDF text

_PAGE_MARK = re.compile(r"^--- Page \d+ ---$", re.M)
_MONTH = r"(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?"
# Two dates at the start of a line. pdfplumber often drops the spaces ("OCT6 OCT7").
# Some banks print a reference number first (Scotia: "001 Dec 14 Dec 15").
_REF = r"(?:[A-Z0-9*#]{1,6}\s+)?"
_ROW_PATTERNS = (
    re.compile(rf"^{_REF}\d{{2}}/\d{{2}}\s+\d{{2}}/\d{{2}}\b", re.M),  # BMO: 12/03 12/04
    # TD "OCT6 OCT7" (spaces dropped), CIBC "Jan 14 Jan 16", Scotia "001 Dec 14 Dec 15"
    re.compile(rf"^{_REF}{_MONTH}\s?\d{{1,2}}\s*{_MONTH}\s?\d{{1,2}}\b", re.M | re.I),
)
# Looser: any line that starts with a date and holds an amount. Such a page is never skipped.
_DATED_AMOUNT = re.compile(
    rf"^(?:{_MONTH}\s?\d{{1,2}}|\d{{1,2}}\s?{_MONTH}|\d{{1,2}}/\d{{1,2}}|\d{{4}}-\d{{2}}-\d{{2}})"
    r"(?!\d).*\d\.\d{2}",
    re.M | re.I,
)
# The masked number only: a holder name can start with digits too ("1234567 ONTARIO INC").
# The masked number in groups of 2-6 (Amex: "XXXX XXXXX2 72009"); the last 4 digits are kept.
# A holder name may follow and can start with digits ("1234567 ONTARIO INC"), so a group never
# runs into the next word.
_CARD_HEADER = re.compile(
    r"^Card\s*Number\s*:?\s*((?:[\dX*]{2,6}[\s-]){1,4}[\dX*]{2,6})(?![\dX*])", re.I
)
_CARD_FOOTER = re.compile(
    r"^(?:SUB\s*-?\s*)?TOTAL\s*(CREDITS|DEBITS)\s*-?\s*[X*\d\-\s]*?(\d{4})\s+"
    r"(\$?\s*-?\s*\$?[\d,]+\.\d{2}-?)",
    re.I,
)
_SKIP_WORDS = re.compile(
    r"customer\s*service|telephone\s*inquir|lost/?stolen|payment\s*information|"
    r"mail\s*your\s*payment|terms\s*and\s*conditions|important\s*information|cardholder\s*agreement|"
    r"interest\s*is\s*calculated|privacy|registered\s*trade|foreign\s*currency\s*conversion",
    re.I,
)
_SUMMARY_WORDS = re.compile(
    r"previous\s*(?:statement\s*)?balance|new\s*(?:account\s*)?balance", re.I
)


# An amount with its own sign: "$ 14.98", "-$2,000.00", "$ -613.03", "-18.00", "12.00 CR",
# "500.00-" (Scotia), "+ $60.51".
_AMOUNT_TOKEN = re.compile(
    r"(?<![\d.,])[-+]?\$?\s?-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}(?!\d|\s*%)"
    r"(?:-(?!\d)|\s?CR\b)?",
    re.I,
)


@dataclass(frozen=True)
class TextRow:
    page: int
    line: str
    card_last4: str  # "" when no card header was printed above it
    next_line: str = ""  # often the Trans ID and Auth # of this row
    # Printed under a payments heading (CIBC: "Your payments"), where payments carry no minus.
    payment_section: bool = False

    @property
    def amounts(self) -> list[Decimal]:
        """Every amount on the line, signed as printed."""
        values = []
        for token in _AMOUNT_TOKEN.findall(self.line):
            try:
                value = parse_printed_amount(token)
            except ParseError:
                continue
            if value is not None:
                values.append(value)
        return values

    def starts_with_dates(self, item: PrintedTransaction) -> bool:
        dates = re.sub(r"\s", "", f"{item.trans_date or ''}{item.posting_date or ''}").upper()
        line = re.sub(r"\s", "", self.line).upper()
        unref = re.sub(r"\s", "", re.sub(rf"^{_REF}", "", self.line, flags=re.I)).upper()
        return bool(dates) and (line.startswith(dates) or unref.startswith(dates))


@dataclass(frozen=True)
class TextLayout:
    rows: tuple[TextRow, ...]
    footers: dict[str, dict[str, Decimal]]
    first_card: dict[int, str]  # page -> card in progress where the page starts
    has_sections: bool


def page_body(page: str) -> str:
    """Page text without the repeated pipe-separated tables."""
    return page.split("[Tables]")[0].strip()


def split_pages(raw_text: str) -> list[str]:
    """Page bodies of a stored ``raw_text`` ("--- Page n ---" markers)."""
    if not raw_text.strip():
        return []
    return [page_body(part) for part in _PAGE_MARK.split(raw_text)[1:]]


def _row_pattern(pages: Sequence[str]) -> re.Pattern[str] | None:
    """The pattern this statement uses (the one that matches most lines)."""
    counts = [sum(len(p.findall(page)) for page in pages) for p in _ROW_PATTERNS]
    best = max(range(len(counts)), key=lambda i: counts[i])
    return _ROW_PATTERNS[best] if counts[best] else None


def count_rows(pages: Sequence[str]) -> int | None:
    """Transaction lines in the PDF text; None when the layout is not recognised."""
    pattern = _row_pattern(pages)
    return None if pattern is None else sum(len(pattern.findall(page)) for page in pages)


# A heading line (no amount on it) that opens or closes a payments section.
_PAYMENTS_HEADING = re.compile(
    r"^(?:your\s*)?payments(?:\s*(?:and|&)\s*(?:other\s*)?credits)?(?:\s*received)?\s*$", re.I
)
_OTHER_HEADING = re.compile(
    r"^(?:total\s*payments|your\s*new\s*charges|new\s*charges|purchases|"
    r"card\s*number|your\s*transactions|transactions\b)",
    re.I,
)


def read_layout(pages: Sequence[str]) -> TextLayout:
    """Which card each printed row belongs to, and each card's printed totals.

    Sections run across pages: a page can start in the middle of a card, and a card's totals
    can stand alone on the next page. So this reads the whole document in order.
    """
    pattern = _row_pattern(pages)
    card, found, payments = "", False, False
    rows: list[TextRow] = []
    footers: dict[str, dict[str, Decimal]] = {}
    first: dict[int, str] = {}
    for number, page in enumerate(pages, 1):
        first[number] = card
        lines = page.splitlines()
        for position, line in enumerate(lines):
            if _PAYMENTS_HEADING.match(line.strip()):
                payments = True
                continue
            if _OTHER_HEADING.match(line.strip()):
                payments = False
            if (header := _CARD_HEADER.match(line)) and last4(header[1]):
                card, found = last4(header[1]), True
            elif footer := _CARD_FOOTER.match(line):
                key = footer[1].lower()
                footers.setdefault(footer[2], {})[key] = abs(
                    parse_printed_amount(footer[3]) or ZERO
                )
            elif pattern is not None and pattern.match(line):
                following = lines[position + 1] if position + 1 < len(lines) else ""
                rows.append(TextRow(number, line, card, following, payments))
    return TextLayout(tuple(rows), footers, first, found)


def needs_model(page: str, number: int) -> bool:
    """False for pages that clearly hold no transactions. Dated amounts always win."""
    if number != 1 and not re.search(r"\d\.\d{2}(?!\d)", page):
        return False  # no amount anywhere on the page (blank, ads, a page of terms)
    if number == 1 or _DATED_AMOUNT.search(page) or _SUMMARY_WORDS.search(page):
        return True
    if any(pattern.search(page) for pattern in _ROW_PATTERNS):
        return True
    lines = [line for line in page.splitlines() if line.strip()]
    footers_only = all(_CARD_FOOTER.match(x) or re.match(r"^Page \d+", x, re.I) for x in lines)
    return not (footers_only or _SKIP_WORDS.search(page))


# ------------------------------------------------------------------- post-processing

_ALWAYS_SUMMARY = re.compile(
    r"(?:PREVIOUS(?:STATEMENT|ACCOUNT)?BALANCE|TOTALNEWBALANCE|NEWACCOUNTBALANCE|"
    r"TOTAL(?:CREDITS|DEBITS)[X*\d]*|SUBTOTAL|TOTALREWARDSEARNED|REWARDS(?:EARNED|ADJUSTED)|"
    r"REWARDSBALANCE(?:YEARTODATE)?)"
)
# A shop can be called "New Balance", so this one is a summary line only without a date.
_UNDATED_SUMMARY = re.compile(r"(?:NEWBALANCE|TOTAL|TOTALBALANCE)")


def is_non_transaction(description: str, *, dated: bool) -> bool:
    """Summary lines such as PREVIOUS STATEMENT BALANCE. The whole description must match."""
    text = re.sub(r"[^A-Z0-9*]", "", description.upper())
    if _ALWAYS_SUMMARY.fullmatch(text):
        return True
    return not dated and bool(_UNDATED_SUMMARY.fullmatch(text))


def last4(value: str | None) -> str:
    """The last 4 digits; "" when there are fewer. Full numbers are never kept."""
    digits = re.sub(r"\D", "", value or "")
    return digits[-4:] if len(digits) >= 4 else ""


def _header_date(value: str | None, text: str) -> str | None:
    """ISO form of a header date when it is unambiguous; otherwise the printed text."""
    if value is None or not value.strip():
        return None
    try:
        parsed = parse_iso_date(value)
        return parsed.isoformat() if parsed else None
    except ParseError:
        pass
    if match := re.fullmatch(r"(\d{1,2})([/.-])(\d{1,2})\2(\d{4})", value.strip()):
        a, b, year = int(match[1]), int(match[3]), int(match[4])
        day_first = a > 12 or "(DD/MM/YYYY)" in text
        if day_first or b > 12 or "(MM/DD/YYYY)" in text:
            month, day = (b, a) if day_first else (a, b)
            try:
                return dt.date(year, month, day).isoformat()
            except ValueError:
                return value
        return value
    try:
        parsed = parse_printed_date(value, None)
    except ParseError:
        return value
    return parsed.isoformat() if parsed else value


def _plain_amount(value: str | None) -> str | None:
    """$7,296.26 -> 7296.26; unreadable text is kept as printed."""
    try:
        amount = parse_printed_amount(value)
    except ParseError:
        return value
    return None if amount is None else str(amount)


def _model_amount(item: PrintedTransaction) -> Decimal | None:
    try:
        return parse_printed_amount(item.amount_raw or item.amount)
    except ParseError:
        return None


def _find_text_row(
    item: PrintedTransaction, page: int, layout: TextLayout, used: set[int]
) -> int | None:
    """The printed line this row was copied from: same size of amount, first unused line.

    The sign is ignored here on purpose, because the model's sign is what we verify. A line
    with the same dates is preferred over an equal amount elsewhere on the page.
    """
    amount = _model_amount(item)
    if amount is None:
        # No amount to compare: tie it to its line by the dates, so that line is not asked for
        # again. The amount itself is not filled in from the line; the row stays flagged.
        same_dates = [
            i
            for i, row in enumerate(layout.rows)
            if row.page == page and i not in used and row.starts_with_dates(item)
        ]
        return next(iter(same_dates), None)
    matches = [
        i
        for i, row in enumerate(layout.rows)
        if row.page == page
        and i not in used
        and any(abs(value) == abs(amount) for value in row.amounts)
    ]
    dated = [i for i in matches if layout.rows[i].starts_with_dates(item)]
    return next(iter(dated or matches), None)


def _apply_text(
    row: dict[str, Any], item: PrintedTransaction, text_row: TextRow | None, has_rows: bool
) -> None:
    """Take the signed amount from the PDF line itself; note when the model's sign differed."""
    amount = _model_amount(item)
    row["text_amount"] = None
    row["sign_corrected"] = False
    row["not_in_text"] = has_rows and amount is not None and text_row is None
    if text_row is None or amount is None:
        return
    if not any(abs(value) == abs(amount) for value in text_row.amounts):
        return
    printed = next(value for value in text_row.amounts if abs(value) == abs(amount))
    row["payment_section"] = text_row.payment_section and printed > 0
    if row["payment_section"]:
        # Printed without a minus, but under the statement's own payments heading.
        printed = -printed
    row["text_amount"] = str(printed)
    row["sign_corrected"] = printed != amount and not row["payment_section"]
    # A tax column prints "pre-tax  tax  total" and the three add up.
    values = text_row.amounts
    if len(values) >= 3 and values[-3] + values[-2] == values[-1] == printed:
        row["text_pre_tax"], row["text_tax"] = str(values[-3]), str(values[-2])


def _is_copy(item: PrintedTransaction, kept: Sequence[Mapping[str, Any]]) -> bool:
    """A row that matched no printed line and repeats one already taken (dates and amount)."""
    amount = _model_amount(item)
    return amount is not None and any(
        row.get("text_index") is not None
        and _model_amount(PrintedTransaction(amount=row.get("amount_raw") or row.get("amount")))
        == amount
        and (row.get("trans_date"), row.get("posting_date")) == (item.trans_date, item.posting_date)
        for row in kept
    )


def _card_for(
    item: PrintedTransaction, page: int, layout: TextLayout, text_row: TextRow | None, default: str
) -> str:
    """The card a row belongs to: from the printed sections, else from the model."""
    if not layout.has_sections:
        return last4(item.card_last4) or default
    if text_row is not None:
        return text_row.card_last4 or default
    on_page = [row for row in layout.rows if row.page == page]
    for candidate in on_page:
        if candidate.starts_with_dates(item):
            return candidate.card_last4
    cards = {candidate.card_last4 for candidate in on_page}
    return cards.pop() if len(cards) == 1 else last4(item.card_last4)


# ------------------------------------------------------- summary read from the PDF text

_AMT_RE = re.compile(r"[-+]?\s?\$?\s?-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}(?!\d|\s*%)(?:-(?!\d))?")
_SEP = r"\s*[:=]?\s*"
# Text that may stand between a label and its amount ("Previous balance, Dec 14/24 $4,411.32",
# "New Balance‡ = $4,455.10", "Purchases/charges + $1,983.27").
_GAP = 25


def _phrase(text: str) -> str:
    """A label phrase from the settings as a pattern: spaces optional (pdfplumber drops them),
    "&" also matches "and" and "/"."""
    words = [r"(?:&|and|/)" if word == "&" else re.escape(word) for word in text.split()]
    return r"(?<![a-z])" + r"\s*".join(words) + r"(?![a-z])"


def _label_patterns() -> list[tuple[str, re.Pattern[str]]]:
    from document_intake.conf import intake_settings

    return label_patterns(intake_settings.CARD_SUMMARY_LABELS)


def label_patterns(labels: Mapping[str, list[str]]) -> list[tuple[str, re.Pattern[str]]]:
    """(key, pattern) for each label phrase; bank statements use their own labels."""
    pairs = [(key, phrase) for key, phrases in labels.items() for phrase in phrases]
    pairs.sort(key=lambda pair: -len(pair[1]))  # longest first wins an overlap
    return [(key, re.compile(_phrase(phrase), re.I)) for key, phrase in pairs]


# A row of an interest rate chart: a rate without "$" or "%" (the "%" is in the heading, or
# lost by OCR), then a balance with "$" ("Purchases & Fees 19.99 $3,261.53", RBC). Neither
# number is a summary value: not "fees 19.99", not purchases 3,261.53. A rate printed with
# "%" ("PURCHASE INTEREST 19.99% $76.38", a transaction) is never taken for an amount anyway.
_RATE_ROW = re.compile(
    r"(?<![\d.,$§])(?P<rate>\d{1,2}\.\d{2,3})\s+"
    r"(?P<balance>[-+]?[$§]\s?-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2})(?!\d)"
)


_DATED_LINE = re.compile(
    r"^\s*(?:[A-Z0-9*#]{1,6}\s+)?(?:[A-Z]{3}\.?\s?\d{1,2}|\d{1,2}/\d{1,2})\b", re.I
)


def _rate_row(line: str, at: int = 0) -> re.Match[str] | None:
    """The rate chart row starting at ``at`` (or anywhere when 0), with a rate of 1 to 99.99
    (a 0.00 next to an amount is a summary value: CIBC's "Interest 0.00 Limit ..."). A line
    that starts with a date is a transaction ("12/04 12/08 SHOP 13.26 1.72 $14.98", BMO's
    tax columns), never a chart row."""
    if _DATED_LINE.match(line):
        return None
    for match in _RATE_ROW.finditer(line, at):
        if at and match.start() != at:
            return None
        if Decimal("1") <= Decimal(match["rate"]) < Decimal("100"):
            return match
    return None


def rate_chart_amounts(pages: Sequence[str]) -> set[Decimal]:
    """Balances printed only in an interest rate chart, not on any other line."""
    chart: set[Decimal] = set()
    elsewhere: set[Decimal] = set()
    for page in pages:
        for line in page.splitlines():
            rows = [m for m in _RATE_ROW.finditer(line) if _rate_row(line, m.start())]
            parsed = [parse_printed_amount(m["balance"].replace("§", "$")) for m in rows]
            balances = {abs(value) for value in parsed if value is not None}
            chart |= balances
            for value in TextRow(0, line, "").amounts:
                if abs(value) not in balances:
                    elsewhere.add(abs(value))
    return chart - elsewhere


def _summary_on_line(
    line: str, patterns: list[tuple[str, re.Pattern[str]]]
) -> list[tuple[str, str]]:
    """(key, amount) pairs on one line. Overlapping labels: the longest one counts
    ("Purchases & Other Charges" is not also "other charges")."""
    spans: list[tuple[int, int, str]] = []
    for key, pattern in patterns:
        for match in pattern.finditer(line):
            if not any(match.start() < end and start < match.end() for start, end, _ in spans):
                spans.append((match.start(), match.end(), key))
    spans.sort()
    found = []
    for i, (_, end, key) in enumerate(spans):
        limit = spans[i + 1][0] if i + 1 < len(spans) else len(line)
        amount = _AMT_RE.search(line, end, min(limit, end + _GAP + 20))
        if amount and amount.start() - end <= _GAP:
            start = amount.start() + len(amount.group()) - len(amount.group().lstrip())
            if _rate_row(line, start):
                continue  # a rate chart row, not this label's amount
            found.append((key, amount.group().replace(" ", "")))
    return found


summary_on_line = _summary_on_line

_DATE_TEXT = r"(\d{1,2}/\d{1,2}/\d{4}|[A-Za-z]{3,9}\.?\s?\d{1,2},?\s?\d{4})"
_FORMAT = r"\s*(?:\((?:MM/DD/YYYY|DD/MM/YYYY)\))?"
_DATE_LABELS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("statement_date", re.compile(r"statement\s*date" + _FORMAT + _SEP + _DATE_TEXT, re.I)),
    ("payment_due_date", re.compile(r"payment\s*due\s*date" + _FORMAT + _SEP + _DATE_TEXT, re.I)),
)
# The statement's own card or account number, next to its label.
_ACCOUNT = re.compile(
    r"(?:account\s*(?:number|no\.?|#)|card\s*number)\s*:?\s*"
    # In groups, or run together when pdfplumber drops the spaces (TD: "452071XXXXXX8054").
    r"((?:[\dX*]{2,6}[\s-]){1,4}[\dX*]{2,6}|[\dX*]{8,19})(?![\dX*])",
    re.I,
)
_PERIOD = re.compile(_DATE_TEXT + r"\s*(?:to|-)?\s*" + _DATE_TEXT, re.I)


def _plausible_period(start: str, end: str) -> bool:
    """Two dates side by side (Amex: "Nov 10, 2025 Dec 09, 2025") are a period only if they
    read as one: start before end, at most about two months apart."""
    try:
        first, last = parse_printed_date(start, None), parse_printed_date(end, None)
    except ParseError:
        return False
    return first is not None and last is not None and 0 < (last - first).days <= 62


def read_summary(pages: Sequence[str]) -> dict[str, str]:
    """Summary values printed next to their label (the first time each label appears).

    These come from the PDF text, so they win over the model's copy. A label that is not
    found leaves the model's value in place. Transaction lines are skipped. The label
    phrases are a setting (``CARD_SUMMARY_LABELS``), so a new bank's wording is a line in
    the settings, not code.
    """
    patterns = _label_patterns()
    rows = _row_pattern(pages)
    found: dict[str, str] = {}
    for page in pages:
        for line in page.splitlines():
            if _CARD_FOOTER.match(line):
                continue  # one card's totals, not the statement's
            if rows is not None and rows.match(line):
                # A transaction line; a side box can be printed after its amount (TD).
                own = _AMT_RE.search(line)
                line = line[own.end() :] if own else ""
            for key, value in _summary_on_line(line, patterns):
                found.setdefault(key, value)
            for key, pattern in _DATE_LABELS:
                if key not in found and (match := pattern.search(line)):
                    found[key] = match[1]
            account = None if "card_last4" in found else _ACCOUNT.search(line)
            if account and (digits := last4(account[1])):
                found["card_last4"] = digits
            if "period_start" not in found and (period := _PERIOD.search(line)):
                joined = period[0][len(period[1]) : -len(period[2])].strip().lower()
                if joined in ("to", "-") or _plausible_period(period[1], period[2]):
                    found["period_start"], found["period_end"] = period[1], period[2]
    return found


_DATE_TOKEN = rf"(?:{_MONTH}\s?\d{{1,2}}|\d{{1,2}}/\d{{1,2}})"
_ROW_PARTS = re.compile(
    rf"^(?:(?P<ref>[A-Z0-9*#]{{1,6}})\s+)?(?P<d1>{_DATE_TOKEN})\s*(?P<d2>{_DATE_TOKEN})\s+"
    r"(?P<rest>.*)$",
    re.I,
)
# Amounts that are not the row's own: a foreign amount ("16.92 USD", "AMT 504.00 USD").
_FOREIGN_AFTER = re.compile(r"^\s*(?:USD|EUR|GBP|US\$|INR|AED|MXN|JPY|CHF|AUD|HKD|CNY)\b", re.I)
_AMT_BEFORE = re.compile(r"\bAMT\s*$", re.I)
_REFERENCE = re.compile(r"^(?:Reference\s*:?\s*)?([A-Z0-9]{6,})(?:\s+(\d{3,8}))?$", re.I)


def _row_amounts(line: str, start: int) -> list[tuple[str, Decimal, int]]:
    """(printed text, value, position) of the amounts after ``start``, foreign ones left out."""
    found = []
    for match in _AMOUNT_TOKEN.finditer(line, start):
        if _FOREIGN_AFTER.match(line[match.end() :]) or _AMT_BEFORE.search(line[: match.start()]):
            continue
        try:
            value = parse_printed_amount(match.group())
        except ParseError:
            continue
        if value is not None:
            found.append((match.group().strip(), value, match.start()))
    return found


def rows_from_text(pages: Sequence[str]) -> list[dict[str, Any]] | None:
    """Every transaction read straight from the PDF text, or None when the text cannot be read
    that way (no dated rows, or a row without an amount): then the model reads the pages.

    Canadian card statements print each transaction as "trans date, posting date, details,
    amount", sometimes with a reference number first (Scotia), pre-tax and tax columns (BMO)
    or a side box after the amount (TD). The row's amount is the one at the position most
    rows have: the last of 3 on BMO, the first on TD.
    """
    layout = read_layout(pages)
    if not layout.rows:
        return None
    parsed = []
    for row in layout.rows:
        match = _ROW_PARTS.match(row.line)
        if match is None:
            return None
        amounts = _row_amounts(row.line, match.start("rest"))
        if not amounts:
            return None
        parsed.append((row, match, amounts))
    usual = Counter(len(amounts) for _, _, amounts in parsed).most_common(1)[0][0]
    transactions = []
    for row, match, amounts in parsed:
        text, value, _ = amounts[min(usual, len(amounts)) - 1]
        details = re.sub(r"\s+", " ", row.line[match.start("rest") : amounts[0][2]]).strip()
        reference = None if _ROW_PARTS.match(row.next_line) else _REFERENCE.match(row.next_line)
        item: dict[str, Any] = {
            "trans_date": match["d1"],
            "posting_date": match["d2"],
            "transaction_number": reference[1] if reference else match["ref"],
            "auth_number": reference[2] if reference else None,
            "description": details or None,
            "card_last4": row.card_last4 or None,
            "pre_tax_amount": None,
            "tax_amount": None,
            "amount": str(value),
            "amount_raw": text,
            "page": row.page,
        }
        transactions.append(item)
    return transactions


def printed_amounts(pages: Sequence[str]) -> set[Decimal]:
    """Every amount printed anywhere in the PDF text, without its sign."""
    return {abs(value) for page in pages for value in TextRow(0, page, "").amounts}


def merge_pages(answers: Sequence[tuple[int, PrintedPage]], pages: Sequence[str]) -> dict[str, Any]:
    """One statement from the per-page answers, in the shape the rest of the app stores."""
    layout = read_layout(pages)
    text = "\n".join(pages)
    summary: dict[str, str | None] = dict.fromkeys(PrintedSummary.model_fields)
    for _, answer in answers:
        for key, value in answer.summary.model_dump().items():
            if summary[key] is None and value is not None and value.strip():
                summary[key] = value
    model_summary = dict(summary)
    # The model sometimes copies a rate chart's balance as a summary value (RBC: "Purchases
    # & Fees ... $3,261.53" as purchases). An amount the text prints only there is dropped.
    chart = rate_chart_amounts(pages)
    for key in SUMMARY_AMOUNT_KEYS:
        try:
            value = parse_printed_amount(summary[key])
        except ParseError:
            continue
        if value is not None and abs(value) in chart:
            summary[key] = None
    from_text = read_summary(pages)
    summary.update(from_text)
    for key in ("statement_date", "period_start", "period_end", "payment_due_date"):
        summary[key] = _header_date(summary[key], text)
    # The statement covers activity up to its statement date. The start is never guessed.
    if summary["period_end"] is None and summary["period_start"] is None:
        summary["period_end"] = summary["statement_date"]
    summary["card_last4"] = last4(summary["card_last4"]) or None

    reference: str | None = None
    for candidate in (summary["statement_date"], summary["period_end"]):
        try:
            parsed = parse_iso_date(candidate)
        except ParseError:
            continue
        if parsed is not None:
            reference = parsed.isoformat()
            break

    transactions: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    used: set[int] = set()
    order: list[float] = []
    # Rows with an amount are matched to the printed lines first. A row without an amount
    # then only gets a line nobody else took: seen with qwen2.5:7b on CIBC, an empty copy of
    # the payment took the payment's line and pushed the real payment out.
    # No card headers but a single card's totals (Scotia): every row is that card.
    # One card on the whole statement: rows printed outside its section (payments before the
    # card header, as on CIBC and Amex) are that card too.
    headed = {row.card_last4 for row in layout.rows if row.card_last4}
    only = next(iter(layout.footers)) if len(layout.footers) == 1 else ""
    if len(headed) == 1:
        only = next(iter(headed))
    default_card = only or summary["card_last4"] or ""
    entries = [
        (page, seq, item)
        for page, answer in answers
        for seq, item in enumerate(answer.transactions)
    ]
    entries.sort(key=lambda entry: _model_amount(entry[2]) is None)
    # "06-07-2021": one row like "06-25-2021" on the statement says which is the month.
    date_order = numeric_date_order(
        value for _, _, item in entries for value in (item.trans_date, item.posting_date)
    )
    placed: dict[tuple[int, int], float] = {}
    for page, seq, item in entries:
        row = {
            **item.model_dump(),
            "page": page,
            "date_reference": reference,
            "date_order": date_order,
        }
        dated = bool(item.trans_date or item.posting_date)
        if is_non_transaction(item.description or "", dated=dated):
            removed.append(row)
            continue
        index = _find_text_row(item, page, layout, used)
        if index is None and layout.rows and _is_copy(item, transactions):
            removed.append({**row, "reason": "a copy of an earlier row"})
            continue
        if index is None and _model_amount(item) is None and layout.rows:
            # No amount and no printed line left for it: a copy of another row or a heading.
            removed.append({**row, "reason": "no amount and no printed line left"})
            continue
        text_row = None
        if index is not None:
            used.add(index)
            text_row = layout.rows[index]
        row["text_index"] = index
        _apply_text(row, item, text_row, bool(layout.rows))
        row["card_last4"] = _card_for(item, page, layout, text_row, default_card)
        transactions.append(row)
        # Printed order; a row not found in the text stays right after the one before it.
        earlier = [v for (p, q), v in placed.items() if p == page and q < seq]
        position = float(index) if index is not None else max(earlier, default=-1.0) + 0.5
        placed[(page, seq)] = position
        order.append(position)
    transactions = [
        row
        for _, _, row in sorted(
            zip(order, range(len(order)), transactions, strict=True),
            key=lambda item: (item[2]["page"], item[0], item[1]),
        )
    ]
    missed = [
        {
            "page": row.page,
            "line": row.line,
            "next_line": row.next_line,
            "card_last4": row.card_last4,
        }
        for i, row in enumerate(layout.rows)
        if i not in used
    ]

    if layout.footers:
        sections = [
            {
                "card_last4": card,
                "total_credits": str(totals["credits"]) if "credits" in totals else None,
                "total_debits": str(totals["debits"]) if "debits" in totals else None,
            }
            for card, totals in layout.footers.items()
        ]
    elif not pages:
        # A scan has no text to read the totals from; the model's copy is all there is.
        sections = [
            {**section.model_dump(), "card_last4": last4(section.card_last4)}
            for _, answer in answers
            for section in answer.section_totals
        ]
    else:
        # The PDF prints no totals per card (TD, CIBC). The model's are never used here:
        # seen with qwen2.5:7b, it returned TD's rewards points (42,981) as a card total.
        sections = []
    return {
        "institution_name": summary["institution"],
        "account_last4": summary["card_last4"],
        "statement_period_start": summary["period_start"],
        "statement_period_end": summary["period_end"],
        "statement_date": summary["statement_date"],
        "payment_due_date": summary["payment_due_date"],
        "currency": summary["currency"],
        "opening_balance": _plain_amount(summary["previous_balance"]),
        "closing_balance": _plain_amount(summary["new_balance"]),
        "credit_limit": _plain_amount(summary["credit_limit"]),
        "available_credit": _plain_amount(summary["available_credit"]),
        "minimum_payment": _plain_amount(summary["minimum_payment"]),
        "summary": summary,
        "summary_from_text": sorted(from_text),
        "summary_model": model_summary,
        "section_totals": sections,
        "transactions": transactions,
        "removed_rows": removed,
        # Printed transaction lines that no answer matched (the model left them out).
        "missed_lines": missed,
        # Recorded for diagnosis only; the row check counts the PDF text instead.
        "rows_detected_in_text": sum(a.rows_detected_in_text or 0 for _, a in answers),
        "rows_returned": sum(a.rows_returned or 0 for _, a in answers),
        "pages_sent": [page for page, _ in answers],
    }


# ------------------------------------------------------------- classification, totals


class CardRow(BaseModel):
    """One transaction. ``amount`` is signed as printed (negative = credit)."""

    model_config = ConfigDict(frozen=True)

    id: str = ""
    line_no: int = 0
    date: dt.date | None = None
    posting_date: dt.date | None = None
    transaction_number: str = ""
    auth_number: str = ""
    description: str = ""
    card_last4: str = ""
    page: int | None = None
    pre_tax: Decimal | None = None
    tax: Decimal | None = None
    amount: Decimal | None = None
    receipts: list[dict[str, str]] = []


class Totals(BaseModel):
    total_pretax: Decimal | None
    total_tax: Decimal | None
    total_debits: Decimal
    total_credits: Decimal


class Balance(BaseModel):
    previous: Decimal | None
    total_credits: Decimal
    total_debits: Decimal
    calculated_closing: Decimal | None
    printed_closing: Decimal | None


class Check(BaseModel):
    """``ok`` is None when the check could not run. ``required``: then a person must look."""

    code: str
    label: str
    ok: bool | None
    message: str
    expected: Decimal | None = None
    actual: Decimal | None = None
    required: bool = False

    @property
    def failed(self) -> bool:
        return self.ok is False or (self.ok is None and self.required)


def classify(amount: Decimal | None) -> Literal["debit", "credit"] | None:
    """The printed sign decides, nothing else."""
    if amount is None:
        return None
    return "credit" if amount < 0 else "debit"


def split_rows(rows: Iterable[CardRow]) -> tuple[list[CardRow], list[CardRow], list[CardRow]]:
    """(debits, credits, rows without an amount)."""
    debits: list[CardRow] = []
    credits: list[CardRow] = []
    unknown: list[CardRow] = []
    for row in rows:
        kind = classify(row.amount)
        (debits if kind == "debit" else credits if kind == "credit" else unknown).append(row)
    return debits, credits, unknown


def _sum(values: Iterable[Decimal | None]) -> Decimal:
    return sum((v for v in values if v is not None), ZERO)


def compute_totals(rows: Iterable[CardRow]) -> Totals:
    debits, credits, _ = split_rows(rows)
    taxed = any(row.tax is not None or row.pre_tax is not None for row in debits)
    return Totals(
        total_pretax=_sum(row.pre_tax for row in debits) if taxed else None,
        total_tax=_sum(row.tax for row in debits) if taxed else None,
        total_debits=_sum(row.amount for row in debits),
        total_credits=-_sum(row.amount for row in credits),
    )


def calculated_closing(previous: Decimal, totals: Totals) -> Decimal:
    """Credits reduce the previous balance; they are never taken off the purchases."""
    return previous - totals.total_credits + totals.total_debits


Parts = list[tuple[str, Decimal]]


def choose_balances(
    previous: Sequence[Decimal], new: Sequence[Decimal], credits: Decimal, debits: Decimal
) -> tuple[Decimal, Decimal] | None:
    """The first (previous, new) pair, in the order given, that the transactions explain:
    previous - credits + debits = new. Only read values are tried; nothing is made up."""
    for before in previous:
        for after in new:
            if _same(before - credits + debits, after):
                return before, after
    return None


def credit_parts(summary: Mapping[str, Decimal | None]) -> Parts | None:
    """The printed numbers that make up the payments total, or None if none is printed.

    "Payments and credits" is already the whole total and is never added to. Only a bare
    "Payments" line is topped up with a negative cash advance or adjustment (BMO prints its
    cashback in the Cash Advance field).
    """
    total = summary.get("payments_and_credits")
    if total is not None:
        return [("Payments and credits", abs(total))]
    payments = summary.get("payments")
    if payments is None:
        return None
    parts = [("Payments", abs(payments))]
    if (other := summary.get("other_credits")) is not None and other != 0:
        parts.append(("Other credits", abs(other)))
    for key, label in (
        ("cash_advances", "Cash advance"),
        ("adjustments", "Adjustments"),
        ("other_charges", "Other charges"),  # Amex: "Plus Other Charges -$10.00"
    ):
        value = summary.get(key)
        if value is not None and value < 0:
            parts.append((label, -value))
    return parts


def debit_parts(summary: Mapping[str, Decimal | None]) -> Parts | None:
    """Printed purchases plus the charges that are printed on their own line."""
    if (base := summary.get("purchases_and_other_charges")) is not None:
        parts = [("Purchases and other charges", base)]
    elif (base := summary.get("net_purchases")) is not None:
        parts = [("Net purchases", base)]
    else:
        return None
    for key, label in (
        ("cash_advances", "Cash advance"),
        ("interest", "Interest"),
        ("fees", "Fees"),
        ("other_charges", "Other charges"),
        ("adjustments", "Adjustments"),
    ):
        value = summary.get(key)
        if value is not None and value > 0:
            parts.append((label, value))
    return parts


def _total(parts: Parts | None) -> Decimal | None:
    return None if parts is None else sum((value for _, value in parts), ZERO)


def expected_credits(summary: Mapping[str, Decimal | None]) -> Decimal | None:
    return _total(credit_parts(summary))


def expected_debits(summary: Mapping[str, Decimal | None]) -> Decimal | None:
    return _total(debit_parts(summary))


def _same(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) < CENT


def _fmt(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def run_checks(
    rows: Sequence[CardRow],
    *,
    previous: Decimal | None,
    printed_closing: Decimal | None,
    summary: Mapping[str, Decimal | None],
    sections: Sequence[Mapping[str, Any]],
    text_rows: int | None,
    rows_from_ocr: bool = False,
) -> list[Check]:
    """The five checks, always in the same order. ``rows_from_ocr``: the row count comes
    from OCR, which can join or split lines, so a different count asks for a look instead
    of failing."""
    totals = compute_totals(rows)
    missing = [row.line_no for row in rows if row.amount is None]
    return [
        _closing_check(totals, previous, printed_closing, bool(missing)),
        _total_check("debits_ok", "Purchases", totals.total_debits, debit_parts(summary)),
        _total_check("credits_ok", "Payments", totals.total_credits, credit_parts(summary)),
        _rows_check(len(rows), text_rows, missing, rows_from_ocr),
        _section_check(rows, sections),
    ]


def _closing_check(
    totals: Totals, previous: Decimal | None, printed: Decimal | None, missing: bool
) -> Check:
    label = "Closing balance"
    if previous is None or printed is None or missing:
        why = "a transaction has no amount" if missing else "a printed balance is missing"
        message = f"The closing balance cannot be checked because {why}."
        return Check(code="closing_ok", label=label, ok=None, message=message, required=True)
    actual = calculated_closing(previous, totals)
    ok = _same(actual, printed)
    message = f"Calculated closing {_fmt(actual)}, statement shows {_fmt(printed)}" + (
        "." if ok else f" (difference {_fmt(printed - actual)})."
    )
    return Check(
        code="closing_ok", label=label, ok=ok, message=message, expected=printed, actual=actual
    )


def _total_check(code: str, label: str, actual: Decimal, parts: Parts | None) -> Check:
    expected = _total(parts)
    if parts is None or expected is None:
        message = f"The statement prints no {label.lower()} total."
        return Check(code=code, label=f"{label} total", ok=None, message=message, actual=actual)
    ok = _same(actual, expected)
    # Say where the number comes from, so a sum is never mistaken for a printed figure.
    if len(parts) == 1:
        source = f"statement shows {_fmt(expected)}"
    else:
        joined = " + ".join(f"{name} {_fmt(value)}" for name, value in parts)
        source = f"statement: {joined} = {_fmt(expected)}"
    message = f"{label} add up to {_fmt(actual)}; {source}" + (
        "." if ok else f" (difference {_fmt(expected - actual)})."
    )
    return Check(
        code=code, label=f"{label} total", ok=ok, message=message, expected=expected, actual=actual
    )


def _rows_check(
    count: int, text_rows: int | None, missing: Sequence[int], from_ocr: bool = False
) -> Check:
    label = "All rows extracted"
    if missing:
        numbers = ", ".join(str(n) for n in missing)
        message = f"No amount on line {numbers}."
        if text_rows is not None and text_rows != count:
            message += f" {count} rows extracted, {text_rows} rows printed in the PDF."
        return Check(code="rows_ok", label=label, ok=False, message=message)
    if text_rows is None:
        message = "The rows cannot be counted in this document (scan or unknown layout)."
        return Check(code="rows_ok", label=label, ok=None, message=message, required=True)
    if from_ocr and count != text_rows:
        message = (
            f"{count} rows extracted; OCR sees {text_rows} transaction lines. OCR can join or "
            "split lines, so compare the rows with the image."
        )
        return Check(code="rows_ok", label=label, ok=None, message=message, required=True)
    message = f"{count} rows extracted, {text_rows} rows printed in the PDF."
    return Check(
        code="rows_ok",
        label=label,
        ok=count == text_rows,
        message=message,
        expected=Decimal(text_rows),
        actual=Decimal(count),
    )


def _section_check(rows: Sequence[CardRow], sections: Sequence[Mapping[str, Any]]) -> Check:
    label = "Totals per card"
    problems: list[str] = []
    compared = 0
    for section in sections:
        card = str(section.get("card_last4") or "")
        own = compute_totals(row for row in rows if row.card_last4 == card)
        for key, word in (("total_credits", "credits"), ("total_debits", "debits")):
            try:
                printed = parse_printed_amount(section.get(key))
            except ParseError:
                problems.append(f"card {card} {word} total is unreadable")
                continue
            if printed is None:
                continue
            compared += 1
            actual = own.total_credits if word == "credits" else own.total_debits
            if not _same(actual, abs(printed)):
                problems.append(f"card {card} {word} {_fmt(actual)}, printed {_fmt(abs(printed))}")
    if problems:
        message = f"Does not match: {'; '.join(problems)}."
        return Check(code="section_ok", label=label, ok=False, message=message)
    if not compared:
        message = "The statement prints no totals per card."
        return Check(code="section_ok", label=label, ok=None, message=message)
    message = f"All {compared} printed card totals match."
    return Check(code="section_ok", label=label, ok=True, message=message)
