"""Namespaced settings for the app.

The host project sets ``DOCUMENT_INTAKE = {...}`` in its settings. Any key it leaves out
falls back to the defaults below. Read values through ``intake_settings`` so overrides in
tests (``override_settings``) are picked up.
"""

from typing import Any

from django.conf import settings
from django.core.signals import setting_changed

DEFAULTS: dict[str, Any] = {
    # Upload validation
    "MAX_UPLOAD_BYTES": 25 * 1024 * 1024,
    "ALLOWED_MIME_TYPES": {
        "application/pdf": (".pdf",),
        "image/jpeg": (".jpg", ".jpeg"),
        "image/png": (".png",),
        # iPhone photos. Turned into JPEG on arrival (services/upload.py): the rest of the
        # pipeline only ever sees PDF, JPEG and PNG.
        "image/heic": (".heic", ".heif"),
        "image/heif": (".heif", ".heic"),
    },
    # Images above this many pixels are rejected (decompression-bomb guard).
    "MAX_IMAGE_PIXELS": 50_000_000,
    # Django storage alias for documents. It must not be publicly served.
    "STORAGE_ALIAS": "intake_private",
    "UPLOAD_PATH_PREFIX": "intake",
    # Extraction
    "PROVIDER_CLASS": "document_intake.providers.ollama.OllamaProvider",
    "OLLAMA_BASE_URL": "http://localhost:11434",
    "OLLAMA_VISION_MODEL": "",
    "OLLAMA_TEXT_MODEL": "",
    "OLLAMA_TIMEOUT_SECONDS": 180,
    "OLLAMA_CONNECT_TIMEOUT_SECONDS": 10,
    # Context window requested from Ollama. Its own default is small and would silently
    # cut long statements, so we always set it explicitly.
    "OLLAMA_NUM_CTX": 16384,
    # Layers of the vision model Ollama puts on the GPU (Ollama's num_gpu), for page images
    # only. None: Ollama decides. 0: the CPU reads page images, for a GPU on which Ollama
    # crashes while reading an image (seen: Ollama 0.40 on Quadro M5000). Slower; raise
    # OLLAMA_TIMEOUT_SECONDS with it. Requests without an image keep their GPU.
    "OLLAMA_VISION_NUM_GPU": None,
    # How the JSON schema reaches the model. "prompt": written into the user message and
    # checked afterwards. "format": Ollama's constrained decoding. With "format", models
    # closed the transactions list early on long statements (2 of 27 rows), so it is opt-in.
    "OLLAMA_SCHEMA_MODE": "prompt",
    # Document chat ("ask about your documents"): the model picks tools, code reads the
    # numbers from the database. Empty CHAT_MODEL: OLLAMA_TEXT_MODEL, else the vision model.
    # The model needs tool calling (qwen2.5:7b has it).
    "CHAT_ENABLED": True,
    "CHAT_MODEL": "",
    "CHAT_TIMEOUT_SECONDS": 120,
    "CHAT_NUM_CTX": 8192,
    "CHAT_MAX_TOOL_ROUNDS": 4,
    "CHAT_MAX_HISTORY": 10,
    "CHAT_MAX_ROWS": 25,
    # Transactions listed on the page under an answer about one statement (not sent to
    # the model).
    "CHAT_TABLE_MAX_ROWS": 1000,
    "CHAT_RATE": "30/minute",
    # In-call retries for transport errors / malformed JSON before the task-level retry.
    "OLLAMA_MAX_RETRIES": 2,
    "OLLAMA_RETRY_BACKOFF_SECONDS": 2.0,
    # Celery task retries for provider outages, with exponential backoff.
    "TASK_MAX_RETRIES": 3,
    "TASK_RETRY_BACKOFF_SECONDS": 30,
    # Size guards. Documents beyond these fail clearly instead of being silently truncated.
    "MAX_PAGES": 20,
    # Card and bank statements send one page per request; other documents send all at once.
    "MAX_VISION_PAGES": 12,
    "MAX_TEXT_CHARS": 48_000,
    "RENDER_DPI": 150,
    "MAX_IMAGE_EDGE_PX": 2000,
    # OCR of scans and photos (Tesseract). Its text does not go to the model: it is a second,
    # independent reading used to check the model's numbers, like a PDF's own text layer.
    # When the command is missing, OCR is skipped and the vision model's answer stands alone.
    # Card statements: read the transactions straight from the PDF text when every row there
    # has its dates and amount; the model is then used only for what the text does not show.
    "CARD_ROWS_FROM_TEXT": True,
    # Bank statements: rows read from the PDF text when its lines have the usual shape
    # (date, description, amount, balance); otherwise the model copies each page and code
    # decides withdrawals and deposits from the printed balances (``bank_processor``).
    # BANK_MODEL_BY_PAGE False keeps the older single request for the whole statement.
    "BANK_ROWS_FROM_TEXT": True,
    "BANK_MODEL_BY_PAGE": True,
    # Bank statements whose lines the text reader does not recognise: rows read from where
    # each amount sits under the column headings below (``bank_layout``). Used only when the
    # text reading is not complete, and kept only when the same checks find it better.
    "BANK_ROWS_FROM_POSITIONS": True,
    # Scanned bank statements (PDF): the same column reader on Tesseract's words, before any
    # model. Pages whose rows do not add up to the printed balances still go to the vision
    # model, one page at a time. Needs OCR_ENABLED.
    "BANK_ROWS_FROM_OCR": True,
    # Words in a column heading, per column. A bank's own wording goes here, not in code.
    # A heading line needs a balance column and a withdrawal and a deposit (or an amount) one.
    "BANK_COLUMN_HEADINGS": {
        "balance": ["balance"],
        "debit": [
            "withdrawals",
            "withdrawal",
            "withdrawn",
            "debits",
            "debit",
            "debited",
            "cheques",
            "cheque",
            "charges",
            "payments",
        ],
        "credit": ["deposits", "deposit", "credits", "credit", "credited", "receipts"],
        "amount": ["amount", "amounts"],
        "date": ["date"],
        "description": ["description", "details", "particulars", "transaction", "transactions"],
    },
    "OCR_ENABLED": True,
    "OCR_COMMAND": "tesseract",
    "OCR_LANGUAGES": "eng",
    # Tesseract page segmentation mode; 4 keeps a statement's rows as lines.
    "OCR_PAGE_MODE": 4,
    # A second reading of each page in this mode (11: sparse text, every word wherever it
    # is) adds the amounts the first one missed, such as those in shaded summary boxes. They
    # are only used to check the model's numbers. 0 turns the second reading off.
    "OCR_AMOUNTS_PAGE_MODE": 11,
    "OCR_TIMEOUT_SECONDS": 60,
    # Scanned PDFs are rendered again for OCR at this resolution, sharper than the page
    # images the vision model gets (INTAKE_MAX_IMAGE_EDGE_PX). Scans read for word positions
    # (BANK_ROWS_FROM_OCR) use mode 6 (one block: a row's amounts stay on one line).
    "OCR_DPI": 300,
    "OCR_POSITIONS_PAGE_MODE": 6,
    # Pages of one scan read by Tesseract at the same time (each on its own CPU core). The
    # text is the same as page by page; only the time changes. 1: one page at a time.
    "OCR_PARALLEL_PAGES": 4,
    # Which OCR reads scans: "tesseract" (the default, as before) or "paddle" (PaddleOCR,
    # an optional install: the "paddle" extra, see docs/PADDLE_OCR.md). Whatever is chosen,
    # the reading is used the same way: words with positions for the column reader, text
    # for the checks. When PaddleOCR is chosen but cannot load, Tesseract is used.
    "OCR_ENGINE": "tesseract",
    # PaddleOCR: recognition language, and CPU threads per worker process (each Celery
    # process loads its own copy; pages are read one at a time inside a process).
    "PADDLE_OCR_LANG": "en",
    "PADDLE_OCR_CPU_THREADS": 8,
    # Where PaddleOCR runs: "cpu", "gpu" (the first GPU) or "gpu:1". A GPU needs the GPU
    # build of Paddle (docs/PADDLE_OCR.md); when it cannot be used, the CPU reads.
    "PADDLE_OCR_DEVICE": "cpu",
    # What the model gets for a scan or photo: "image" (default, the page images) or
    # "ocr_text" (the OCR text of the pages, no image). Text needs no vision model, so it runs
    # where images cannot (OLLAMA_VISION_NUM_GPU=0 keeps only image calls on the CPU) and is
    # much faster, but OCR misreadings reach the model unseen. A page whose OCR text is
    # shorter than MIN_TEXT_CHARS_PER_PAGE is still sent as an image.
    "SCAN_INPUT": "image",
    # A scan with an earlier OCR's text hidden behind the image (iLovePDF, ocrmypdf, Acrobat
    # "searchable PDF") is read as a scan: its hidden text is ignored and the page image is
    # read by our OCR. False: that hidden text is used like a digital PDF's.
    "IGNORE_HIDDEN_TEXT_LAYER": True,
    # A bank or card statement PDF holding several statements is split into one document
    # per statement, only where the bank, the account number or the statement period
    # changes (document_intake/extraction/statement_split.py).
    "SPLIT_STATEMENTS": True,
    # ... and also where the printed page numbers start again ("Page 1 of 22" after "Page 5
    # of 5") on a page that looks like a statement's first page, even when bank, account and
    # period are printed in a form the code does not read.
    "SPLIT_ON_PAGE_RESTART": True,
    # oneDNN (MKL-DNN) speeds Paddle up on Intel CPUs, but some Paddle 3 builds fail with it
    # ("ConvertPirAttribute2RuntimeAttribute not support"). Off unless turned on.
    "PADDLE_OCR_MKLDNN": False,
    # Lines PaddleOCR is less sure of than this (0 to 1) are left out, as Tesseract's are.
    "PADDLE_OCR_MIN_SCORE": 0.3,
    # A PDF page counts as having a usable text layer above this many characters.
    "MIN_TEXT_CHARS_PER_PAGE": 40,
    "DEFAULT_CURRENCY": "CAD",
    # Credit card statement summary: label phrases per value, read from the PDF text. Add a
    # bank's own wording here. Spaces are optional and "&" also matches "and" and "/".
    "CARD_SUMMARY_LABELS": {
        "previous_balance": [
            "previous statement balance",
            "previous account balance",
            "previous balance",
            "balance from last statement",
            "last statement balance",
        ],
        "new_balance": [
            "total new balance",
            "new account balance",
            "new balance",
            "account balance",
            "total balance",
        ],
        "payments_and_credits": [
            "payments & other credits",
            "payments & credits",
            "total credits",
        ],
        "payments": ["payments"],
        "purchases_and_other_charges": [
            "purchases & other charges",
            "purchases & charges",
            "purchases & debits",
            "total charges",
        ],
        "net_purchases": ["net purchases", "purchases"],
        "cash_advances": ["cash advances", "cash advance", "funds advances", "funds advance"],
        "interest": ["interest"],
        "fees": ["fees"],
        "adjustments": ["adjustments"],
        "other_charges": ["other charges"],
        "other_credits": ["other credits"],
        # Not used in any check. A bare "Limit" / "Available" (CIBC's side box) is matched
        # only where an amount follows; a cash advance limit is kept apart.
        "credit_limit": ["credit limit", "account limit", "card limit", "credit line", "limit"],
        "available_credit": ["available credit", "credit available", "available"],
        "cash_advance_limit": ["cash advance limit", "cash limit", "cash advance credit limit"],
        "minimum_payment": [
            "minimum payment due",
            "minimum amount due",
            "minimum payment",
            "minimum due",
        ],
    },
    # Bank statement summary labels, read from the PDF text like the card labels above.
    "BANK_SUMMARY_LABELS": {
        "opening_balance": [
            "opening balance",
            "balance forward",
            "balance brought forward",
            "previous balance",
            "beginning balance",
            "starting balance",
        ],
        "closing_balance": ["closing balance", "ending balance", "new balance"],
        "total_debits": [
            "total cheques & debits",
            "total withdrawals & debits",
            "total debits",
            "total withdrawals",
            "total amount - debits",
            "total amounts debited",
            "withdrawals",
        ],
        "total_credits": [
            "total deposits & credits",
            "total credits",
            "total deposits",
            "total amount - credits",
            "total amounts credited",
            "deposits",
        ],
    },
    # Institution names found in a statement's text (name shown, pattern).
    "BANK_NAMES": [
        ("BMO Bank of Montreal", r"\bBMO\b|Bank\s*of\s*Montreal"),
        ("RBC Royal Bank", r"Royal\s*Bank\s*of\s*Canada|\bRBC\b"),
        ("CIBC", r"\bCIBC\b"),
        ("TD Canada Trust", r"TD\s*Canada\s*Trust|\bTD\s*Bank\b|Toronto\s*-?\s*Dominion"),
        ("Scotiabank", r"Scotiabank|Bank\s*of\s*Nova\s*Scotia"),
        ("National Bank", r"National\s*Bank\s*of\s*Canada|Banque\s*Nationale"),
        ("Desjardins", r"Desjardins"),
        ("HSBC", r"\bHSBC\b"),
        ("Tangerine", r"\bTangerine\b"),
        ("ATB Financial", r"\bATB\s*Financial\b"),
        ("Laurentian Bank", r"Laurentian\s*Bank"),
        ("EQ Bank", r"\bEQ\s*Bank\b"),
    ],
    # Validation
    "AMOUNT_TOLERANCE": "0.01",
    "EXPECTED_TAX_RATE": "0.13",  # Ontario HST, warning only
    # Same-value entries (specification, section 8): the operator chooses what to keep.
    # SAME_VALUE_CHECK: turn the rule off only on the host's explicit decision.
    # SAME_VALUE_DATE_WINDOW_DAYS: entries of other documents are compared within +/- days.
    # SAME_VALUE_OPPOSITE_SIDES: also flag one money-out and one money-in of the same amount.
    "SAME_VALUE_CHECK": True,
    "SAME_VALUE_DATE_WINDOW_DAYS": 7,
    "SAME_VALUE_OPPOSITE_SIDES": False,
    # Ledger accounts of the proposed journal entries (sections 3.1, 5.2, 6.2, 7.2) and of
    # the common export record (section 10). A reviewer's "Account" field replaces the
    # expense (or revenue) account of one document.
    # Accounts proposed for statement rows (extraction/categories.py), tried in order after
    # the account a reviewer chose for the same merchant on an approved document. "match":
    # a regular expression on the description (case ignored); "side": "out" (money out, a
    # card charge), "in", or "" for both. Only a proposal: the reviewer can change it.
    # Dates in the QuickBooks exports (qbo_journal, iif): strftime format. MM/DD/YYYY is
    # what QuickBooks Desktop and North American QuickBooks Online companies read.
    "QUICKBOOKS_DATE_FORMAT": "%m/%d/%Y",
    "ACCOUNT_RULES": [
        {
            "match": r"\b(hydro|enbridge|alectra|electricity|natural gas|utilit)",
            "account": "Utilities",
            "side": "out",
        },
        {
            "match": r"\b(bell|rogers|telus|fido|koodo|freedom mobile|internet|wireless)\b",
            "account": "Telephone and Internet",
            "side": "out",
        },
        {
            "match": r"\b(petro[- ]?canada|esso|shell|husky|ultramar|pioneer|fuel)\b",
            "account": "Fuel",
            "side": "out",
        },
        {"match": r"\b(parking|impark)\b", "account": "Parking", "side": "out"},
        {"match": r"\binsuran", "account": "Insurance", "side": "out"},
        {"match": r"\b(rent|lease|leasing)\b", "account": "Rent", "side": "out"},
        {"match": r"\b(payroll|wages|salary)\b", "account": "Wages", "side": "out"},
        {
            "match": r"\b(wsib|cra|receiver general)\b",
            "account": "Taxes and Licences",
            "side": "out",
        },
        {
            "match": r"\b(moneris settlement|square|stripe|shopify|uber holdings|skipthedishes)\b",
            "account": "Sales",
            "side": "in",
        },
    ],
    "LEDGER_ACCOUNTS": {
        "bank": "Bank",
        "cash": "Cash",
        "credit_card": "Credit Card",
        "expense": "Uncategorized Expense",
        "income": "Uncategorized Income",
        "revenue": "Revenue",
        "input_tax": "Input Tax",
        "output_tax": "Output Tax",
        "payable": "Accounts Payable",
        "receivable": "Accounts Receivable",
        "tips": "Meals and Entertainment",
        "interest": "Interest Expense",
        "bank_charges": "Bank Charges",
    },
    # Access control. A portal swaps these for its own role / client-assignment rules.
    # PERMISSION_CLASSES: DRF permission classes for every API view.
    # DOCUMENT_SCOPE: function (user, queryset) -> queryset of documents the user may see.
    "PERMISSION_CLASSES": ("document_intake.api.permissions.IsOwnerOrStaff",),
    "DOCUMENT_SCOPE": "document_intake.services.access.default_document_scope",
    # REVIEW_PERMISSION_CLASSES: added on top for editing, approving, rejecting, exporting.
    # Standalone default lets the uploader review; a portal sets staff-only classes so
    # clients can upload but never approve accounting entries.
    "REVIEW_PERMISSION_CLASSES": ("document_intake.api.permissions.IsOwnerOrStaff",),
    # Feature flags
    "FEATURE_AUTO_CLASSIFY": True,
    "FEATURE_DUPLICATE_DETECTION": True,
    # Exact duplicates go straight to status "duplicate" and are not sent to the model.
    "SKIP_EXTRACTION_FOR_DUPLICATES": True,
    # A PDF with several invoices or receipts (one after another, each with its own total)
    # is split into one document per invoice before extraction (extraction/page_split.py).
    "SPLIT_MULTI_DOCUMENT_PDFS": True,
    # How: "page" makes every page a document of its own (10 pages, 10 documents);
    # "invoice" keeps the pages of one invoice together (extraction/page_split.py).
    "SPLIT_BY": "page",
    # "Send to portal" on the review page: the document's data as JSON, POSTed to this
    # address with "Authorization: Bearer <token>". Empty: the button is not shown.
    "PORTAL_EXPORT_URL": "",
    "PORTAL_EXPORT_TOKEN": "",
    "PORTAL_EXPORT_TIMEOUT_SECONDS": 30,
    # The MSC portal's scan API (docs/INTEGRATION.md, section 11). Staff click Scan in the
    # portal; /scan?code=... opens the document here; "Send to portal" sends the Excel back.
    # PORTAL_API_URL is the base, e.g. https://portal.example/scan-api/v1/. Empty: off.
    # PORTAL_API_KEY goes in "Authorization: Bearer <key>"; it is never logged or shown.
    "PORTAL_API_URL": "",
    "PORTAL_API_KEY": "",
    # "Back to portal" in the top bar of every page opens this address. Empty: no button.
    "PORTAL_HOME_URL": "",
    "PORTAL_API_TIMEOUT_SECONDS": 30,
    # Waits between tries of a document download that failed (no answer, 429, 5xx, or a
    # file whose size or SHA-256 does not match); then the download is shown as failed.
    "PORTAL_DOWNLOAD_RETRY_SECONDS": (10, 30, 60, 120, 300),
    # Waits between tries of an Excel the portal did not take (no answer, 429, 5xx); after
    # the last one, PORTAL_SEND_RETRY_EVERY_SECONDS until it is taken.
    "PORTAL_SEND_RETRY_SECONDS": (60, 300, 900),
    "PORTAL_SEND_RETRY_EVERY_SECONDS": 3600,
}


class IntakeSettings:
    """Attribute access to DOCUMENT_INTAKE with defaults; cached until settings change."""

    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name not in DEFAULTS:
            raise AttributeError(f"Unknown DOCUMENT_INTAKE setting: {name}")
        if name not in self._cache:
            user = getattr(settings, "DOCUMENT_INTAKE", {})
            self._cache[name] = user.get(name, DEFAULTS[name])
        return self._cache[name]

    def reload(self) -> None:
        self._cache.clear()


intake_settings = IntakeSettings()


def _reload(*, setting: str, **_: Any) -> None:
    if setting == "DOCUMENT_INTAKE":
        intake_settings.reload()


setting_changed.connect(_reload)
