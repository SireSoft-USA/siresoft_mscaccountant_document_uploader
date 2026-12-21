"""Several bank or card statements in one PDF: which pages belong to which statement.

Read from each page's header (its first lines), by code, before the model is asked:

- the bank: "<Name> Bank" or a known bank name (``BANK_NAMES``),
- the account number (its last four digits, after an "Account number" label),
- the statement period (the end date of "Jun 1 - Jun 30, 2021"), or the statement date.

A page starts a new statement only where one of these changes, on a page that looks like
the start of a statement ("page 1", or at least two of the three printed). Kept together:

- a credit card statement with several card numbers (supplementary cards, one account and
  one balance): for card statements a different number alone never splits;
- a bank statement listing several accounts (one statement, one period): an account
  number alone splits only on a page that says it is page 1;
- pages that show none of the three (transactions only, "balance forward", summary,
  rewards, terms, blank pages): they stay with the statement they follow.

Printed page numbers are a sign of their own (``SPLIT_ON_PAGE_RESTART``): "Page 1 of N"
after the last page of the statement before it ("Page 5 of 5"), or with a different N,
starts a new statement even when bank, account and period are printed in a form not read
here, but only on a page that looks like a statement's first page (an opening or previous
balance, a statement title, a summary): a section of cheque images or terms numbered from 1
stays with its statement.

Scans are read by OCR, which can misread a digit or a name: there two signs are needed
(two of the three values, or one value and "page 1"). A page that matches an earlier
statement goes back to it (statements interleaved), and a statement's pages are put in
their printed order when every one of them says "page n of N".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from document_intake.conf import intake_settings

from . import bank_processor

# Lines from the top of a page that count as its header; the bank name is taken only from
# the first BANK_LINES of them, and only from short lines (a notice or a sentence that names
# the bank is not a header).
HEADER_LINES = 25
BANK_LINES = 12
BANK_LINE_WORDS = 12

_MONTHS = {
    "jan": "01",
    "feb": "02",
    "mar": "03",
    "apr": "04",
    "may": "05",
    "jun": "06",
    "jul": "07",
    "aug": "08",
    "sep": "09",
    "oct": "10",
    "nov": "11",
    "dec": "12",
}
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_WITH_YEAR = (
    rf"(?:{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}"  # Jun 30, 2021
    rf"|\d{{1,2}}\s*{_MONTH},?\s+\d{{4}}"  # 30 Dec 2018
    r"|\d{4}-\d{1,2}-\d{1,2}"  # 2021-06-30
    r"|\d{1,2}/\d{1,2}/\d{2,4})"  # 06/30/2021
)
_DATE = rf"(?:{_DATE_WITH_YEAR}|{_MONTH}\s+\d{{1,2}}|\d{{1,2}}\s*{_MONTH})"
_RANGE = re.compile(rf"({_DATE})\s*(?:-|\u2013|\u2014|to|through|thru)\s*({_DATE_WITH_YEAR})", re.I)
# "Statement Date (MM/DD/YYYY): 01/03/2026" (BMO): a format note may sit after the label.
# "For the period ending January 31, 2023" (BMO business banking).
_STATEMENT_DATE = re.compile(
    r"(?:statement\s+(?:date|ending|end\s+date)|period\s+end(?:ing|ed|s)?(?:\s+on)?)"
    rf"\s*(?:\([^)\n]{{0,20}}\))?\s*:?\s*"
    rf"({_DATE_WITH_YEAR})",
    re.I,
)
# "Account number: 4500 XXXX XXXX 7104", "Card Number: xxxx-xxxx-xxxx-6915": a number that
# may be masked; its last group is the last four digits.
_NUMBER_LABEL = re.compile(r"(?:account|card)\s*(?:number|no\.?|#)\s*:?\s*#?[ \t]*", re.I)
_NUMBER_GROUP = re.compile(r"[\dX*\u2022]{2,19}", re.I)
_PAGE_OF = re.compile(r"\bpage\s*(?:no\.?\s*:?\s*)?(\d{1,3})\s*(?:of|/)\s*(\d{1,3})\b", re.I)
_AMOUNT = re.compile(r"\d\.\d{2}\b")
# Words on a statement's first page (not on cheque images, terms or a blank page).
_STATEMENT_START = re.compile(
    r"\b(?:opening\s+balance|previous\s+(?:statement\s+)?balance|balance\s+(?:forward|brought)"
    r"|statement\s+(?:date|period|of\s+account)|account\s+(?:statement|summary)"
    r"|summary\s+of\s+(?:account|your\s+account)|your\s+account\s+at\s+a\s+glance"
    r"|(?:card|account|banking)\s+statement)\b",
    re.I,
)

# "<Name> Bank" / "Bank of <Name>": capitalised words next to "Bank".
_NAME_BANK = re.compile(r"\b((?:[A-Z][\w&'.-]*\s+){0,2}[A-Z][\w&'.-]*)\s+Bank\b")
_BANK_OF = re.compile(r"\bBank\s+of\s+((?:[A-Z][\w&'.-]*\s*){1,3})")
# Banks and card issuers whose name has no "Bank" in it (or is printed short), by the
# words that name them. Short codes must be printed in capitals.
BANK_NAMES: dict[str, tuple[str, ...]] = {
    "rbc": ("royal bank of canada", "RBC"),
    "td": ("td canada trust", "TD"),
    "scotiabank": ("scotiabank", "bank of nova scotia"),
    "bmo": ("bank of montreal", "BMO"),
    "cibc": ("canadian imperial bank", "CIBC"),
    "national bank": ("national bank of canada",),
    "desjardins": ("desjardins",),
    "tangerine": ("tangerine",),
    "simplii": ("simplii",),
    "hsbc": ("HSBC",),
    "atb": ("ATB",),
    "american express": ("american express", "amex bank", "AMEX"),
    "capital one": ("capital one",),
    "mbna": ("MBNA",),
    "pc financial": ("pc financial",),
    "rogers bank": ("rogers bank",),
    "brim": ("brim financial",),
    "wealthsimple": ("wealthsimple",),
    "koho": ("KOHO",),
    "chase": ("chase",),
    "citi": ("citibank", "CITI"),
    "wells fargo": ("wells fargo",),
    "barclays": ("barclays",),
    "westpac": ("westpac",),
    "anz": ("ANZ",),
}


@dataclass(frozen=True)
class PageIdentity:
    """What a page's header says about the statement it belongs to; None: not printed."""

    bank: str | None = None
    account: str | None = None
    period: str | None = None
    page_of: tuple[int, int] | None = None

    @property
    def known(self) -> bool:
        return any((self.bank, self.account, self.period))


@dataclass
class _Statement:
    pages: list[int] = field(default_factory=list)
    bank: str | None = None
    account: str | None = None
    period: str | None = None
    page_of: tuple[int, int] | None = None  # the last printed "page n of N" taken

    def take(self, number: int, page: PageIdentity) -> None:
        self.pages.append(number)
        self.page_of = page.page_of or self.page_of
        self.bank = self.bank or page.bank
        self.account = self.account or page.account
        self.period = self.period or page.period

    def changed(self, page: PageIdentity, *, card: bool) -> set[str]:
        """The values ``page`` prints differently from this statement."""
        changed = {
            name
            for name in ("bank", "account", "period")
            if getattr(page, name)
            and getattr(self, name)
            and getattr(page, name) != getattr(self, name)
        }
        if card:
            changed.discard("account")  # supplementary cards: one account, one balance
        return changed

    def same(self, page: PageIdentity, *, card: bool) -> bool:
        """``page`` prints at least one value of this statement and none differently."""
        if self.changed(page, card=card):
            return False
        names = ("bank", "period") if card else ("bank", "account", "period")
        return any(
            getattr(page, name) and getattr(page, name) == getattr(self, name) for name in names
        )


def header(page: str) -> list[str]:
    lines = [line.strip() for line in page.splitlines() if line.strip()]
    return lines[:HEADER_LINES]


def identity(page: str) -> PageIdentity:
    lines = header(page)
    text = "\n".join(lines)
    # "Page 1 of 4" is often printed at the foot of the page (CIBC, BMO).
    page_of = _PAGE_OF.search(text) or _PAGE_OF.search(page)
    return PageIdentity(
        bank=bank_name(lines),
        account=_account(text),
        period=period_end(text),
        page_of=(int(page_of[1]), int(page_of[2])) if page_of else None,
    )


def bank_name(lines: Sequence[str]) -> str | None:
    """The bank named in the header; lines with an amount (transactions) and sentences are
    skipped."""
    for line in lines[:BANK_LINES]:
        if _AMOUNT.search(line) or len(line.split()) > BANK_LINE_WORDS:
            continue
        lower = line.lower()
        for key, names in BANK_NAMES.items():
            for name in names:
                if name.isupper():
                    if re.search(rf"\b{re.escape(name)}\b", line):
                        return key
                elif re.search(rf"\b{re.escape(name)}\b", lower):
                    return key
        if match := _NAME_BANK.search(line):
            return _plain(match[1]) + " bank"
        if match := _BANK_OF.search(line):
            return "bank of " + _plain(match[1])
    return None


def _plain(name: str) -> str:
    return " ".join(re.sub(r"[^\w&]", " ", name.lower()).split())


def _account(text: str) -> str | None:
    """The last four digits of the number after an "Account number" or "Card number" label
    (also masked, and also when a narrow box cut it over two lines); numbers without the
    label are not taken."""
    number = bank_processor._account_over_two_lines([text])
    if number is None:
        number = _labelled_number(bank_processor._ISO_DATE.sub(" ", text))
    return number[-4:] if number and len(number) >= 4 else None


def _labelled_number(text: str) -> str | None:
    """The digits of the labelled number's last group: "4500 XXXX\nXXXX 7104" -> "7104"
    (a masked number cut over two lines goes on to the next line), "06 3167 10781391" ->
    "10781391". None when the number ends masked or is not there."""
    for label in _NUMBER_LABEL.finditer(text):
        rest = text[label.end() :]
        groups: list[str] = []
        for line in rest.split("\n", 2)[:2]:
            words = line.strip().replace("-", " ").split()
            taken = []
            for word in words:
                if not _NUMBER_GROUP.fullmatch(word):
                    break
                taken.append(word)
            if groups and not taken:
                break
            groups.extend(taken)
            # Only a number that so far ends masked ("4500 XXXX") goes on below.
            if not groups or re.search(r"\d", groups[-1]):
                break
        if not groups or not any(re.search(r"\d", group) for group in groups):
            continue
        last = re.sub(r"\D", "", groups[-1])
        if len(last) >= 4:
            return last
    return None


def period_end(text: str) -> str | None:
    """The statement period's end date ("jun 30 2021" -> "06-30-2021" style key), else the
    statement date; None when neither is printed in the header."""
    match = _RANGE.search(text) or _STATEMENT_DATE.search(text)
    if match is None:
        return None
    return _date_key(match[match.lastindex or 1])


def _date_key(text: str) -> str:
    """The same date printed the same way gives the same key; month names in any length."""
    words = re.findall(r"[a-z]+|\d+", text.lower())
    return "-".join(_MONTHS.get(word[:3], word) for word in words)


def statement_groups(
    pages: Sequence[str], *, card: bool = False, scanned: bool = False
) -> list[list[int]]:
    """Page numbers (from 1) of each statement in the file; one group when it holds one.

    ``card``: a credit card statement (several card numbers never split it).
    ``scanned``: the text is OCR, so two signs are needed for a new statement.
    """
    statements: list[_Statement] = []
    current: _Statement | None = None
    for number, text in enumerate(pages, 1):
        page = identity(text)
        if current is None or _numbering_restarts(current, page, text, card=card):
            current = _Statement()
            current.take(number, page)
            statements.append(current)
            continue
        if not page.known or not _starts_new(current, page, card=card, scanned=scanned):
            current.take(number, page)
            continue
        earlier = next(
            (s for s in statements if s is not current and s.same(page, card=card)), None
        )
        if earlier is None:
            earlier = _Statement()
            statements.append(earlier)
        earlier.take(number, page)
        current = earlier
    return [_in_printed_order(statement.pages, pages) for statement in statements]


def _starts_new(current: _Statement, page: PageIdentity, *, card: bool, scanned: bool) -> bool:
    changed = current.changed(page, card=card)
    if not changed:
        return False
    first_page = page.page_of is not None and page.page_of[0] == 1
    shown = sum(1 for value in (page.bank, page.account, page.period) if value)
    if not first_page and shown < 2:
        return False  # one value on a later page (a notice naming the bank), not a header
    if changed == {"account"} and not first_page:
        return False  # one statement listing several accounts
    signs = len(changed) + (1 if first_page else 0)
    return signs >= (2 if scanned else 1)


def numbering_restarts(previous: tuple[int, int] | None, page: tuple[int, int] | None) -> bool:
    """ "Page 1 of N" after the last page of the numbering before it, or with another N."""
    if previous is None or page is None or page[0] != 1:
        return False
    return previous[0] == previous[1] or page[1] != previous[1]


def _numbering_restarts(current: _Statement, page: PageIdentity, text: str, *, card: bool) -> bool:
    if not intake_settings.SPLIT_ON_PAGE_RESTART:
        return False
    return _restarts(current, page, card=card) and bool(_STATEMENT_START.search(text))


def _restarts(current: _Statement, page: PageIdentity, *, card: bool) -> bool:
    """The numbering starts again on a page that does not print this statement's bank,
    account or period: a supplementary card's own "Page 1 of 1", or pages scanned in
    reverse order, print the same bank or period and stay."""
    return numbering_restarts(current.page_of, page.page_of) and not current.same(page, card=card)


def restarted_pages(pages: Sequence[str], *, card: bool = False) -> list[int]:
    """Page numbers (from 1) where the printed numbering starts again at 1: a file read as
    one statement that has these may hold more than one."""
    found = []
    current = _Statement()
    for number, text in enumerate(pages, 1):
        page = identity(text)
        if number > 1 and _restarts(current, page, card=card):
            found.append(number)
            current = _Statement()
        current.take(number, page)
    return found


def _in_printed_order(numbers: list[int], pages: Sequence[str]) -> list[int]:
    printed = [identity(pages[n - 1]).page_of for n in numbers]
    if all(printed) and len({p[0] for p in printed if p}) == len(numbers):
        return [n for _, n in sorted(zip([p[0] for p in printed if p], numbers, strict=True))]
    return numbers
