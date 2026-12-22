# "OCR Financial Document Scanner – Specification": what is implemented

This page maps each section of the specification (27 November 2026) to the code. Where
something is done differently or only partly, it says so and why.

No figure is ever claimed to be 100% correct. The checks of section 9 and the operator's
decisions of section 8 are what make the figures safe to export.

## 2. Models

| Spec | Here |
|---|---|
| Vision-language model (Qwen2.5-VL / Qwen3-VL) with a JSON prompt per type | Qwen via Ollama, on our own server. One JSON schema per type (`extraction/schemas.py`, `prompts.py`). |
| pdfplumber for digital PDFs | Used first; the model only reads what the text cannot (`extraction/sources.py`, `bank_layout.py`). |
| PaddleOCR as fallback / cross-check | PaddleOCR (PP-OCR) is optional, `INTAKE_OCR_ENGINE=paddle` ([PADDLE_OCR.md](PADDLE_OCR.md)). Tesseract stays the default. |
| PP-StructureV3, Docling, docTR, Table Transformer | **Not used.** The column reader (`bank_layout.py`) places OCR words under the column headings, and the balance checks catch drift. They can be added later. |
| LayoutLMv3 (non-commercial), Marker/Surya, MinerU (AGPL) | Not used, as the spec warns. |

No document leaves the server: only Ollama on the same machine is called.

## 3. Pipeline

| Step | Here |
|---|---|
| 1 Upload | `services/upload.py`: stored with an id and its SHA-256. A PDF that holds several invoices or receipts (each with its own total) is split before extraction, one document per invoice: see below. |
| 2 Digital or scanned | `extraction/sources.py`: text layer, else OCR. |
| 3 Classify, **with confidence** | The model names the type; `extraction/type_evidence.py` gives a confidence from the document's own words (1.0 chosen by a person, 0.9 words agree, 0.75 tie, 0.5 no text, 0.4 words disagree, which also adds the warning `classification_unsure`). Stored in `ExtractionResult.classification`; shown next to the type. It is evidence, not a model probability. |
| 4 Extract | One schema per type. |
| 5 Normalize | Dates to YYYY-MM-DD, amounts as `Decimal` (never float), CR/DR and minus signs to a side (`extraction/parsing.py`). |
| 6 Validate | Section 9 below. |
| 7 Duplicate check | Section 8 below. |
| 8 Review screen | Sections 4–7 below. |
| 9 Export | Section 10 below. |

**Several invoices in one file** (`extraction/page_split.py`, `services/splitting.py`). Seen
at a client: four supplier invoices scanned into one PDF. Once the pages are read (PDF text
or OCR) and the type is a receipt or invoice, the pages are grouped without the model: a
document ends on a page that prints a total with its amount or is its last page by its own
count ("Page 2 of 2", "Page 1 of 1"); a page starts a new one when it is a first page by
its own count ("Page 1 of 2"), or has an invoice or receipt heading and is not "Page 2 of
3" or "continued"; and never when it repeats the previous page's invoice number. A
heading page with another invoice number than the page before always starts a new one,
even when OCR could not read the totals (a pen circle drawn over the amounts). Pages
with neither a total nor a heading (a back-order list, terms on the back) stay with the
document before them. The page counts matter on scans, where OCR may set a total's label
and its amount on separate lines. With two or more groups, each
becomes a document of its own ("supplier invoices (page 2).pdf", `split_from`,
`source_first_page`, `source_last_page`) and is read alone; the file keeps its pages and
gets the status **Split into documents**. The list shows every part with its own date
(invoice date, statement date or period end, in the new **Date** column). Off with
`INTAKE_SPLIT_MULTI_DOCUMENT_PDFS=false`. On the split file, **Split again** (Reprocess)
deletes its parts (soft, audited) and splits it anew, unless a part is already approved or
exported. To see how a file would be split, on the server:
`python manage.py inspect_split file.pdf` (add `--text` for the text as read; it prints the
document's lines, for the operator only).

**Pages scanned apart.** A later page ("Page 2 of 2") whose invoice number is plainly
another one (more than one character apart: one misread character still counts as the
same) does not join the invoice before it. When that invoice's first page is elsewhere in
the file with the same number and page counts that fit, the two are one part, in the
invoice's order ("supplier invoices (pages 8, 2).pdf", `source_page_numbers` [8, 2]).

**"Continued" and bare invoice labels.** "CONTINUED" at the foot of a page (a
distributor's order-total box) keeps the next page in the same invoice unless that page
plainly prints another invoice number; "continued" near the top of a page, or "continued
from", marks a later page. The invoice number is also read after a bare "INVOICE" label
("INVOICE: 6331004", "INVOICE 06344713", or the number alone on the line under it), and a
number OCR read with one character more or less ("106344713") is the same invoice; a
changed character (19218, 19219) is another.

**Long scans.** OCR reads every page of a scan (up to `INTAKE_MAX_PAGES`), so a file of
several invoices is split even when it has more pages than the model takes at once. A
receipt or invoice that is still too long is read from its first pages: at most
`INTAKE_MAX_VISION_PAGES`, and fewer when Ollama says the page images do not fit its
context window (`OLLAMA_NUM_CTX`; asked again with about three quarters of the window
for the pages). The pages left out are named in a warning (`pages_not_read`) and on the
review screen, to be uploaded separately. Bank and card statements still need every page.

**3.1 Two views of debit and credit.** The review screen shows the statement as printed; the
proposed journal entries (`services/journal.py`) are in the company's books: money into the
bank is Debit Bank, a card purchase is Debit Expense / Credit Credit Card, and so on.

## 4. Bank statement

- Fields: bank name, **account holder** (new), account (last 4 only), period, opening and
  closing balance, printed total debits / credits and their counts, transactions.
- Review screen: columns **Debit (Out)** and **Credit (In)**, Balance, a status column
  (**Same value – ask**, **Excluded by operator**, or the check's flag), a TOTALS row, and the
  Totals check with the calculated closing balance and "✓ Matches".
- Repeated headers, "balance forward" lines and the model's wrapped description lines are
  not counted as transactions.
- Shown as "4821" in the field "Account (last 4)", not "XXXX-4821": only the last 4 digits
  are ever stored.

## 5. Credit card statement

Previous balance, payments and credits, charges, new balance, statement and due date,
minimum payment, credit limit, available credit; charges and payments in their own tables;
the summary check (previous − payments + charges = new balance). Journal per line (5.2):
purchase, refund, payment, interest (Interest Expense), fees (Bank Charges), cash advance.
A foreign-currency purchase is posted at the converted amount the statement shows.

## 6. Receipt

- New fields: vendor tax number, discount, tip / service charge. Items have **Qty, Unit
  price, Line total**.
- Proposed journal entry (6.2): Debit expense (subtotal less discount; the reviewer's
  "Account" field names the account), Debit Input Tax, Debit tip (Meals and
  Entertainment), Credit Cash / Bank / Credit Card from the payment method. Unknown payment
  method: Bank, and the screen says it was assumed. A negative total (refund) turns every
  side round.

## 7. Invoice / bill

- New fields: buyer ("Bill to"), PO number, terms, shipping, amount paid, balance due,
  payment details (stored as a note, not posted), and **Direction**.
- Direction: the reviewer's Direction field (supplier bill / sales invoice); else the
  company's own name, given at upload ("Company name", optional; API `company_name`),
  found in the Bill To block (a bill to us) or in the seller block (our sales invoice);
  else a supplier bill is assumed and a warning (`invoice_direction_assumed`) says so.
- **Subtotal not printed** (`extraction/invoice_text.py`). Some invoices print only the
  items, the tax and the total; the model then tends to copy the total into the subtotal,
  and every total check fails. Right after the model answers, its subtotal is left blank
  when it does not fit the other figures and either the PDF's own text has no subtotal
  label (digital PDFs only) or it equals the total while the items plus tax give the
  total (scans too). A subtotal that fits is always kept. What the model said is kept in
  `structured_data["subtotal_check"]`, and a note (`subtotal_not_printed`, info) says so on
  the review page; typing a subtotal replaces it. Without a subtotal, the Totals check uses
  the line items, the tax rate is checked against them, and the journal posts total less
  tax. Applies to new extractions: reprocess an older document to use it.
- Journal (7.2): supplier bill Debit expense + Input Tax, Credit Accounts Payable; sales
  invoice Debit Accounts Receivable, Credit Revenue + Output Tax. Payments of invoices come
  from the bank statement lines.

## 8. Same-value entries — the operator decides

`services/same_value.py`, model `SameValueDecision`, panel "Same-value entries" on the
review page, API `POST /documents/{id}/same-value/{decision_id}/`.

| Scenario (8.2) | Here |
|---|---|
| Same amount, same side, inside one document | **Narrowed, on the client's decision (7 Dec 2026):** only the *same transaction* twice: same date, description, amount and side. Equal amounts alone (two ATM withdrawals, monthly fees) are not asked about. On a bank statement, rows whose printed running balance shows each as its own transaction are not asked about either; only a row the balance does not confirm (a copy made while reading, a statement without balances). Shown as "Possible duplicate – ask". |
| Same amount and side across documents | Against the client's other documents (same owner reference, else same uploader), within ± `INTAKE_SAME_VALUE_DATE_WINDOW_DAYS` (7). Sides are compared as money out / money in, so a bank payment to a card and the card's "payment received" are not flagged. A receipt or invoice is one entry: its total. |
| Same invoice / receipt number | Strong warning (same vendor when both are known). |
| Same file twice | Unchanged: the upload is marked duplicate and not extracted. If it is extracted anyway (reprocessed, or `SKIP_EXTRACTION_FOR_DUPLICATES` off), it is asked as a strong warning. |
| Opposite sides | `INTAKE_SAME_VALUE_OPPOSITE_SIDES=true`. Off by default. |

Rules (8.3, 8.4):

- Nothing is decided or deleted by the system. No answer is preselected.
- Buttons: Keep Entry A only, Keep Entry B only, Keep both, Review later. For three or more
  entries, a checkbox for each; at least one is kept.
- A row not kept is marked **excluded by operator**: it stays on the screen, crossed out,
  and is left out of totals, checks, the journal and the bank-feed exports.
- Bank statements: the prompt says whether the balance reconciles with each choice ("only
  matches when one of the two rows is kept"), and the decision records "Reconciled" / "Not
  reconciled".
- Questions asked by the earlier, wider rule are checked again when the review page opens
  or the document is approved, and go away (kept for audit) when they no longer apply.
- Approval (and so export) is blocked while any question is pending or held for later.
  There is no override.
- Audit (8.5): every answer is in the activity log with the decision id (DUP-2026-000153),
  entries compared, amount, choice, operator, time and balance check. Decisions are kept
  after they stop applying (an amount edited away, a new extraction).
- Only this document's entries can be excluded from its page; another document's entry is
  excluded on that document's page (the button is disabled with that reason). Keeping only
  the other document's entry, when this document is one receipt or invoice, marks this
  document a duplicate of the other.

**Partial — the row's image snippet (8.4).** The prompt links to the page image (and to the
other document). Cropping the exact row needs each row's position on the page, which only
digital PDFs and OCR give, not the vision model; it is not done yet.

**Choice — receipt item lines** are not compared with each other: they are parts of one
total, not separate postings (two coffees of 3.50 are not duplicates).

## 9. Validation checks

| Check | Rule code | Effect |
|---|---|---|
| Bank: opening + credits − debits = closing | `balance_mismatch` | Error |
| Bank: running balance per row | `running_balance_mismatch` | Error on the row |
| Bank: rows against printed totals / counts | `bank_totals_mismatch` | Error (warning when the totals were read from a scan) |
| Card: previous − payments + charges = new | card summary check | Error |
| Receipt / invoice: subtotal − discount + tax + tip + shipping = total | `total_mismatch` | Error |
| Receipt / invoice without a subtotal: line items − discount + tax + tip + shipping = total | `total_from_lines_mismatch` | Warning |
| Receipt / invoice: an amount not in the PDF text or OCR | `value_not_in_text` | Warning |
| Receipt: qty × unit price = line total | `line_arithmetic_mismatch` | Warning on the line |
| Invoice: total − amount paid = balance due | `balance_due_mismatch` | Warning |
| All: journal debits = credits | `journal_unbalanced` | Error |

"Block export": errors block approval, and only approved documents can be exported. As
before, a reviewer can approve with open errors only by ticking "I have checked the open
errors against the document" — recorded in the audit log. Same-value questions cannot be
overridden this way.

## 10. Export

Review page → "Other formats", or API `GET /documents/{id}/export.csv?layout=…`:

| Layout | Content |
|---|---|
| (none) | The existing CSV, unchanged (excluded rows left out). |
| `records` / `records_json` | The common record, one per journal line: transaction_id, entry_id, document_type (bank_statement, credit_card, receipt, invoice_bill), document_id, page, line, date, description, debit, credit, account, counterparty, tax_amount, tax_rate, currency, confidence, review_status (approved, excluded_by_operator, pending). |
| `bank3` | Date, Description, Amount (money out negative). |
| `bank4` | Date, Description, Debit, Credit. |
| `qbo_journal` | QuickBooks Online "Import journal entries" CSV: Journal No, Journal Date, Account Name, Debits, Credits, Description, Name. One row per posting; the rows of one entry share a Journal No. |
| `iif` | QuickBooks Desktop IIF general journal: tab-separated `!TRNS` / `!SPL` / `!ENDTRNS` headers, one TRNS line and its SPL lines per entry, debits positive and credits negative (each entry adds up to zero). |

`confidence` is evidence-based: 1.0 typed or confirmed by a person, 0.95 PDF text and every
check passed, 0.9 OCR or model and every check passed, 0.6 with a warning, 0.3 with an
error. Ledger account names are the `LEDGER_ACCOUNTS` setting.

The records also carry `transaction_type` for card rows (purchase, refund, payment, fee,
interest, cash_advance). QuickBooks dates are `INTAKE_QUICKBOOKS_DATE_FORMAT` (default
`%m/%d/%Y`). The account names must exist in the QuickBooks chart of accounts (or be
mapped in its import screen). Before a first import, compare the columns with QuickBooks'
own "Download an example" file, and import into a test company first. A direct
QuickBooks API connection is not built: it needs the firm's Intuit developer keys.

An invoice that shows an "Amount paid" also gets a payment entry (supplier bill: Dr
Accounts Payable / Cr Bank or the card named; sales invoice: Dr Bank / Cr Accounts
Receivable), dated the invoice date because the payment date is not printed.

## Proposed accounts

Every statement row gets an Account (the other side of the bank or card), shown in the
review table's Account column with where it came from:

1. the account a reviewer kept for the same merchant (first three words of the
   description) and side on an approved document of the same client;
2. a rule from the `ACCOUNT_RULES` setting (`{"match": regex, "account": name, "side":
   "in" | "out" | ""}`);
3. the row's kind: interest, fees, card payments and cash advances;
4. else Uncategorized Expense / Income.

The reviewer can change it; the journal and exports use what is kept.

## Settings

| Env | Default | |
|---|---|---|
| `INTAKE_SAME_VALUE_CHECK` | true | the section 8 rule |
| `INTAKE_SAME_VALUE_DATE_WINDOW_DAYS` | 7 | cross-document window |
| `INTAKE_SAME_VALUE_OPPOSITE_SIDES` | false | also flag one out and one in |
| `INTAKE_SPLIT_MULTI_DOCUMENT_PDFS` | true | one document per invoice in a multi-invoice PDF |
| `INTAKE_QUICKBOOKS_DATE_FORMAT` | `%m/%d/%Y` | dates in the `qbo_journal` and `iif` exports |

## Tests

`tests/unit/test_spec_rules.py` (checks, parsing, journal, type confidence) and
`tests/e2e/test_same_value.py` (section 8 end to end, review page, API, exports), with the
specification's own example figures.
