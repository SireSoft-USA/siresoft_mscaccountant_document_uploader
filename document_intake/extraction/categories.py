"""What kind of transaction a statement row is, and which account it is proposed for.

Code decides, from the printed side (money out or in) and the row's own words; the model is
not asked. The account is only a proposal: the reviewer sees it in the "Account" column and
can change it, and a document is never approved without a person.

- ``card_kind``: purchase, refund, payment, fee, interest or cash advance (card rows).
- ``suggest_account``: in this order, the account a reviewer chose for the same merchant
  on an approved document of the same client (``history``), a rule from the
  ``ACCOUNT_RULES`` setting, the row's kind (interest, fees, a card payment), and last the
  uncategorized expense or income account.

Pure Python. Never put document content in log records.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

OUT = "out"
IN = "in"

PURCHASE = "purchase"
REFUND = "refund"
PAYMENT = "payment"
FEE = "fee"
INTEREST = "interest"
CASH_ADVANCE = "cash_advance"
KIND_LABELS = {
    PURCHASE: "Purchase",
    REFUND: "Refund / credit",
    PAYMENT: "Payment",
    FEE: "Fee",
    INTEREST: "Interest",
    CASH_ADVANCE: "Cash advance",
}

# Where the account came from, shown on the review page.
FROM_HISTORY = "history"
FROM_RULE = "rule"
FROM_KIND = "kind"
FROM_DEFAULT = "default"
SOURCE_LABELS = {
    FROM_HISTORY: "the account chosen for this merchant on an approved document",
    FROM_RULE: "an account rule (ACCOUNT_RULES)",
    FROM_KIND: "the kind of transaction",
    FROM_DEFAULT: "nothing matched: uncategorized",
}

_INTEREST = re.compile(r"(?i)\binterest\b")
_FEE = re.compile(r"(?i)\b(fee|charge|service charge)s?\b")
_CASH_ADVANCE = re.compile(r"(?i)\bcash\s*advance\b")
_PAYMENT = re.compile(
    r"(?i)\b(payment|paiement|pymt|thank you|autopay|automatic\s+pymt|pre-?authorized\s+pmt)\b"
)


def card_kind(description: str, side: str) -> str:
    """A card row's kind. Money in: a payment, else a refund or other credit (cashback,
    travel credit). Money out: interest, a fee, a cash advance, else a purchase."""
    if side == IN:
        return PAYMENT if _PAYMENT.search(description) else REFUND
    if _INTEREST.search(description):
        return INTEREST
    if _CASH_ADVANCE.search(description):
        return CASH_ADVANCE
    if _FEE.search(description):
        return FEE
    return PURCHASE


def side_of(debit: Any, credit: Any) -> str | None:
    """OUT for money out (a debit, a card charge), IN for money in; None when unclear."""
    out, into = bool(debit), bool(credit)
    if out == into:
        return None
    return OUT if out else IN


_WORD = re.compile(r"[A-Z][A-Z&']+")
_NOISE = {"POS", "PURCHASE", "PAYMENT", "DEBIT", "CREDIT", "CARD", "THE", "INC", "LTD", "CO"}


def merchant_key(description: str) -> str:
    """The first three words of a description without numbers: "SYSCO CANADA INC. TORONTO
    ON" and "Sysco Canada Inc Markham" give the same key. "" when there are no words."""
    words = [w for w in _WORD.findall(description.upper()) if w not in _NOISE]
    return " ".join(words[:3])


def suggest_account(
    description: str,
    side: str,
    *,
    card: bool,
    names: Mapping[str, str],
    rules: Sequence[Mapping[str, str]] = (),
    history: Mapping[tuple[str, str], str] | None = None,
) -> tuple[str, str]:
    """(account, where it came from) for one statement row. ``side`` is OUT or IN."""
    key = merchant_key(description)
    if history and key and (chosen := history.get((key, side))):
        return chosen, FROM_HISTORY
    for rule in rules:
        wanted = rule.get("side", "")
        if wanted and wanted != side:
            continue
        pattern, account = rule.get("match", ""), rule.get("account", "")
        if pattern and account and re.search(pattern, description, re.I):
            return account, FROM_RULE
    if card:
        kind = card_kind(description, side)
        by_kind = {
            INTEREST: names["interest"],
            FEE: names["bank_charges"],
            CASH_ADVANCE: names["bank"],
            PAYMENT: names["bank"],
            REFUND: names["expense"],  # a refund takes back an expense
        }
        if kind in by_kind:
            return by_kind[kind], FROM_KIND
    elif side == OUT:
        if _INTEREST.search(description):
            return names["interest"], FROM_KIND
        if _FEE.search(description):
            return names["bank_charges"], FROM_KIND
    return (names["expense"] if side == OUT else names["income"]), FROM_DEFAULT


def is_uncategorized(account: str, names: Mapping[str, str]) -> bool:
    return account.strip().lower() in (names["expense"].lower(), names["income"].lower(), "")
