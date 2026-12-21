"""Bank account statements: everything decided by code, not by the model.

A bank prints the account balance after some or all of its rows. Between two printed
balances the rows must explain the change: deposits raise the balance, withdrawals lower it
(an overdraft or a line of credit is a negative balance, "-200,750.69" or "67475.70-").
So debit or credit is worked out from the printed balances, not taken from the model or a
keyword: for each stretch of rows between two balances, code looks for the split into
withdrawals and deposits that adds up to the change. The column a row was printed in, when
known, only decides between splits that add up equally well. A stretch that no split
explains is left as read and flagged, and the balance checks report it.

Rows come from the PDF text when its lines have the usual shape (date, description,
amount, balance). Scans and other layouts go to the model page by page; it only copies what
is printed and this module does the rest. Pure Python, no Django, no model calls.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from . import statement_processor as card
from .bank_layout import DESCRIPTION_ONLY
from .parsing import (
    ParseError,
    numeric_date_order,
    parse_printed_amount,
    parse_printed_date,
    year_for,
)

ZERO = Decimal("0.00")
Direction = Literal["debit", "credit"]

# A stretch of more rows than this between two printed balances is not searched (2^n splits).
MAX_GROUP = 16

# ------------------------------------------------------------- what the model returns


class _Printed(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class BankSummary(_Printed):
    institution: str | None = None
    account_holder: str | None = None
    account_last4: str | None = None
    currency: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    opening_balance: str | None = None
    closing_balance: str | None = None
    total_debits: str | None = None
    total_credits: str | None = None
    debit_count: int | None = None
    credit_count: int | None = None


class BankPrintedRow(_Printed):
    date: str | None = None
    description: str | None = None
    withdrawal: str | None = None
    deposit: str | None = None
    balance: str | None = None


class BankPage(_Printed):
    """One page of a bank statement, exactly as printed."""

    summary: BankSummary = BankSummary()
    transactions: list[BankPrintedRow] = []


# ------------------------------------------------------------------- one row


@dataclass
class BankRow:
    date: str | None  # as printed; may be blank when the bank prints a day's date once
    description: str
    amount: Decimal | None  # without sign
    balance: Decimal | None
    page: int | None = None
    column: Direction | None = None  # the column it was printed in, when known
    direction: Direction | None = None
    decided_by: Literal["balance", "column", ""] = ""
    unsure: bool = False
    not_in_text: bool = False
    balance_ignored: bool = False
    unbalanced: bool = False  # in a stretch no split of the rows explains
    source: Literal["text", "model"] = "text"


@dataclass
class Anchor:
    """A balance-only line: opening balance, balance forward, closing balance."""

    kind: Literal["opening", "closing", "forward"]
    balance: Decimal
    position: int  # index of the next transaction row
    date: str | None = None  # as printed
    page: int | None = None


@dataclass
class ReadStatement:
    rows: list[BankRow]
    anchors: list[Anchor] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    # Per page: lines inside the transaction list with amounts that were not understood.
    unread: dict[int, int] = field(default_factory=dict)


_OPENING = re.compile(
    r"(?:opening|previous|beginning|starting)\s*balance|balance\s*(?:brought\s*)?forward", re.I
)
_CLOSING = re.compile(r"(?:closing|ending|new)\s*balance", re.I)
_TOTALS = re.compile(r"totals?\b|number\s*of|no\.\s*of", re.I)
_CLOSING_TOTALS = re.compile(r"closing\s*totals?", re.I)
_HEADER = re.compile(r"\bdescription\b|\bparticulars\b|\bdetails\b", re.I)
_NOT_DESCRIPTION = re.compile(
    r"^\(?continued\)?$|page\s*\d+\s*of\s*\d+|copyright|©|www\.|https?:|^[●•▪]"
    r"|^no\.\s*amount$",
    re.I,
)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DATE_START = re.compile(
    rf"^({_MONTH}\s?\d{{1,2}}(?:,?\s?\d{{4}})?|\d{{1,2}}\s?{_MONTH}(?:\s?\d{{4}})?"
    r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}-\d{2}-\d{2})(?=\s|$)",
    re.I,
)
_MONEY_TOKEN = re.compile(r"^[-+]?\(?\$?-?\(?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?-?$")
_DASHES = frozenset({"-", "\u2013", "\u2014"})  # hyphen, en dash, em dash
# A row whose date comes after its amount and before the balance (TD):
# "AMEX 9308134312 MSP 22.01JUN02", "TAX PYT FEE 4.00 JUN02 20,528.92OD",
# "BALANCE FORWARD MAY30 13,692.80OD". "OD" marks an overdrawn (negative) balance. The
# deposit column ends where the date column starts, so a deposit touches the date and a
# withdrawal has a space before it; the printed balances still decide (``settle``).
_PLAIN_MONEY = r"(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"
_DATE_LAST = re.compile(
    rf"^(?P<description>.*?)\s*(?:(?P<amount>{_PLAIN_MONEY})(?P<gap>\s?))?"
    r"(?P<date>(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d{2})"
    rf"(?:\s+(?P<balance>{_PLAIN_MONEY})(?P<od>OD)?)?(?:\s+(?P<tail>\S.*))?$"
)
# Where a statement's list ends and its page footer starts (TD: "0 CHQS ENCLOSED").
_LIST_END = re.compile(r"\bchqs?\s+enclosed\b|\bnext\s+statement\s+date\b", re.I)


def _date_last(line: str) -> str:
    """A date-after-amount row (``_DATE_LAST``) in the usual shape, date first:
    "JUN02 TAX PYT FEE 4.00 - -20,528.92". Other lines are returned unchanged."""
    if _DATE_START.match(line):
        return line
    match = _DATE_LAST.match(line)
    if not match or not (match["amount"] or match["balance"]):
        return line
    if match["tail"] and (not match["amount"] or match["balance"] or _money(match["tail"])):
        return line  # something after the date that is not a page artefact
    description = match["description"].strip()
    balance = "-"
    if match["balance"]:
        balance = ("-" if match["od"] else "") + match["balance"]
    if not match["amount"]:
        return f"{match['date']} {description} {balance}"
    withdrawal, deposit = (match["amount"], "-") if match["gap"] else ("-", match["amount"])
    return f"{match['date']} {description} {withdrawal} {deposit} {balance}"


def _money(token: str) -> Decimal | None:
    if not _MONEY_TOKEN.match(token):
        return None
    try:
        return parse_printed_amount(token)
    except ParseError:
        return None


def _trailing(text: str) -> tuple[str, list[Decimal | None]]:
    """The description and the amount columns at the end of a line ("-" = empty column)."""
    tokens = text.split()
    slots: list[Decimal | None] = []
    while tokens and len(slots) < 3:
        token = tokens[-1]
        if token in _DASHES:
            slots.insert(0, None)
        elif (amount := _money(token)) is not None:
            slots.insert(0, amount)
        else:
            break
        tokens.pop()
    if not any(slot is not None for slot in slots):
        return text.strip(), []
    # Three amounts and no empty column: the first belongs to the description ("@ 1.25").
    if len(slots) == 3 and all(slot is not None and slot != 0 for slot in slots):
        tokens.append(text.split()[len(tokens)])
        slots = slots[1:]
    return " ".join(tokens), slots


def _is_header(line: str) -> bool:
    return bool(re.search(r"balance", line, re.I) and _HEADER.search(line))


def _row_from_slots(
    date: str | None, description: str, slots: list[Decimal | None], page: int
) -> BankRow | Anchor | None:
    """One line's amounts: [amount], [amount, balance] or [withdrawal, deposit, balance]."""
    label_open = _OPENING.search(description)
    label_close = _CLOSING.search(description)
    numbers = [slot for slot in slots if slot is not None]
    if (label_open or label_close) and len(numbers) == 1 and slots[-1] is not None:
        kind: Literal["opening", "closing", "forward"] = (
            "closing"
            if label_close
            else "forward"
            if re.search("forward", description, re.I)
            else "opening"
        )
        return Anchor(kind, numbers[-1], 0, date, page)
    column: Direction | None = None
    amount: Decimal | None
    balance: Decimal | None = None
    if len(slots) == 3:
        withdrawal, deposit, balance = slots
        if withdrawal and not deposit:
            column, amount = "debit", withdrawal
        elif deposit and not withdrawal:
            column, amount = "credit", deposit
        else:
            return None
    elif len(slots) == 2:
        amount, balance = slots
        if amount is None:
            return None
    else:
        amount = slots[0]
    if amount is None:
        return None
    if amount < 0 and column is None:
        column = "debit"  # printed with a minus in a single amount column
    return BankRow(date, description, abs(amount), balance, page, column)


def rows_from_text(pages: Sequence[str]) -> ReadStatement | None:
    """The statement's rows from the PDF text, or None when no line has the row shape.

    A row is a line that ends in its amounts. Inside the transaction list (after its column
    header or a dated row) a row may have no date: the bank prints each day's date once.
    Lines without amounts continue the description of the row above.
    """
    rows: list[BankRow] = []
    anchors: list[Anchor] = []
    undated_single: list[BankRow] = []
    totals: dict[str, Decimal] = {}
    unread: dict[int, int] = {}
    for number, page in enumerate(pages, 1):
        in_table = False
        last: BankRow | None = None
        extra = 0  # continuation lines added to ``last``
        added: list[tuple[BankRow, str]] = []
        for raw_line in page.splitlines():
            text_only = raw_line.startswith(DESCRIPTION_ONLY)
            line = raw_line.replace(DESCRIPTION_ONLY, "").strip()
            line = line if text_only else _date_last(line)
            if not line:
                continue
            if _is_header(line):
                in_table, last = True, None
                continue
            if in_table and _LIST_END.search(line):
                in_table, last = False, None
                continue
            match = _DATE_START.match(line)
            rest = line[match.end() :] if match else line
            description, slots = (rest, []) if text_only else _trailing(rest)
            if not slots:
                if (
                    in_table
                    and last is not None
                    and extra < 3
                    and not _NOT_DESCRIPTION.search(line)
                ):
                    last.description = f"{last.description} {line}".strip()
                    added.append((last, line))
                    extra += 1
                continue
            if not (match or in_table):
                continue
            in_table = True
            if _TOTALS.search(description):
                numbers = [slot for slot in slots if slot is not None]
                if _CLOSING_TOTALS.search(description) and len(numbers) == 2:
                    totals["total_debits"], totals["total_credits"] = map(abs, numbers)
                if _CLOSING_TOTALS.search(description):
                    in_table = False  # the list ends; cheque images may follow
                last = None
                continue
            item = _row_from_slots(match[1] if match else None, description, slots, number)
            if item is None:
                unread[number] = unread.get(number, 0) + 1
                last = None
                continue
            if isinstance(item, Anchor):
                item.position = len(rows)
                anchors.append(item)
                last = None
                if item.kind == "closing":
                    in_table = False
                continue
            if not item.description and added and added[-1][0] is last and last is not None:
                # The description was printed on the line above (a wrapped first column).
                row, text = added.pop()
                row.description = row.description[: -len(text)].strip()
                item.description = text
            rows.append(item)
            if item.date is None and item.balance is None and len(slots) == 1:
                undated_single.append(item)
            last, extra = item, 0
        # After a page's last row, only one line can still be its description.
        if last is not None and extra > 1:
            for row, text in added[-(extra - 1) :]:
                row.description = row.description[: -len(text)].strip()
    if not rows:
        return None
    # An undated line with a single amount is a row only when dated rows also go without a
    # balance; otherwise it is a note under the list ("Monthly fee: $200.00").
    if undated_single and all(row.balance is not None for row in rows if row.date):
        rows = [row for row in rows if not any(row is other for other in undated_single)]
        for anchor in anchors:
            anchor.position = min(anchor.position, len(rows))
    return ReadStatement(rows, anchors, dict(totals), unread)


# ------------------------------------------------------------------- summary


def _bank_patterns() -> list[tuple[str, re.Pattern[str]]]:
    from document_intake.conf import intake_settings

    return card.label_patterns(intake_settings.BANK_SUMMARY_LABELS)


_SHORT_PERIOD = re.compile(
    r"([A-Za-z]{3,9}\.?\s?\d{1,2})\s*(?:to|-)\s*([A-Za-z]{3,9}\.?\s?\d{1,2},?\s?(\d{4}))", re.I
)
_PERIOD_ENDING = re.compile(
    r"period\s*ending\s*:?\s*([A-Za-z]{3,9}\.?\s?\d{1,2},?\s?\d{4}|\d{1,2}/\d{1,2}/\d{4})", re.I
)
# A bank account number with its dashes ("#37101988-088", "10-70908", "123-456-789").
# "MAY 30/25 - JUN 30/25" (TD: two-digit years).
_SLASH_YEAR_PERIOD = re.compile(
    r"\b([A-Za-z]{3}\.?\s?\d{1,2})/(\d{2})\s*(?:to|-)\s*([A-Za-z]{3}\.?\s?\d{1,2})/(\d{2})\b"
)
_ACCOUNT = re.compile(
    r"account\s*(?:number|no\.?|#)\s*:?\s*#?(\d+(?:[ -]\d+){0,4})(?![\d,.])", re.I
)
_COUNT = re.compile(r"\((\d{1,4})\)")


def read_summary(pages: Sequence[str], row_lines: set[str] | None = None) -> dict[str, Any]:
    """Values printed next to their label: balances, totals, period and account.

    Opening balance: its first appearance. Closing balance and totals: their last one
    (Scotia prints running totals at the foot of every page). Transaction lines are skipped.
    """
    patterns = _bank_patterns()
    found: dict[str, Any] = {}
    skip = row_lines or set()
    for page in pages:
        for line in page.splitlines():
            if line.strip() in skip:
                continue
            pairs = card.summary_on_line(line, patterns)
            for key, value in pairs:
                if key == "opening_balance":
                    found.setdefault(key, value)
                else:
                    found[key] = value
                count = _COUNT.search(line)
                if key in ("total_debits", "total_credits") and len(pairs) == 1 and count:
                    found[key.replace("total_", "count_")] = int(count[1])
    general = card.read_summary(pages)
    if account := _account_last4(pages, general.get("card_last4")):
        found["account_last4"] = account
    if general.get("period_start"):
        found["period_start"], found["period_end"] = general["period_start"], general["period_end"]
    else:
        for page in pages:
            for line in page.splitlines():
                if "period_end" not in found and (match := _SHORT_PERIOD.search(line)):
                    found["period_start"] = f"{match[1]}, {match[3]}"
                    found["period_end"] = match[2]
                if "period_end" not in found and (match := _PERIOD_ENDING.search(line)):
                    found["period_end"] = match[1]
                if "period_end" not in found and (match := _SLASH_YEAR_PERIOD.search(line)):
                    found["period_start"] = f"{match[1]}, 20{match[2]}"
                    found["period_end"] = f"{match[3]}, 20{match[4]}"
    return found


def _account_last4(pages: Sequence[str], labelled: str | None = None) -> str | None:
    """The end of the account number printed after, or under, its label. ``labelled`` is
    the number the card statement reader found, used when nothing better is."""
    if number := _account_over_two_lines(pages):
        return number[-4:]
    for page in pages:
        if match := _ACCOUNT.search(_ISO_DATE.sub(" ", page)):
            return re.sub(r"\D", "", match[1])[-4:]
    number = _account_in_table(pages) or _long_account_in_table(pages)
    return number[-4:] if number else labelled


_ACCOUNT_LABEL = re.compile(r"account\s*(?:number|no\.?|#)", re.I)
_ISO_DATE = re.compile(r"(?<![\d-])(?:19|20)\d{2}-[01]\d-[0-3]\d(?![\d-])")
_PHONE = re.compile(r"(?:1-)?\d{3}-\d{3}-\d{4}")
_CUT_NUMBER = re.compile(r"(?<![\d/-])(\d{2,6}(?:-\d{2,6})*)-\s*$")
_LONG_NUMBER = re.compile(r"(?<![\d/-])\d{2,6}(?:-\d{1,7}){2,}(?![\d/-])")
_REST_OF_NUMBER = re.compile(r"(?<![\d/-])\d{2,7}(?:-\d{1,7})+(?![\d/-])|^\s*\d{4,12}\s*$")


def _near_account_label(pages: Sequence[str]) -> Iterator[list[str]]:
    """What follows each "Account number" label: the rest of its line and the next four,
    without dates, up to the transaction list."""
    for page in pages:
        lines = page.splitlines()
        for index, line in enumerate(lines):
            if (label := _ACCOUNT_LABEL.search(line)) is None:
                continue
            block = [line[label.end() :]]
            for below in lines[index + 1 : index + 5]:
                if _is_header(below):
                    break
                block.append(below)
            yield [_ISO_DATE.sub(" ", text) for text in block]


def _account_over_two_lines(pages: Sequence[str]) -> str | None:
    """A number cut at a dash by a narrow box: "00005-" and, below it, "123-456-7"."""
    for block in _near_account_label(pages):
        for index, line in enumerate(block):
            if (start := _CUT_NUMBER.search(line)) is None:
                continue
            for below in block[index + 1 : index + 3]:
                rest = _REST_OF_NUMBER.search(below)
                if rest and not _PHONE.fullmatch(rest[0]):
                    return re.sub(r"\D", "", start[1] + rest[0])
    return None


def _long_account_in_table(pages: Sequence[str]) -> str | None:
    """A number with two dashes or more under its label ("00005-123-456-7")."""
    for block in _near_account_label(pages):
        for line in block:
            for match in _LONG_NUMBER.finditer(line):
                digits = re.sub(r"\D", "", match[0])
                if len(digits) >= 7 and not _PHONE.fullmatch(match[0]):
                    return digits
    return None


_COUNT_LABELS = {
    "count_debits": r"(?:withdrawals?|debits?|cheques?|checks?)",
    "count_credits": r"(?:deposits?|credits?)",
}


def _count_printed(count: int, label: str, text: str) -> bool:
    """Whether a line prints ``count`` as the number of withdrawals or deposits:
    "Total deposits & credits (4)", "Number of withdrawals: 13", "13 debits",
    "Deposits 4 1,442.61". A day, an amount or a cheque number is not one."""
    number = rf"(?<![\d,./-]){count}(?![\d/-]|[.,]\d)"
    word = rf"\b{label}\b"
    forms = (
        rf"{word}.*\(\s*{count}\s*\)",
        rf"\b(?:total|number|no\.|count)\b.*{word}.*{number}",
        rf"^\W*{number}\s+(?:total\s+)?{word}",
        rf"{word}\W+{number}\s+[-+]?\s*\$?\s*[\d,]+\.\d{{2}}",
    )
    return any(re.search(form, line, re.I) for line in text.splitlines() for form in forms)


def check_model_summary(summary: Mapping[str, Any], pages: Sequence[str]) -> dict[str, Any]:
    """The model's summary without what the page's own text does not bear out.

    Seen on the server: an account number that is not on the statement, and numbers of
    withdrawals and deposits on a statement that prints none. A count is kept only when
    the text prints it. The account number next to its label wins over the model's; a
    number found nowhere in the text is left blank. Without any text the account number
    cannot be checked and stays.
    """
    checked = dict(summary)
    text = "\n".join(pages)
    for key, label in _COUNT_LABELS.items():
        count = checked.get(key)
        if count is not None and not _count_printed(count, label, text):
            del checked[key]
    if text.strip() and (digits := card.last4(checked.get("account_last4"))):
        labelled = card.last4(_account_last4(pages))
        # The four digits at the end of a printed number, dashes or spaces between them.
        ending = "[ -]?".join(digits) + r"(?!-?\d|[.,]\d)"
        if labelled:
            checked["account_last4"] = labelled
        elif not re.search(ending, text):
            del checked["account_last4"]
    return checked


_ACCOUNT_HEADING = re.compile(r"account\s*(?:number|no\.?|#)(?!\s*:?\s*#?\d)", re.I)
_DASHED_NUMBER = re.compile(r"(?<![\d/-])\d{2,6}-\d{4,}(?![\d/-])")


def _account_in_table(pages: Sequence[str]) -> str | None:
    """The account number printed under an "Account No." heading (TD prints it in a box):
    "Branch No. Account No. MAY 30/25 - JUN 30/25", then a few lines below, before the
    transaction list, "1868 1868-5227405 EVERY DAY B". Only a dashed number counts, so a
    branch or page number is not taken."""
    for page in pages:
        lines = page.splitlines()
        for index, line in enumerate(lines):
            if not _ACCOUNT_HEADING.search(line):
                continue
            for below in lines[index + 1 : index + 5]:
                if _is_header(below):
                    break
                if match := _DASHED_NUMBER.search(below):
                    return re.sub(r"\D", "", match[0])
    return None


def to_date(
    value: str | None, reference: dt.date | None, order: str | None = None
) -> dt.date | None:
    """A printed date: "Jan03", "02 Jan", "Sep 29", "07/02/2023", "06-01-2021", "0102"
    (Scotia: MMDD), "2026-01-03". A missing year comes from ``reference``; ``order`` says
    whether "07/02" is day or month first (see ``numeric_date_order``). None when it cannot
    be read."""
    text = (value or "").strip()
    if not text:
        return None
    if match := re.fullmatch(r"(\d{2})(\d{2})", text):
        try:
            return year_for(int(match[1]), int(match[2]), reference)
        except ParseError:
            return None
    try:
        return parse_printed_date(text, reference, order)
    except ParseError:
        return None


def period_dates(summary: Mapping[str, Any]) -> tuple[dt.date | None, dt.date | None]:
    end = to_date(summary.get("period_end"), None)
    start = to_date(summary.get("period_start"), end)
    if start and end and start > end:
        start = start.replace(year=start.year - 1) if start.month > end.month else None
    return start, end


# ------------------------------------------------------------------- dates


def fill_dates(rows: Sequence[BankRow]) -> None:
    """Rows without a printed date share a neighbour's.

    Most banks print a day's date on its first row (RBC, CIBC): later rows take it. Some
    print it with the balance on the day's last row (Scotia): earlier rows take it. That is
    recognised when every dated row has a balance and some undated row does not.
    """
    dated = [row for row in rows if row.date]
    undated = [row for row in rows if not row.date]
    if not dated or not undated:
        return
    backward = all(row.balance is not None for row in dated) and any(
        row.balance is None for row in undated
    )
    order = list(reversed(rows)) if backward else list(rows)
    current: str | None = None
    for row in order:
        if row.date:
            current = row.date
        elif current:
            row.date = current
    # Rows before the first date (forward) or after the last one (backward) keep the
    # nearest date on the other side.
    current = None
    for row in reversed(order):
        if row.date:
            current = row.date
        elif current:
            row.date = current


# ------------------------------------------------------------------- balances


@dataclass
class Settlement:
    groups: int = 0
    by_balance: int = 0
    unbalanced: int = 0  # stretches no split of the rows explains
    unsure_rows: int = 0


def _splits(amounts: Sequence[Decimal], change: Decimal) -> list[frozenset[int]]:
    """Every set of positions that, as deposits, makes the amounts add up to ``change``."""
    total = sum(amounts, ZERO)
    target = (change + total) / 2  # deposits - withdrawals = change
    found = []
    positions = range(len(amounts))
    for size in range(len(amounts) + 1):
        for chosen in combinations(positions, size):
            if sum((amounts[i] for i in chosen), ZERO) == target:
                found.append(frozenset(chosen))
    return found


def _decide(rows: list[BankRow], indexes: list[int], change: Decimal) -> bool:
    """Directions for one stretch of rows; False when no split adds up."""
    live = [i for i in indexes if rows[i].amount]
    for i in indexes:
        if not rows[i].amount:  # 0.00 moves nothing
            rows[i].direction = rows[i].column or "debit"
    if any(rows[i].amount is None for i in indexes):
        return False
    if len(live) > MAX_GROUP:
        # Too many rows to try every split (TD prints a balance once a day). The printed
        # columns are accepted when they add up to the balances exactly.
        if any(rows[i].column is None for i in live):
            return False
        moved = sum(
            ((rows[i].amount or ZERO) * (1 if rows[i].column == "credit" else -1) for i in live),
            ZERO,
        )
        if moved != change:
            return False
        for i in live:
            rows[i].direction, rows[i].decided_by = rows[i].column, "column"
        return True
    amounts = [rows[i].amount or ZERO for i in live]
    splits = _splits(amounts, change)
    if not splits:
        return False

    def agreement(split: frozenset[int]) -> int:
        return sum(
            1 for p, i in enumerate(live) if rows[i].column == ("credit" if p in split else "debit")
        )

    best = max(splits, key=agreement)
    tied = [split for split in splits if agreement(split) == agreement(best)]
    for p, i in enumerate(live):
        row = rows[i]
        credit_in = [p in split for split in splits]
        if all(credit_in) or not any(credit_in):
            row.direction, row.decided_by = ("credit" if credit_in[0] else "debit"), "balance"
            continue
        # Several splits add up (equal amounts in and out): the printed column decides.
        row.direction = "credit" if p in best else "debit"
        if len(tied) == 1 and row.column is not None:
            row.decided_by = "column"
        else:
            row.unsure = True
    return True


def settle(
    rows: list[BankRow], anchors: Sequence[Anchor], opening: Decimal | None, closing: Decimal | None
) -> Settlement:
    """Set each row's direction from the balances printed around it."""
    for row in rows:  # a statement can be settled again after pages were read anew
        row.direction, row.decided_by, row.unsure, row.unbalanced = None, "", False, False
    result = Settlement()
    starts = {anchor.position: anchor.balance for anchor in anchors if anchor.kind != "closing"}
    start = opening
    group: list[int] = []

    def close_group(end: Decimal) -> None:
        nonlocal group
        if group and start is not None:
            result.groups += 1
            if _decide(rows, group, end - start):
                result.by_balance += 1
            else:
                result.unbalanced += 1
                for i in group:
                    rows[i].unbalanced = True
        group = []

    for i, row in enumerate(rows):
        if i in starts and not group:
            start = starts[i]  # balance forward at the top of a page
        elif i in starts and start is not None:
            close_group(starts[i])
            start = starts[i]
        group.append(i)
        if row.balance is not None:
            close_group(row.balance)
            start = row.balance
    if group and closing is not None:
        close_group(closing)
    for row in rows:
        if row.direction is None:
            row.direction = row.column or "debit"
            row.unsure = row.column is None or row.unsure
        if row.decided_by == "" and not row.unsure and row.column is not None:
            row.unsure = True  # a printed column that no balance confirms
        result.unsure_rows += row.unsure
    return result


InText = Callable[[Decimal], bool]


def text_amounts(text: str) -> InText | None:
    """A test for "is this amount printed in the text?" (PDF text or OCR), or None without
    text. OCR reads a dotted column line as other marks ("922:68", "922 68", "66473)\\65"),
    or drops the point ("46138"), so up to three other marks count as the decimal point;
    thousands commas are optional."""
    if not text.strip():
        return None
    plain = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    cache: dict[Decimal, bool] = {}

    def has(amount: Decimal) -> bool:
        key = abs(amount)
        if key not in cache:
            whole, cents = f"{key:.2f}".split(".")
            pattern = rf"(?<![\d.,]){whole}[^\d\n]{{0,3}}{cents}(?!\d)"
            cache[key] = re.search(pattern, plain) is not None
        return cache[key]

    return has


def drop_copied_balances(rows: Sequence[BankRow], opening: Decimal | None) -> None:
    """Balances the model put on rows where none is printed.

    Seen on an RBC scan: the opening balance copied onto every row without its own. A row
    cannot leave the balance where it was. (A balance OCR did not read is kept: OCR misses
    many numbers on a poor scan, and a misread balance shows up as a stretch that does not
    add up.)
    """
    previous = opening
    moved = False
    for row in rows:
        moved = moved or bool(row.amount)
        if row.balance is None:
            continue
        if row.source == "model" and previous is not None and row.balance == previous and moved:
            row.balance, row.balance_ignored = None, True
            continue
        previous, moved = row.balance, False


# ------------------------------------------------------------------- model pages


def _only_text(item: BankPrintedRow) -> bool:
    """Nothing but a description: no date, amount or balance written at all (an amount the
    model wrote but that cannot be read is not nothing)."""
    return not any(
        (value or "").strip() for value in (item.date, item.withdrawal, item.deposit, item.balance)
    )


def rows_from_pages(answers: Sequence[tuple[int, BankPage]]) -> ReadStatement:
    """Rows and balance-only lines copied by the model, page by page.

    A line with only text, right after a row on the same page, is that row's description
    going on ("602587600000 00001", "CHASE PAYMENTECH" under a Scotiabank deposit): the
    model sometimes copies it as a row of its own, which would count as a transaction.
    """
    rows: list[BankRow] = []
    anchors: list[Anchor] = []
    for number, page in answers:
        last: BankRow | None = None  # the row the previous line copied, on this page
        for item in page.transactions:
            description = (item.description or "").strip()
            if last is not None and description and _only_text(item):
                last.description = f"{last.description} {description}".strip()
                continue
            last = None
            withdrawal, deposit = _printed(item.withdrawal), _printed(item.deposit)
            balance = _printed(item.balance)
            if withdrawal is None and deposit is None:
                if balance is not None:
                    kind: Literal["opening", "closing", "forward"] = (
                        "closing"
                        if _CLOSING.search(description)
                        else "forward"
                        if re.search("forward", description, re.I)
                        else "opening"
                    )
                    anchors.append(
                        Anchor(kind, balance, len(rows), (item.date or "").strip() or None, number)
                    )
                    continue
                if _TOTALS.search(description) or not description:
                    continue
            if _TOTALS.search(description) and balance is None:
                continue  # TOTAL AMOUNT - DEBITS and the like
            column: Direction | None = None
            amount = None
            if withdrawal and not deposit:
                column, amount = "debit", withdrawal
            elif deposit and not withdrawal:
                column, amount = "credit", deposit
            elif withdrawal is not None or deposit is not None:
                amount = withdrawal or deposit
            row = BankRow(
                (item.date or "").strip() or None,
                description,
                None if amount is None else abs(amount),
                balance,
                number,
                column,
                source="model",
            )
            rows.append(row)
            last = row
    return ReadStatement(rows, anchors)


def replace_pages(text: ReadStatement, model: ReadStatement, pages: Iterable[int]) -> ReadStatement:
    """The text reading with the given pages taken from the model's reading instead.

    Balance lines go with their page, so each page brings its own balance forward. The
    text's summary wins; the model's fills what the text does not label.
    """
    chosen = set(pages)

    def by_page(statement: ReadStatement) -> dict[int, tuple[list[BankRow], list[Anchor]]]:
        found: dict[int, tuple[list[BankRow], list[Anchor]]] = {}
        first: dict[int, int] = {}
        for index, row in enumerate(statement.rows):
            number = row.page or 0
            first.setdefault(number, index)
            found.setdefault(number, ([], []))[0].append(row)
        for anchor in statement.anchors:
            number = anchor.page or 0
            local = anchor.position - first.get(number, anchor.position)
            found.setdefault(number, ([], []))[1].append(
                Anchor(anchor.kind, anchor.balance, max(local, 0), anchor.date, anchor.page)
            )
        return found

    from_text, from_model = by_page(text), by_page(model)
    rows: list[BankRow] = []
    anchors: list[Anchor] = []
    for number in sorted(set(from_text) | set(from_model)):
        source = from_model if number in chosen else from_text
        page_rows, page_anchors = source.get(number, ([], []))
        base = len(rows)
        anchors += [
            Anchor(a.kind, a.balance, base + a.position, a.date, a.page) for a in page_anchors
        ]
        rows += page_rows
    unread = {page: count for page, count in text.unread.items() if page not in chosen}
    return ReadStatement(rows, anchors, {**model.summary, **text.summary}, unread)


def _printed(value: str | None) -> Decimal | None:
    try:
        return parse_printed_amount(value)
    except ParseError:
        return None


def model_summary(answers: Sequence[tuple[int, BankPage]]) -> dict[str, Any]:
    """Opening and period: the first page that prints them; closing and totals: the last."""
    found: dict[str, Any] = {}
    for _, page in answers:
        for key, value in page.summary.model_dump().items():
            if value in (None, ""):
                continue
            if key in (
                "closing_balance",
                "total_debits",
                "total_credits",
                "debit_count",
                "credit_count",
            ):
                found[key] = value
            else:
                found.setdefault(key, value)
    for old, new in (("debit_count", "count_debits"), ("credit_count", "count_credits")):
        if old in found:
            found[new] = found.pop(old)
    return found


# ------------------------------------------------------------------- result


def amount(value: Any) -> Decimal | None:
    """A stored or printed amount; None when blank or unreadable."""
    if isinstance(value, Decimal):
        return value
    return _printed(None if value is None else str(value))


def choose_balances(
    statement: ReadStatement, summary: Mapping[str, Any]
) -> tuple[Decimal | None, Decimal | None]:
    """Opening: the printed summary, else the list's opening line. Closing: the summary,
    else the list's closing line, else the last balance printed in the list."""
    opening = amount(summary.get("opening_balance"))
    starts = [a for a in statement.anchors if a.kind != "closing" and a.position == 0]
    if opening is None and starts:
        opening = starts[0].balance
    closing = amount(summary.get("closing_balance"))
    if closing is None:
        ends = [a for a in statement.anchors if a.kind == "closing"]
        if ends:
            closing = ends[-1].balance
        else:
            printed = [row.balance for row in statement.rows if row.balance is not None]
            closing = printed[-1] if printed else None
    return opening, closing


def build_data(
    statement: ReadStatement,
    summary: Mapping[str, Any],
    *,
    in_text: InText | None,
    from_text: bool,
) -> dict[str, Any]:
    """Settle directions and return the stored statement (the old bank statement format,
    so the review page, the validators and the API are unchanged)."""
    rows = statement.rows
    opening, closing = choose_balances(statement, summary)
    if not from_text:
        drop_copied_balances(rows, opening)  # only rows the model copied are touched
    settlement = settle(rows, statement.anchors, opening, closing)
    for row in rows:
        # An amount the printed balances confirm is proven; the others are looked up in the
        # PDF text or OCR, a reading independent of the model.
        row.not_in_text = (
            in_text is not None
            and row.decided_by != "balance"
            and bool(row.amount)
            and not in_text(row.amount or ZERO)
        )
    fill_dates(rows)
    start, end = period_dates(summary)
    if start is None and end is not None:
        # "Dec31 Opening balance" (BMO prints only the period's end): the period starts there.
        first = next((a for a in statement.anchors if a.kind == "opening" and a.date), None)
        start = to_date(first.date, end) if first and first.position == 0 else None
    reference = end or start
    # "06-07-2021": one row like "06-25-2021" on the statement says which is the month.
    order = numeric_date_order(row.date for row in rows)
    transactions = []
    for row in rows:
        when = to_date(row.date, reference, order)
        amount = None if row.amount is None else str(row.amount)
        transactions.append(
            {
                "date": when.isoformat() if when else None,
                "date_printed": row.date,
                "description": row.description,
                "debit": amount if row.direction == "debit" else None,
                "credit": amount if row.direction == "credit" else None,
                "balance": None if row.balance is None else str(row.balance),
                "page": row.page,
                "decided_by": row.decided_by,
                "direction_unsure": row.unsure,
                "not_in_text": row.not_in_text,
                "unbalanced": row.unbalanced,
                "source": row.source,
            }
        )
    totals = {
        key: str(abs(value)) if isinstance(value, Decimal) else value
        for key in ("total_debits", "total_credits", "count_debits", "count_credits")
        if (value := _total(summary.get(key))) is not None
    }
    return {
        "institution_name": summary.get("institution"),
        "account_holder": summary.get("account_holder"),
        "account_last4": card.last4(summary.get("account_last4")) or None,
        "statement_period_start": start.isoformat() if start else None,
        "statement_period_end": end.isoformat() if end else None,
        "currency": summary.get("currency"),
        "opening_balance": None if opening is None else str(opening),
        "closing_balance": None if closing is None else str(closing),
        "transactions": transactions,
        "bank": {
            "rows_from_text": from_text,
            "printed_totals": totals,
            "stretches": settlement.groups,
            "stretches_balanced": settlement.by_balance,
            "stretches_unbalanced": settlement.unbalanced,
            "unsure_rows": settlement.unsure_rows,
        },
    }


def _total(value: Any) -> Decimal | int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    found = amount(value)
    return None if found is None else abs(found)


def text_lines_of_rows(pages: Sequence[str]) -> set[str]:
    """Lines that are transactions, so the summary reader skips them."""
    found = set()
    for page in pages:
        for line in page.splitlines():
            text = _date_last(line.strip())
            if _DATE_START.match(text) and _trailing(text)[1]:
                found.add(line.strip())
    return found


def totals_problems(
    totals: Mapping[str, Any],
    debits: Decimal,
    credits: Decimal,
    debit_rows: int,
    credit_rows: int,
) -> list[str]:
    """Differences between the printed totals and the rows (used by validation)."""
    problems = []
    for key, label, actual in (
        ("total_debits", "Withdrawals", debits),
        ("total_credits", "Deposits", credits),
    ):
        printed = amount(totals.get(key))
        if printed is not None and abs(printed) != actual:
            problems.append(
                f"{label} add up to {actual:,.2f}, the statement shows {abs(printed):,.2f} "
                f"(difference {abs(printed) - actual:,.2f})."
            )
    for key, label, actual_count in (
        ("count_debits", "withdrawals", debit_rows),
        ("count_credits", "deposits", credit_rows),
    ):
        count = totals.get(key)
        if isinstance(count, int) and count != actual_count:
            problems.append(f"{actual_count} {label} found, the statement counts {count}.")
    return problems


def institution_in(text: str) -> str | None:
    """The bank's name when the text shows one of ``BANK_NAMES``."""
    from document_intake.conf import intake_settings

    head = "\n".join(text.splitlines()[:60])
    for scope in (head, text):
        for name, pattern in intake_settings.BANK_NAMES:
            if re.search(pattern, scope, re.I):
                return str(name)
    return None


def currency_in(text: str, default: str) -> str:
    return "USD" if re.search(r"\bUSD\b|US\s?\$|U\.S\.\s*dollar", text, re.I) else default
