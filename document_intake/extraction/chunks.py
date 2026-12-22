"""Long digital invoices and receipts read in parts. Pure: no Django, no model calls.

A PDF whose text is longer than MAX_TEXT_CHARS does not fit the model context in one
request. An invoice (not a statement: its balances need every row at once) is cut at page
boundaries into parts that fit, each part is read with the usual invoice task, and the
answers are joined: line items in page order, the header from the first part that prints
it, the totals from the last part that prints them (they are at the end of an invoice).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

# Amounts printed once at the end of an invoice: the last part that has them wins.
TOTAL_FIELDS = frozenset(
    {
        "subtotal",
        "discount",
        "gst",
        "hst",
        "pst",
        "tip",
        "shipping",
        "total",
        "amount_paid",
        "balance_due",
    }
)


def page_text(number: int, body: str) -> str:
    """One page with its marker, keeping the page's number in the whole file."""
    return f"--- Page {number} ---\n{body}"


def page_groups(pages: Sequence[str], limit: int) -> list[list[int]] | None:
    """Page numbers (from 1) grouped in order so each group's marked text is at most
    ``limit`` characters. None when one page alone is longer than that."""
    groups: list[list[int]] = []
    size = 0
    for number, body in enumerate(pages, 1):
        length = len(page_text(number, body)) + 2  # the blank line between pages
        if length > limit:
            return None
        if groups and size + length <= limit:
            groups[-1].append(number)
            size += length
        else:
            groups.append([number])
            size = length
    return groups


def group_text(pages: Sequence[str], numbers: Sequence[int]) -> str:
    return "\n\n".join(page_text(n, pages[n - 1]) for n in numbers)


def part_note(index: int, count: int, numbers: Sequence[int]) -> str:
    """Told to the model with each part, so it leaves out what is not on these pages."""
    first, last = numbers[0], numbers[-1]
    pages = f"page {first}" if first == last else f"pages {first} to {last}"
    return (
        f"The invoice is long, so it is read in {count} parts. This is part {index} of "
        f"{count} ({pages}). Copy only what is printed on these pages: the line items on "
        "them, and a header field or total only if it is printed here; otherwise null."
    )


def _present(value: Any) -> bool:
    return value not in (None, "", [], {})


def merge(answers: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The parts' answers as one invoice answer."""
    merged: dict[str, Any] = {}
    items: list[Any] = []
    for answer in answers:
        for key, value in answer.items():
            if key == "line_items":
                items.extend(value or [])
            elif key in TOTAL_FIELDS:
                if _present(value) or key not in merged:
                    merged[key] = value
            elif key not in merged or (not _present(merged[key]) and _present(value)):
                merged[key] = value
    merged["line_items"] = items
    return merged
