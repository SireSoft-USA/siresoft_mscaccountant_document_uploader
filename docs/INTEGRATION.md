# Mounting `document_intake` in another Django project

This app was built to drop into the MSC accounting portal (Django + React + Nginx +
PostgreSQL) without the portal changing this app's code, and without this app's
migrations depending on portal models.

## 1. Install

Add the app and its requirements (see `pyproject.toml`: DRF, drf-spectacular, Celery,
httpx, pdfplumber, pypdfium2, Pillow, python-magic, jsonschema). The host needs
`libmagic` installed (`apt-get install libmagic1`).

```python
INSTALLED_APPS += ["rest_framework", "drf_spectacular", "document_intake"]
```

The app uses `settings.AUTH_USER_MODEL` and never imports a concrete user model.

## 2. URLs

```python
urlpatterns += [
    path("api/v1/intake/", include("document_intake.api.urls")),  # namespace document_intake_api
    path("intake/", include("document_intake.ui.urls")),  # namespace document_intake
]
```

The prefixes can change; the UI reads its API base and page URLs from `reverse()`.
Two namespaces are used because the API and the UI are separate URL modules:
`document_intake_api:*` for the API and `document_intake:*` for pages.

If the portal has its own React frontend, mount only the API and ignore the UI. The UI
does not depend on the API: it is server-rendered with HTMX and calls the same services.

## 3. Storage

Documents use the Django storage alias in `DOCUMENT_INTAKE["STORAGE_ALIAS"]`
(default `intake_private`). It must point to storage that is **not publicly served**:

```python
STORAGES["intake_private"] = {
    "BACKEND": "document_intake.storage.PrivateFileSystemStorage",
    "OPTIONS": {"location": "/srv/intake-private"},
}
```

`PrivateFileSystemStorage` refuses to build URLs, so a mistake fails loudly. For
S3-compatible storage use a private bucket backend; files are still only served through
`GET documents/{id}/file/`.

## 4. Settings

Everything lives in one dict; only override what you need (defaults:
`document_intake/conf.py`).

```python
DOCUMENT_INTAKE = {
    "OLLAMA_BASE_URL": env("OLLAMA_BASE_URL"),
    "OLLAMA_VISION_MODEL": env("OLLAMA_VISION_MODEL"),
    "MAX_UPLOAD_BYTES": 25 * 1024 * 1024,
    "PERMISSION_CLASSES": ("portal.permissions.CanUseIntake",),
    "REVIEW_PERMISSION_CLASSES": ("portal.permissions.IsFirmStaff",),
    "DOCUMENT_SCOPE": "portal.intake.scope_documents",
}
```

Celery: the app registers one task, `document_intake.extract_document`, through
`autodiscover_tasks()`. Run at least one worker with access to the private storage.
Use `acks_late` (already set on the task) and a broker visibility timeout longer than
`OLLAMA_TIMEOUT_SECONDS`.

## 5. Linking documents to portal records

`Document` has two plain fields, not foreign keys:

| Field | Use |
|---|---|
| `owner_reference` (UUID) | The portal's client / company ID. Also scopes duplicate detection. |
| `request_reference` (text) | The portal's DocumentRequest (or period) ID. |

Send them with the upload (`owner_reference`, `request_reference` form fields) or set
them in a signal receiver. Filter the list with `?owner_reference=<uuid>`.

## 6. Permissions

Three hooks, all in `DOCUMENT_INTAKE`:

| Setting | Applies to | Default |
|---|---|---|
| `PERMISSION_CLASSES` | every API request and object | `IsOwnerOrStaff`: users see their own uploads, staff see all |
| `REVIEW_PERMISSION_CLASSES` | edit, approve, reject, clarify, duplicate, reprocess, export | module: `IsOwnerOrStaff`; this project's settings: `IsStaffReviewer` |
| `DOCUMENT_SCOPE` | which documents a user can list or open (`(user, queryset) -> queryset`) | own uploads; staff all |

The spec says clients upload but never approve accounting entries. This project's
settings therefore use `document_intake.api.permissions.IsStaffReviewer` (only
`is_staff` users review); copy that line into the portal's `DOCUMENT_INTAKE`, or use the
portal's own staff class. A client then still uploads, sees the list and opens the review
page read-only: the review page hides every edit and action control, and the endpoints
answer 403. Make `DOCUMENT_SCOPE` follow client assignments (for example: client users
see their company's documents; staff see their assigned clients). Documents outside the
scope return 404, not 403.

## 7. Signals

Subscribe without modifying this app. Both fire after the transaction commits.

```python
from document_intake.signals import document_approved, document_extracted


@receiver(document_extracted)
def notify_accountant(sender, document, result, **kwargs): ...


@receiver(document_approved)
def mark_request_received(sender, document, result, actor, **kwargs): ...
```

## 8. Swapping the extraction engine

Implement `document_intake.providers.base.ExtractionProvider` (`complete_json`,
`model_for`) and set `DOCUMENT_INTAKE["PROVIDER_CLASS"]`. Business logic, validation and
the UI do not change.

## 9. Templates

UI templates extend `document_intake/base.html`. To use the portal's shell, override that
template in the portal's template directory and keep the `head`, `page_title`, `actions`,
`content` and `scripts` blocks, the `htmx-config` meta tag, the `hx-headers` CSRF attribute
on `<body>`, the `#messages` element and the `vendor/htmx.min.js` script.

## 10. Excel, JSON and "Send to portal"

The review page has **Download Excel** and an **Export** menu (**Download JSON**, and
**Send to portal (JSON)** when an address is set). They work at any status once a
document has data; nothing needs to be approved first. Only reviewers (the review
permission classes) see and use them.

| | UI | API |
|---|---|---|
| Excel | `documents/<id>/export.xlsx` | `GET .../documents/<id>/export.xlsx` |
| JSON | `documents/<id>/export.json` | `GET .../documents/<id>/export.json` |
| Send to portal | `POST documents/<id>/send-to-portal/` | `POST .../documents/<id>/send-to-portal/` |

- **Excel** sheets: *Transactions* (statements) or *Line items* (receipts and invoices)
  first, so the file opens on them; then *Summary* (document and every field), *Journal*
  (the common records), *Issues*. A bank statement's *Transactions* columns are
  *Withdrawal* and *Deposit*; *Debit* and *Credit* in *Journal* are the company's books. Amounts
  are numbers, dates are dates; no formulas are written. Changes no status.
- **JSON** (`"schema": "msc-intake-export/1"`): `document` (id, filename, document_type,
  status, `review_status` "approved" or "pending", company_name, owner_reference,
  request_reference, split_from, source_pages, page_count, version, extraction_method,
  model), `fields` (key, label, value, as_printed, status), `lines` (line, page, date,
  posting_date, description, debit, credit, amount, balance, tax, pre_tax, quantity,
  unit_price, transaction_number, card_last4, excluded_by_operator, status), `records`
  (section 10 common records), `issues`. Amounts are strings with two decimals.
- **Send to portal** POSTs that JSON to `INTAKE_PORTAL_EXPORT_URL` with
  `Authorization: Bearer <INTAKE_PORTAL_EXPORT_TOKEN>` and
  `Idempotency-Key: <document id>:<version>` (the same for a resend of the same version).
  Any 2xx answer counts as received. Otherwise the reviewer sees "The portal did not accept
  the data (HTTP nnn)" or "could not be reached"; the portal's answer is never shown or
  logged. The send is audited (`export`, format `portal`).
- An approved document becomes **Exported** when its JSON is downloaded or sent, as with
  the CSV; a pending one keeps its status.

## 11. The MSC portal's Scan button (scan API)

Staff click **Scan** in the MSC portal; this system opens in a new tab with that document.
They check it and click **Send to portal**; the Excel goes back to the portal. Settings:

```
INTAKE_PORTAL_API_URL=https://mscportal.siresoft.xyz/scan-api/v1/
INTAKE_PORTAL_API_KEY=<the key the portal sent privately>
INTAKE_PORTAL_HOME_URL=https://mscportal.siresoft.xyz/   # optional: "Back to portal" button
```

Every call to the portal carries `Authorization: Bearer <key>`. The key, the Scan code
and the portal's answers are never logged, shown in a page, or put in a link. The server's
access log (`gunicorn.conf.py`) leaves out query strings, so `?code=` is not logged.

**1. `/scan?code=...`** (no login needed). The server POSTs `{"code": "..."}` to
`open` and gets `document_id`, `category`, `file_type`, `size`, `sha256` and
`staff {id, name}`. Then it redirects to `/intake/portal/<id>/`, a page of its own, so a
refresh does not spend the code again. A 404 from the portal shows "This link is no longer
valid. Go back to the portal and click Scan again." A category other than the four, a file
type other than PDF/JPG/PNG/HEIC, or a file over 25 MB is refused before anything is stored.

| Portal category | Read as |
|---|---|
| Bank Statements | bank statement |
| Credit Card Statements | credit card statement |
| Supplier Invoices/Bills | invoice / bill |
| Receipts | receipt |

**2. Signing in.** The staff member is known by `staff.id` only; a user is made the first
time (no password, not "staff" here). Whoever was signed in on that browser is replaced.
Portal staff see only the documents they opened from the portal (and the invoices split
from them) and may review those; normal staff users still see everything.

**3. The download** runs in the background: `GET documents/<document_id>/file`. Size and
SHA-256 must match the `open` answer; otherwise, and on no answer, 429 or 5xx, it is tried
again (`PORTAL_DOWNLOAD_RETRY_SECONDS`: 10 s, 30 s, 1, 2 and 5 minutes), then the page
shows the error with **Try again**. 401 and 404 stop at once. The file is then uploaded
like any other (same checks, duplicate detection, extraction), with `request_reference`
set to the portal's `document_id`. The same `document_id` opens the same work again; if
that document was deleted here, it is fetched again.

**4. Send to portal** (review page; portal staff only, at any status once there is data).
The Excel is kept in an outbox (table `PortalSend`) and POSTed to
`documents/<document_id>/excel` with `Content-Type` .xlsx, `Idempotency-Key` and
`X-Staff-Id` (the staff member who clicked). For a file split into several invoices, the
Excel holds every invoice, with an "Invoice" column naming its pages.

- The key is a SHA-256 of the portal's document id and the Excel's data, so every retry of
  one Excel has the same key and corrected data gets a new one. A new Excel replaces an
  older one still waiting, so the portal never receives old data after new. Being marked
  exported does not change the key; approving does (the review status is in the Excel).
- 200 and 201 (any 2xx): sent. An approved document becomes **Exported**; the send is
  audited (`export`, format `portal-excel`).
- No answer, 429 or 5xx: tried again after 1, 5 and 15 minutes, then every hour until it is
  taken (`PORTAL_SEND_RETRY_SECONDS`, `PORTAL_SEND_RETRY_EVERY_SECONDS`). The Excel is in
  the database, so a restart loses nothing: a starting worker queues every Excel still
  waiting.
- 401: stops; the page asks staff to tell the administrator. Other 4xx: stops and shows
  the portal's `error` / `message` / `detail` text.
- The page shows the state next to the button: Sending, Sent, Trying again or Failed.

**5. A file that is not its category.** The file is read as its category, and the model
is also asked what it looks like (one more short question). When the answer is another kind
of document, the review page shows the warning "This doesn't look like a bank statement: it
reads as an invoice or bill. Check the category in the portal before going on." Receipts
and invoices count as one kind here. Uploads where the type is chosen in this system are
not asked again.

**6. iPhone photos (HEIC/HEIF)** are accepted everywhere (upload page, portal, card
receipts) and turned into JPEG on arrival, the way they were taken (EXIF rotation); the
JPEG is what is stored and read.

**7. Delete permanently** (review page, "More" menu; API
`POST .../documents/<id>/delete-permanently/`, answers `{"deleted": n}`). Reviewers only,
not for approved or exported documents. It removes the stored file, receipt files, every
extraction result with its fields, lines and issues, and the Excels kept for the portal;
for a split file, every part too. The document row stays without its name, marked
`purged_at`, because the audit trail points to it. The audit trail itself is not changed
(it is append-only), so an edit's entry still holds the values typed then; a new entry
records who deleted the document and when. Scanning the same portal document again
fetches it as new work.

The older **Send to portal (JSON)** of section 10 is separate and stays off unless
`INTAKE_PORTAL_EXPORT_URL` is set.

## Credit card statements in the result response

For `credit_card_statement` results the API adds these keys; every older key keeps its
meaning (`lines[].amount` is still credit minus debit). Results extracted before this
format have none of them until the document is reprocessed.

| Key | Meaning |
|---|---|
| `status` | `ok`, or `needs_review` when a check fails, cannot run, or a row reads like a payment but is printed as a charge |
| `debits`, `credits` | rows split by the printed sign only; `amount` is positive in both |
| `unclassified` | rows without an amount |
| `totals` | `total_pretax`, `total_tax` (null without a tax column), `total_debits`, `total_credits` |
| `balance` | `previous` - `total_credits` + `total_debits` = `calculated_closing`, next to `printed_closing` |
| `checks` | `closing_ok`, `debits_ok`, `credits_ok`, `rows_ok`, `section_ok`: true, false, or null (not printed or not checkable) |
| `check_details`, `warnings` | what was compared and why a check failed |

A failed check is an error issue, so approval needs `acknowledge_errors`. Amounts are
decimal strings. `rows_ok` counts rows in the PDF text (BMO, TD and CIBC layouts); scans and
other layouts give null.
