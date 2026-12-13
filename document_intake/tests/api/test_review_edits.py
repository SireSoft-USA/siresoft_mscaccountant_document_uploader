"""Editing a statement: running balances follow a changed amount, "Edit again" after
approval, and the "Back to portal" button. Names and figures are invented."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.test import Client, override_settings

from document_intake.models import AuditAction, AuditLog, DocType, DocumentStatus
from document_intake.services import review
from document_intake.tests.api.test_ui_pages import HTMX, extracted, field, line, url
from document_intake.tests.fakes import BANK_STATEMENT

pytestmark = pytest.mark.django_db
S = DocumentStatus

THREE_ROWS = {
    **BANK_STATEMENT,
    "opening_balance": "5000.00",
    "closing_balance": "3900.00",
    "transactions": [
        {
            "date": "2026-09-03",
            "description": "Rent",
            "debit": "1500.00",
            "credit": None,
            "balance": "3500.00",
        },
        {
            "date": "2026-09-15",
            "description": "Client payment",
            "debit": None,
            "credit": "700.00",
            "balance": "4200.00",
        },
        {
            "date": "2026-09-20",
            "description": "Hydro",
            "debit": "300.00",
            "credit": None,
            "balance": "3900.00",
        },
    ],
}


@pytest.fixture
def ui_client(client, user):
    client.force_login(user)
    return client


@pytest.fixture
def staff_ui_client(staff_user):
    reviewer = Client()
    reviewer.force_login(staff_user)
    return reviewer


def balances(doc) -> list[Decimal | None]:
    return [row.balance for row in doc.latest_result().lines.order_by("line_no")]


def test_a_changed_amount_recalculates_the_balances_below(staff_ui_client, user) -> None:
    doc = extracted(user, THREE_ROWS)
    edit = url("edit-line", doc, line_id=line(doc, 1).pk)
    response = staff_ui_client.post(edit, {"debit": "1400.00"}, **HTMX)
    assert response.status_code == 200
    assert balances(doc) == [Decimal("3600.00"), Decimal("4300.00"), Decimal("4000.00")]
    # The printed closing balance stays, so the difference shows in the totals check.
    assert field(doc, "closing_balance").value in ("3900.00", "3,900.00")
    assert "Off by" in response.content.decode()
    entry = AuditLog.objects.filter(document=doc, action=AuditAction.EDIT).latest("timestamp")
    assert entry.metadata["recalculated_balances"]["1"] == ["3500.00", "3600.00"]


def test_a_typed_balance_carries_down(staff_ui_client, user) -> None:
    doc = extracted(user, THREE_ROWS)
    edit = url("edit-line", doc, line_id=line(doc, 2).pk)
    staff_ui_client.post(edit, {"balance": "4250.00"}, **HTMX)
    assert balances(doc) == [Decimal("3500.00"), Decimal("4250.00"), Decimal("3950.00")]


def test_added_and_removed_rows_and_the_opening_balance(staff_ui_client, user) -> None:
    doc = extracted(user, THREE_ROWS)
    staff_ui_client.post(url("add-line", doc), **HTMX)
    new = line(doc, 4)
    assert new.balance is None  # an empty row has no balance yet
    staff_ui_client.post(url("edit-line", doc, line_id=new.pk), {"credit": "100.00"}, **HTMX)
    assert balances(doc)[-1] == Decimal("4000.00")

    staff_ui_client.post(url("delete-line", doc, line_id=line(doc, 2).pk), **HTMX)
    assert balances(doc) == [Decimal("3500.00"), Decimal("3200.00"), Decimal("3300.00")]

    opening = url("edit-field", doc, field_id=field(doc, "opening_balance").pk)
    staff_ui_client.post(opening, {"value": "6000.00"}, **HTMX)
    assert balances(doc) == [Decimal("4500.00"), Decimal("4200.00"), Decimal("4300.00")]


def test_newest_first_statements_keep_their_balances(staff_ui_client, user) -> None:
    rows = list(reversed(THREE_ROWS["transactions"]))
    rows[0] = {**rows[0], "balance": "3900.00"}
    doc = extracted(user, {**THREE_ROWS, "transactions": rows})
    before = balances(doc)
    staff_ui_client.post(
        url("edit-line", doc, line_id=line(doc, 1).pk), {"debit": "350.00"}, **HTMX
    )
    assert balances(doc) == before


def test_card_statement_balances_are_not_touched(user) -> None:
    doc = extracted(user, THREE_ROWS)
    doc.doc_type = DocType.CREDIT_CARD_STATEMENT
    assert review.recalculate_balances(doc, doc.latest_result(), 1) == {}


@pytest.mark.parametrize("status", [S.APPROVED, S.EXPORTED])
def test_edit_again_reopens_an_approved_document(staff_ui_client, user, status) -> None:
    doc = extracted(user, THREE_ROWS)
    doc.status = status
    doc.save(update_fields=["status"])
    html = staff_ui_client.get(url("document-review", doc)).content.decode()
    assert ">Edit again<" in html
    assert 'id="add-row"' not in html

    response = staff_ui_client.post(url("reopen", doc), **HTMX)
    assert response["HX-Refresh"] == "true"
    doc.refresh_from_db()
    assert doc.status == S.NEEDS_REVIEW
    entry = AuditLog.objects.filter(document=doc, action=AuditAction.STATUS_CHANGE).latest(
        "timestamp"
    )
    assert (entry.metadata["from"], entry.metadata["to"], entry.metadata["reopened"]) == (
        status,
        S.NEEDS_REVIEW,
        True,
    )
    html = staff_ui_client.get(url("document-review", doc)).content.decode()
    assert ">Add transaction<" in html
    assert ">Edit again<" not in html


def test_edit_again_only_for_reviewers_and_approved_documents(
    staff_ui_client, ui_client, user
) -> None:
    doc = extracted(user, THREE_ROWS)
    response = staff_ui_client.post(url("reopen", doc), **HTMX)  # still under review
    assert response["HX-Retarget"] == "#messages"
    doc.status = S.APPROVED
    doc.save(update_fields=["status"])
    assert ">Edit again<" not in ui_client.get(url("document-review", doc)).content.decode()
    assert ui_client.post(url("reopen", doc), **HTMX).status_code == 403
    doc.refresh_from_db()
    assert doc.status == S.APPROVED


def test_back_to_portal_button(staff_ui_client, user, settings) -> None:
    doc = extracted(user, THREE_ROWS)
    page = url("document-review", doc)
    assert 'id="back-to-portal"' not in staff_ui_client.get(page).content.decode()
    home = "https://portal.example.test/"
    with override_settings(DOCUMENT_INTAKE={**settings.DOCUMENT_INTAKE, "PORTAL_HOME_URL": home}):
        html = staff_ui_client.get(page).content.decode()
        assert f'id="back-to-portal" href="{home}"' in html
        assert 'id="back-to-portal"' in staff_ui_client.get("/intake/").content.decode()
    bad = "javascript:alert(1)"
    with override_settings(DOCUMENT_INTAKE={**settings.DOCUMENT_INTAKE, "PORTAL_HOME_URL": bad}):
        assert 'id="back-to-portal"' not in staff_ui_client.get(page).content.decode()
