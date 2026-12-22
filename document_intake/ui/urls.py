"""HTMX pages. Mount with ``path("intake/", include("document_intake.ui.urls"))``."""

from django.urls import path

from . import portal_views, views

app_name = "document_intake"

doc = "documents/<uuid:pk>/"

urlpatterns = [
    # Documents list
    path("", views.document_list, name="document-list"),
    path("upload/", views.upload_documents, name="upload"),
    # Ask about your documents
    path("chat/", views.chat_page, name="chat"),
    path("chat/ask/", views.chat_ask, name="chat-ask"),
    path("documents/delete/", views.delete_documents, name="delete-documents"),
    # Review page and its pieces
    path(doc, views.document_review, name="document-review"),
    path(doc + "status/", views.review_status, name="review-status"),
    path(doc + "viewer/", views.viewer, name="viewer"),
    path(doc + "pages/<int:number>.png", views.page_image, name="page-image"),
    path(doc + "lines/<uuid:line_id>/snippet.png", views.line_snippet, name="line-snippet"),
    path(doc + "file/", views.original_file, name="file"),
    path(doc + "export.csv", views.export_csv, name="export-csv"),
    path(doc + "export.xlsx", views.export_xlsx, name="export-xlsx"),
    path(doc + "export.json", views.export_json, name="export-json"),
    path(doc + "excel-files.zip", views.export_parts_zip, name="export-parts-zip"),
    path(doc + "send-to-portal/", views.send_to_portal, name="send-to-portal"),
    path(doc + "activity/", views.activity_list, name="activity"),
    # The MSC portal: the page Scan lands on while the file is fetched, and the Excel sent back
    path("portal/<uuid:pk>/", portal_views.portal_document, name="portal-document"),
    path(
        "portal/<uuid:pk>/status/",
        portal_views.portal_document_status,
        name="portal-document-status",
    ),
    path(
        "portal/<uuid:pk>/retry/", portal_views.portal_document_retry, name="portal-document-retry"
    ),
    path(doc + "portal-send/", portal_views.portal_send, name="portal-send"),
    path(doc + "portal-send/status/", portal_views.portal_send_status, name="portal-send-status"),
    # Edits: answer with the re-rendered review panels
    path(doc + "fields/<uuid:field_id>/", views.edit_field, name="edit-field"),
    path(doc + "lines/add/", views.add_line, name="add-line"),
    path(doc + "lines/<uuid:line_id>/", views.edit_line, name="edit-line"),
    path(doc + "lines/<uuid:line_id>/delete/", views.delete_line, name="delete-line"),
    path(doc + "issues/<uuid:issue_id>/", views.resolve_issue, name="resolve-issue"),
    path(
        doc + "same-value/<uuid:decision_id>/",
        views.decide_same_value,
        name="decide-same-value",
    ),
    # Status changes: answer by reloading the page
    path(doc + "approve/", views.approve, name="approve"),
    path(doc + "reject/", views.reject, name="reject"),
    path(doc + "clarify/", views.clarify, name="clarify"),
    path(doc + "resume-review/", views.resume_review, name="resume-review"),
    path(doc + "reopen/", views.reopen, name="reopen"),
    path(doc + "mark-duplicate/", views.mark_duplicate, name="mark-duplicate"),
    path(doc + "reprocess/", views.reprocess, name="reprocess"),
    path(doc + "delete/", views.delete_document, name="delete-document"),
    path(doc + "delete-permanently/", views.purge_document, name="purge-document"),
    # Receipts on card statement purchases
    path(doc + "lines/<uuid:line_id>/receipts/", views.attach_receipt, name="attach-receipt"),
    path(doc + "receipts/<uuid:receipt_id>/", views.receipt_file, name="receipt-file"),
    path(doc + "receipts/<uuid:receipt_id>/delete/", views.remove_receipt, name="remove-receipt"),
]
