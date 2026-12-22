# Statement extraction: Python first, Qwen only where it helps

Bank and credit card statements are read by pdfplumber and Python. The configured Qwen
model (Ollama, `OLLAMA_TEXT_MODEL` / `OLLAMA_VISION_MODEL`) is asked only when a measurable
check fails, only for the pages the problem is on, and its answer goes through the same
Python checks. No other AI provider is used, and the provider interface is unchanged.

## Workflow

```
Upload ─> Celery task ─> route (PDF text layer? scan?) ─> document type
                │
   digital PDF  ├─> pdfplumber text ─> Python rows, summary, balances ─> quality checks
                │                                                          │
                │         reliable (SUCCESS / AMBIGUOUS) ──────────────────┤
                │         a check failed (PARTIAL / FAILED) ─> Qwen reads  │
                │              only those pages ─> same Python rules ─> kept only if
                │              better on the same checks; else the PDF text stays
                │                                                          │
   scanned PDF  ├─> Tesseract words + column positions ─> same checks; only │
   (bank)       │   pages that fail go to Qwen vision (BANK_ROWS_FROM_OCR) │
   scan / photo ├─> Qwen vision, one page per request; Tesseract OCR as a  │
                │   second, independent reading (OCR_ENABLED)              │
                v                                                          v
        Python financial validation (Decimal) ─> review page; a person approves every result
```

Every result records how it was read in `structured_data["extraction"]`:

| Key | Meaning |
|---|---|
| `primary` | `pdf_text`, `pdf_positions` (rows placed by column position), `ocr_positions` (a scanned bank statement read the same way from Tesseract's words), `model_pages` (layout neither reader knows) or `vision` (scan) |
| `quality` | final status, problems (code, message, pages) and facts |
| `primary_quality` | the PDF text reading's own status, before any fallback |
| `fallback` | `used`, `reasons` (problem codes), `pages`, `outcome` (`used`, `kept_text`, `failed`), `error` (exception type only) |
| `model_calls` | purpose (`page`, `summary`, `missed_rows`, `fallback_page`), page, duration, model, prompt and output tokens when Ollama reports them |

When the fallback ran, `structured_data["readings"]` keeps both readings (the PDF text's
and the model's pages) and `structured_data["differences"]` lists, per page, rows and
amounts found by only one of them. Nothing is overwritten silently. Logs carry codes, page
numbers and counts, never statement content.

## Several statements in one PDF

Before any model call, code reads each page's header (`extraction/statement_split.py`):
the bank ("<Name> Bank", "Bank of <Name>" or a known name such as RBC, TD, Amex), the
account number after its label (last four digits) and the statement period's end date (or
the statement date). A page starts a new statement only when:

- one of those values differs from the statement so far, and
- the page looks like the start of a statement: it says "page 1", or it prints at least two
  of the three values (a notice naming the bank on page 7 does not count), and
- on a scan (OCR text) there are two signs: two changed values, or one and "page 1".

Never split: a credit card statement with several card numbers (a different card number
alone is ignored for card statements), a bank statement listing several accounts (a
different account number alone splits only on a "page 1"), and pages that print none of the
three (transactions only, balance forward, summary, rewards, terms, blank pages): they stay
with the statement before them. A page that matches an earlier statement goes back to it,
and a statement's pages are put in printed order when each says "page n of N".

Printed page numbers are a sign of their own: "Page 1 of N" after the last page of the
statement before it ("Page 5 of 5"), or with a different N, starts a new statement even when
bank, account and period are printed in a form the code does not read, but only on a page
with words of a statement's first page (opening or previous balance, statement date or
period, account summary, "... statement"). A section of cheque images or terms numbered from
1 stays with its statement (`INTAKE_SPLIT_ON_PAGE_RESTART=false` turns this sign off).

A statement read as one whose printed numbering starts again at 1 gets a warning on the
review page ("this file may hold more than one statement"), so a reviewer checks it.

Each statement becomes a document of its own (status `split` on the file, as for invoices),
read and checked on its own. `INTAKE_SPLIT_STATEMENTS=false` turns this off. Checked on 13
real single statements (BMO, CIBC, TD, Scotia, Amex; up to 31 pages): none was split.

## Hidden OCR text in scans

A scan saved as a "searchable PDF" (iLovePDF, ocrmypdf, Acrobat) carries an earlier OCR's
text behind the image, with its own misreadings ("$751.69" as "S§751.69"). A page counts as
such a scan when its text uses Tesseract's GlyphLessFont, or when one image covers the page
and the text is drawn invisibly. When at least half the pages are like that, the file is
read as a scan: the hidden text is ignored and our OCR reads the images
(`INTAKE_IGNORE_HIDDEN_TEXT_LAYER=false` keeps the old behaviour).

## Quality statuses

Measured, not estimated:

| Status | When |
|---|---|
| `extraction_success` | rows found, every row dated and with an amount, opening and closing balance found, every stretch between printed balances adds up, opening + rows = closing |
| `extraction_ambiguous` | complete and adds up, but some rows could be a withdrawal or a deposit (the same amount out and back in between two balances) |
| `extraction_partial` | rows without a date or amount, lines with amounts not understood, a stretch that does not add up, closing balance off, a balance not found, repeated rows |
| `extraction_failed` | no transaction rows |

Card statements: rows found, the text's transaction line count matches, no printed row left
unread, previous and new balance found. Their full checks (purchases, payments, per-card
totals) stay on the review page (`services/card_statement.py`).

## Two readers by code before any model

1. **Text lines** (`bank_processor.rows_from_text`): known line shapes. Runs first.
2. **Column position** (`bank_layout`): only when the text reading is not `extraction_success`.
   It finds the heading line (words from `BANK_COLUMN_HEADINGS`, also on two lines) and puts
   each amount in the column it is printed under, so a new bank's layout usually needs no
   code. Its reading is kept only if the same checks find it better (`_better`); an error in
   it is logged (type only) and the text reading stands. `BANK_ROWS_FROM_POSITIONS: False`
   turns it off.

A statement the text reads completely is never read a second way, so its result cannot
change. Either reader's rows go through the same balance checks.

3. **Scanned bank statements** (`ocr_layout`, `sources.ocr_pdf_words`): Tesseract's words with
   their boxes go through the same column reader. Used unless the reading finds no rows at
   all; pages that do not add up go to the vision model page by page, as in the table below.
   A model answer that leaves a page without rows never replaces that page's rows.

## When Qwen is asked

| Situation | Qwen? |
|---|---|
| Digital PDF, every check passes | No |
| Digital PDF, summary labels missing (no balance or period labels) | Once, page 1, summary only |
| Digital PDF, lines not understood / stretch not adding up / rows without date or amount on page N | Page N only (`fallback_page`) |
| Closing balance off and no row-level problem narrows it | Pages with rows |
| Debit/credit ambiguous only | No: Qwen reads the same text and cannot see columns; rows are flagged for the reviewer |
| Repeated rows | No: flagged for the reviewer |
| Row layout code does not recognise | Yes, page by page (`row_layout_not_recognised`) |
| Scanned bank statement, OCR rows add up | No |
| Scanned bank statement, page N does not add up | Page N only, vision |
| Scan (no column heading found) or photo | Yes, vision, page by page; OCR checks its numbers |

A balance mismatch is first worked through in Python: each stretch between printed balances
is solved for the split into withdrawals and deposits, copied balances are dropped, and
printed totals and counts are compared. Only rows Python still cannot explain go to Qwen.

If Qwen times out, is unreachable or returns invalid JSON (after one retry) during a
fallback, the PDF text reading is stored, the outcome is `failed`, and the review page says
which pages to check. The document does not fail.

## Review page issues

- `extraction_fallback`: pages Qwen read (or whose Qwen reading was not better), and why.
- `extraction_fallback_failed`: Qwen could not be asked; only the PDF text was used.
- `extraction_lines_not_understood`, `extraction_duplicate_rows`: gaps no other check reports.

Balance, running balance, printed totals, row and per-card checks are unchanged.

## Files

| File | Role |
|---|---|
| `extraction/quality.py` | quality statuses, problems, extraction record (pure Python) |
| `extraction/bank_processor.py` | bank rows from text, page merge, balance settlement |
| `services/bank_extraction.py` | text first, page-specific fallback, both readings kept |
| `services/card_extraction.py` | records how a card statement was read |
| `services/model_calls.py` | records each Qwen call (purpose, page, time, tokens) |
| `providers/ollama.py` | passes Ollama's token counts on (`prompt_eval_count`, `eval_count`) |
| `services/validation.py` | review page issues from the record |

## Amounts, rows on the page and long invoices

- Amounts: `$ € £ ¥ ₹` and ISO codes (CAD, USD, EUR, GBP, ...) are read; the European
  form `1.234,56` and spaces or apostrophes as thousands separators too. A bare `$` is the
  default currency, with a warning to check it.
- Row on the page: the review table's row number opens the page in the viewer with the
  row's own printed line cut out (`lines/<id>/snippet.png`), found by its amount, words
  and day in the PDF's text. Digital PDFs only; scans show the whole page.
- Long digital invoices and receipts whose text is longer than `MAX_TEXT_CHARS` are read
  in parts at page boundaries and joined (line items in order, the header from the first
  part, totals from the last); the review page shows `read_in_parts`. Statements are
  still refused when too long: their balances need every row in one reading. With the
  default `INTAKE_SPLIT_BY=page` every page is a document of its own anyway; this
  matters with `INTAKE_SPLIT_BY=invoice`.

## Risks and limits

- Rows the balances cannot tell apart (equal amounts in and out) need a person; a later
  step could send only those pages' images to the vision model to read the columns.
- A text layout no rule recognises still goes to Qwen for every page with amounts.
- Scans depend on the vision model and OCR quality; they are always reviewed.
- OCR is on by default because scans are already processed in production
  (`OCR_ENABLED`, `OCR_COMMAND`); set `OCR_ENABLED: False` to turn it off.
- No extraction is 100% accurate: every result goes to a person for approval.
