"""Proposed journal entries in the company's own books (specification, sections 3.1, 4.2,
5.2, 6.2 and 7.2).

A statement is printed from the bank's point of view; the company's books see it the other
way round. These entries are proposals for the reviewer and the export, never posted here.
Account names come from LEDGER_ACCOUNTS; the reviewer's "Account" field replaces the
expense (or revenue) account of a receipt or invoice.

Pure functions on parsed fields and lines: no database access. Every amount is a Decimal.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from document_intake.conf import DEFAULTS, intake_settings
from document_intake.extraction import categories
from document_intake.extraction.schemas import SALES_INVOICE, SUPPLIER_BILL
from document_intake.models import DocType
from document_intake.validators import FieldInput, Issue, LineInput
from document_intake.validators.common import ZERO, close, fmt, money
from document_intake.validators.receipt import TAX_KEYS
from document_intake.validators.types import Sev


@dataclass(frozen=True)
class Posting:
    account: str
    debit: Decimal | None = None
    credit: Decimal | None = None
    memo: str = ""


@dataclass
class Entry:
    """One balanced (or, when the figures disagree, unbalanced) journal entry."""

    line_no: int | None  # the statement line, or None for a whole receipt / invoice
    date: date | None
    description: str
    postings: list[Posting] = field(default_factory=list)
    note: str = ""
    # Tells apart two entries of one document without a line (an invoice and the payment
    # it shows); "" keeps the ids of entries made before there were two.
    key: str = ""

    @property
    def total_debit(self) -> Decimal:
        return sum((p.debit or ZERO for p in self.postings), ZERO)

    @property
    def total_credit(self) -> Decimal:
        return sum((p.credit or ZERO for p in self.postings), ZERO)

    def balanced(self, tolerance: Decimal) -> bool:
        return close(self.total_debit, self.total_credit, tolerance)


def accounts() -> dict[str, str]:
    chosen = dict(DEFAULTS["LEDGER_ACCOUNTS"])
    chosen.update(intake_settings.LEDGER_ACCOUNTS or {})
    return chosen


# ------------------------------------------------------------------ receipts and invoices

_CASH = re.compile(r"(?i)\bcash\b")
_CREDIT_CARD = re.compile(r"(?i)\b(credit|visa|master\s*card|mastercard|amex|american express)\b")


def payment_account(method: str, names: Mapping[str, str]) -> tuple[str, str]:
    """The account a paid receipt credits (section 6.2), and a note when it was assumed."""
    if _CASH.search(method):
        return names["cash"], ""
    if _CREDIT_CARD.search(method):
        return names["credit_card"], ""
    if method.strip():
        return names["bank"], ""  # debit card, Interac, bank card, cheque
    return names["bank"], "Payment method not shown: paid from the bank assumed."


def _text(fields: Mapping[str, FieldInput], key: str) -> str:
    item = fields.get(key)
    return item.raw.strip() if item is not None else ""


_NAME_NOISE = {"inc", "ltd", "llc", "corp", "co", "the", "limited", "incorporated", "and"}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{2,}", text.lower())) - _NAME_NOISE


def _names_match(company: str, other: str) -> bool:
    """Every word of the company's name (without Inc, Ltd...) is in the other name."""
    ours = _words(company)
    return bool(ours) and ours <= _words(other)


def invoice_direction(fields: Mapping[str, FieldInput], company_name: str) -> tuple[str, str]:
    """(supplier_bill or sales_invoice, how it was decided). The reviewer's Direction field
    wins; else the company's own name in the Bill To block (a bill to us) or in the seller
    block (our sales invoice); else a supplier bill is assumed."""
    chosen = fields.get("direction")
    if chosen is not None and isinstance(chosen.parsed, str) and chosen.parsed:
        return chosen.parsed, "set by the reviewer"
    if company_name.strip():
        if _names_match(company_name, _text(fields, "buyer_name")):
            return SUPPLIER_BILL, "the company's name is in the Bill To block"
        if _names_match(company_name, _text(fields, "vendor_name")):
            return SALES_INVOICE, "the company's name is in the seller block"
    return SUPPLIER_BILL, "assumed"


def receipt_entry(
    fields: Mapping[str, FieldInput],
    doc_type: str,
    *,
    company_name: str = "",
    names: Mapping[str, str] | None = None,
) -> Entry | None:
    """The receipt's or invoice's entry; None without a readable total."""
    names = names or accounts()
    total = money(fields, "total")
    if total is None:
        return None
    if any(fields.get(key) is not None and fields[key].problem for key in _FIGURES):
        return None  # an unreadable figure is already an error
    taxes = sum((money(fields, key) or ZERO for key in TAX_KEYS), ZERO)
    tip = money(fields, "tip") or ZERO
    shipping = money(fields, "shipping") or ZERO
    subtotal = money(fields, "subtotal")
    discount = abs(money(fields, "discount") or ZERO)
    # Without a subtotal, the cost is what is left of the total.
    net = subtotal - discount if subtotal is not None else total - taxes - tip - shipping
    chosen_account = _text(fields, "account")
    vendor = _text(fields, "vendor_name")
    entry = Entry(
        None,
        money_date(fields, "invoice_date"),
        vendor or "Receipt",
    )
    sales = False
    if doc_type == DocType.INVOICE:
        direction, how = invoice_direction(fields, company_name)
        sales = direction == SALES_INVOICE
        entry.note = (
            f"{'Sales invoice' if sales else 'Supplier bill'} ({how})."
            if how != "set by the reviewer"
            else ""
        )
    if sales:
        revenue = chosen_account or names["revenue"]
        customer = _text(fields, "buyer_name")
        entry.description = customer or vendor or "Sales invoice"
        entry.postings = [
            Posting(names["receivable"], debit=total, memo=customer),
            Posting(revenue, credit=net),
            *([Posting(revenue, credit=shipping, memo="Shipping")] if shipping else []),
            *([Posting(names["output_tax"], credit=taxes)] if taxes else []),
        ]
    else:
        expense = chosen_account or names["expense"]
        if doc_type == DocType.INVOICE:
            credit = Posting(names["payable"], credit=total, memo=vendor)
        else:
            account, note = payment_account(_text(fields, "payment_method"), names)
            credit = Posting(account, credit=total, memo=_masked(_text(fields, "payment_method")))
            entry.note = note
        entry.postings = [
            Posting(expense, debit=net),
            *([Posting(expense, debit=shipping, memo="Shipping")] if shipping else []),
            *([Posting(names["input_tax"], debit=taxes)] if taxes else []),
            *([Posting(names["tips"], debit=tip, memo="Tip / service charge")] if tip else []),
            credit,
        ]
    if total < ZERO:  # a refund or credit note: every side turns round
        entry.postings = [
            Posting(p.account, debit=_neg(p.credit), credit=_neg(p.debit), memo=p.memo)
            for p in entry.postings
        ]
    return entry


def payment_entry(
    fields: Mapping[str, FieldInput],
    doc_type: str,
    *,
    company_name: str = "",
    names: Mapping[str, str] | None = None,
) -> Entry | None:
    """The payment an invoice shows as already made ("Amount paid"): a supplier bill's
    payable is paid from the bank (or the account its payment method names); a sales
    invoice's receivable is paid into the bank. None when nothing is shown paid."""
    if doc_type != DocType.INVOICE:
        return None
    names = names or accounts()
    paid, total = money(fields, "amount_paid"), money(fields, "total")
    if paid is None or paid <= ZERO or total is None or total <= ZERO:
        return None
    if any(fields.get(key) is not None and fields[key].problem for key in ("amount_paid", "total")):
        return None
    direction, _ = invoice_direction(fields, company_name)
    method = _text(fields, "payment_method")
    number = _text(fields, "invoice_number")
    entry = Entry(
        None,
        money_date(fields, "invoice_date"),
        f"Payment on invoice {number}".strip() if number else "Payment on invoice",
        key="payment",
        note="The payment date is not printed: the invoice date is used.",
    )
    if direction == SALES_INVOICE:
        customer = _text(fields, "buyer_name")
        entry.postings = [
            Posting(names["bank"], debit=paid),
            Posting(names["receivable"], credit=paid, memo=customer),
        ]
    else:
        account, _ = payment_account(method, names)
        entry.postings = [
            Posting(names["payable"], debit=paid, memo=_text(fields, "vendor_name")),
            Posting(account, credit=paid, memo=_masked(method)),
        ]
    return entry


_FIGURES = ("subtotal", "discount", *TAX_KEYS, "tip", "shipping", "total")


def _neg(value: Decimal | None) -> Decimal | None:
    return None if value is None else -value


def _masked(method: str) -> str:
    """A card number in the payment method keeps its last 4 digits only."""
    return re.sub(r"\d[\d \-*xX]{5,}(\d{4})", r"****\1", method)


def money_date(fields: Mapping[str, FieldInput], key: str) -> date | None:
    item = fields.get(key)
    return item.parsed if item is not None and isinstance(item.parsed, date) else None


# ------------------------------------------------------------------ statements


def statement_entries(
    doc_type: str, lines: Sequence[LineInput], names: Mapping[str, str] | None = None
) -> list[Entry]:
    """One entry per transaction line (section 3.1). Lines without exactly one of debit and
    credit are left out: they already carry an error. The other side of the bank or card
    account is the line's Account (``category``: proposed at extraction, changed by the
    reviewer), else what ``categories.suggest_account`` proposes."""
    names = names or accounts()
    card = doc_type == DocType.CREDIT_CARD_STATEMENT
    rules = intake_settings.ACCOUNT_RULES or []
    entries = []
    for line in lines:
        out, into = line.debit or ZERO, line.credit or ZERO
        if (out > ZERO) == (into > ZERO):
            continue
        side = categories.OUT if out else categories.IN
        account = (
            line.category.strip()
            or (
                categories.suggest_account(
                    line.description, side, card=card, names=names, rules=rules
                )[0]
            )
        )
        own = names["credit_card"] if card else names["bank"]
        entry = Entry(line.line_no, line.date, line.description)
        if out:
            entry.postings = [Posting(account, debit=out), Posting(own, credit=out)]
        else:
            entry.postings = [Posting(own, debit=into), Posting(account, credit=into)]
        entries.append(entry)
    return entries


def entries_for(
    doc_type: str,
    fields: Mapping[str, FieldInput],
    lines: Sequence[LineInput],
    *,
    company_name: str = "",
) -> list[Entry]:
    if doc_type in (DocType.BANK_STATEMENT, DocType.CREDIT_CARD_STATEMENT):
        return statement_entries(doc_type, lines)
    if doc_type in (DocType.RECEIPT, DocType.INVOICE):
        entry = receipt_entry(fields, doc_type, company_name=company_name)
        if entry is None:
            return []
        payment = payment_entry(fields, doc_type, company_name=company_name)
        return [entry, payment] if payment is not None else [entry]
    return []


def journal_issues(
    doc_type: str,
    fields: Mapping[str, FieldInput],
    lines: Sequence[LineInput],
    tolerance: Decimal,
    *,
    company_name: str = "",
) -> list[Issue]:
    """Total debits = total credits (section 9, blocks export); and a note when the
    invoice direction had to be assumed."""
    issues = []
    entries = entries_for(doc_type, fields, lines, company_name=company_name)
    for entry in entries:
        if not entry.balanced(tolerance):
            issues.append(
                Issue(
                    "journal_unbalanced",
                    Sev.ERROR,
                    f"The proposed journal entry does not balance: debits "
                    f"{fmt(entry.total_debit)}, credits {fmt(entry.total_credit)} (difference "
                    f"{fmt(entry.total_debit - entry.total_credit)}). Check the subtotal, "
                    "discount, taxes and total.",
                    "total" if entry.line_no is None else "",
                    entry.line_no,
                )
            )
    if doc_type == DocType.INVOICE and money(fields, "total") is not None:
        _, how = invoice_direction(fields, company_name)
        if how == "assumed":
            issues.append(
                Issue(
                    "invoice_direction_assumed",
                    Sev.WARNING,
                    "Treated as a supplier bill (the company owes it): the company's name was "
                    "not found on the invoice. Set Direction if it is a sales invoice.",
                    "direction",
                )
            )
    return issues
