"""INTAKE_OCR_ENGINE=paddle: PaddleOCR reads scans instead of Tesseract.

PaddleOCR itself is not installed here: a fake engine answers like ``PaddleOCR.predict``
(rec_texts, rec_scores, rec_boxes in pixels). Names and amounts are invented.
"""

from __future__ import annotations

import io
import stat
import sys
import types
from typing import Any

import pytest
from PIL import Image

from document_intake.extraction import bank_layout, ocr_layout, paddle_ocr, sources
from document_intake.extraction import bank_processor as bank
from document_intake.tests.unit.test_sources import scanned_pdf

DPI = 300

# A statement page as PaddleOCR boxes it: one box per phrase, the columns apart.
# (text, score, [x0, y0, x1, y1]) in pixels at 300 dpi.
STATEMENT_LINES = [
    ("Harbour Bank statement of account", 0.98, [160, 300, 1000, 340]),
    ("DESCRIPTION", 0.97, [400, 420, 640, 455]),
    ("WITHDRAWALS/DEBITS", 0.95, [1150, 420, 1500, 455]),
    ("DEPOSITS/CREDITS", 0.95, [1560, 420, 1880, 455]),
    ("DATE", 0.96, [1930, 420, 2020, 455]),
    ("BALANCE", 0.97, [2160, 420, 2340, 455]),
    ("BALANCE FORWARD", 0.96, [400, 480, 720, 515]),
    ("1229", 0.93, [1940, 480, 2010, 515]),
    ("500.00", 0.97, [2220, 480, 2340, 515]),
    ("DEPOSIT", 0.97, [400, 530, 560, 565]),
    ("922.68", 0.98, [1760, 530, 1880, 565]),
    ("CARD DEP CR", 0.90, [430, 580, 650, 615]),
    ("INSURANCE", 0.97, [400, 630, 600, 665]),
    ("98,15", 0.96, [1400, 630, 1500, 665]),  # a comma for the dot, as OCR reads it
    ("0102", 0.94, [1940, 630, 2010, 665]),
    ("1,324.53", 0.97, [2180, 630, 2340, 665]),
    ("~", 0.12, [900, 700, 920, 720]),  # a speck PaddleOCR is not sure of
]


class FakePaddle:
    def __init__(self, lines: list[tuple[str, float, list[float]]]) -> None:
        self.lines = lines
        self.pages = 0

    def predict(self, image: Any) -> list[dict[str, Any]]:
        self.pages += 1
        return [
            {
                "rec_texts": [text for text, _, _ in self.lines],
                "rec_scores": [score for _, score, _ in self.lines],
                "rec_boxes": [box for _, _, box in self.lines],
            }
        ]


@pytest.fixture
def no_tesseract(tmp_path, settings):
    """A Tesseract that fails if it is ever run."""
    script = tmp_path / "no-tesseract"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(3)\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_COMMAND": str(script)}


@pytest.fixture
def paddle(settings, monkeypatch):
    """PaddleOCR chosen, and loaded as the fake engine (numpy faked too: it comes with
    PaddleOCR, which is not installed in the tests)."""
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_ENGINE": "paddle"}
    monkeypatch.setattr(paddle_ocr, "_engine", None)
    monkeypatch.setattr(paddle_ocr, "_failed", False)
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(asarray=lambda image: image))

    def use(lines: list[tuple[str, float, list[float]]]) -> FakePaddle:
        engine = FakePaddle(lines)
        monkeypatch.setattr(paddle_ocr, "_engine", engine)
        return engine

    return use


# ------------------------------------------------------------------- words from lines


def test_each_word_gets_its_share_of_the_box() -> None:
    words = ocr_layout.words_from_lines([("AB CDEF", 0.9, [0, 0, 700, 30])], dpi=72)
    assert [(w["text"], w["x0"], w["x1"]) for w in words] == [
        ("AB", 0.0, 200.0),
        ("CDEF", 300.0, 700.0),
    ]


def test_boxes_are_turned_into_points_and_unsure_lines_left_out() -> None:
    words = ocr_layout.words_from_lines(
        [("70,00", 0.9, [300, 600, 450, 650]), ("~", 0.1, [0, 0, 10, 10])], DPI, 0.3
    )
    assert words == [{"text": "70.00", "x0": 72.0, "x1": 108.0, "top": 144.0, "bottom": 156.0}]


def test_words_of_one_visual_line_share_one_top() -> None:
    words = ocr_layout.words_from_lines(
        [("DEPOSIT", 0.9, [100, 500, 300, 540]), ("922.68", 0.9, [1500, 504, 1620, 544])], DPI
    )
    assert words[0]["top"] == words[1]["top"]


# ------------------------------------------------------------------- the engine choice


def test_a_scan_read_by_paddle_is_placed_under_the_column_headings(paddle, no_tesseract) -> None:
    engine = paddle(STATEMENT_LINES)
    pages = sources.ocr_pdf_words(scanned_pdf(1))
    assert engine.pages == 1

    lines = bank_layout.pages_from_positions(
        pages,
        {
            "balance": ["balance"],
            "debit": ["withdrawals", "debits"],
            "credit": ["deposits", "credits"],
            "date": ["date"],
            "description": ["description"],
        },
        ocr=True,
    )
    assert lines is not None
    statement = bank.rows_from_text(lines)
    assert statement is not None
    assert [(str(row.amount), row.column, str(row.balance)) for row in statement.rows] == [
        ("922.68", "credit", "None"),
        ("98.15", "debit", "1324.53"),
    ]
    assert statement.rows[0].description == "DEPOSIT CARD DEP CR"  # the line under it joins
    assert "INSURANCE" in statement.rows[1].description


def test_scan_text_for_the_checks_is_read_by_paddle(paddle, no_tesseract) -> None:
    paddle(STATEMENT_LINES)
    text = sources.ocr_pdf_text(scanned_pdf(2))
    assert text.count("--- Page") == 2
    assert "BALANCE FORWARD 1229 500.00" in text
    assert "~" not in text


def test_without_paddle_installed_tesseract_reads_the_scan(settings, monkeypatch) -> None:
    """PaddleOCR is not installed in the tests: choosing it falls back to Tesseract."""
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_ENGINE": "paddle"}
    monkeypatch.setattr(paddle_ocr, "_engine", None)
    monkeypatch.setattr(paddle_ocr, "_failed", False)
    monkeypatch.setitem(sys.modules, "paddleocr", None)  # import fails, as when not installed
    read = []
    monkeypatch.setattr(sources, "each_page", lambda fn, pngs: read.extend(pngs) or ["Page text"])

    assert sources.ocr_pdf_text(scanned_pdf(1)) == "--- Page 1 ---\nPage text"
    assert len(read) == 1
    with pytest.raises(paddle_ocr.Unavailable):
        paddle_ocr._load()  # tried once per process, not again for every page


def test_a_page_paddle_fails_on_is_read_by_tesseract(paddle, monkeypatch) -> None:
    engine = paddle(STATEMENT_LINES)

    def broken(image: Any) -> list[dict[str, Any]]:
        raise RuntimeError("paddle crashed")

    engine.predict = broken  # type: ignore[method-assign]
    monkeypatch.setattr(sources, "each_page", lambda fn, pngs: [[{"text": "x"}] for _ in pngs])
    assert sources.ocr_pdf_words(scanned_pdf(2)) == [[{"text": "x"}], [{"text": "x"}]]


def test_tesseract_stays_the_default(settings, monkeypatch) -> None:
    assert settings.DOCUMENT_INTAKE.get("OCR_ENGINE", "tesseract") == "tesseract"
    assert not paddle_ocr.chosen()

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("PaddleOCR must not be used")

    monkeypatch.setattr(paddle_ocr, "_load", never)
    monkeypatch.setattr(sources, "each_page", lambda fn, pngs: ["Page text" for _ in pngs])
    assert sources.ocr_pdf_text(scanned_pdf(1)) == "--- Page 1 ---\nPage text"


# ------------------------------------------------------------------- CPU or GPU


class FakePaddleOCR:
    """Records how PaddleOCR was created; ``fail_on`` devices raise like a card Paddle
    cannot use."""

    made: list[dict[str, Any]] = []
    fail_on: tuple[str, ...] = ()
    fail_predict_on: tuple[str, ...] = ()

    def __init__(self, **options: Any) -> None:
        if options["device"] in self.fail_on:
            raise RuntimeError("no kernel image is available for execution on the device")
        self.device = options["device"]
        FakePaddleOCR.made.append(options)

    def predict(self, image: Any) -> list[dict[str, Any]]:
        if self.device in self.fail_predict_on:
            raise RuntimeError("cudaErrorNoKernelImageForDevice")
        return FakePaddle(STATEMENT_LINES[:2]).predict(image)


@pytest.fixture
def fake_paddle(settings, monkeypatch):
    """PaddleOCR and Paddle themselves, faked; returns a function that picks the device
    and whether this Paddle build has GPU support."""
    monkeypatch.setattr(paddle_ocr, "_engine", None)
    monkeypatch.setattr(paddle_ocr, "_failed", False)
    monkeypatch.setattr(paddle_ocr, "_device", "cpu")
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(asarray=lambda image: image))
    monkeypatch.setitem(sys.modules, "paddleocr", types.SimpleNamespace(PaddleOCR=FakePaddleOCR))
    monkeypatch.setattr(FakePaddleOCR, "made", [])
    monkeypatch.setattr(FakePaddleOCR, "fail_on", ())
    monkeypatch.setattr(FakePaddleOCR, "fail_predict_on", ())

    def use(device: str, cuda: bool = True) -> None:
        settings.DOCUMENT_INTAKE = {
            **settings.DOCUMENT_INTAKE,
            "OCR_ENGINE": "paddle",
            "PADDLE_OCR_DEVICE": device,
        }
        built = types.SimpleNamespace(is_compiled_with_cuda=lambda: cuda)
        monkeypatch.setitem(sys.modules, "paddle", types.SimpleNamespace(device=built))

    return use


def test_the_cpu_is_the_default(fake_paddle) -> None:
    fake_paddle("")
    paddle_ocr._load()
    (options,) = FakePaddleOCR.made
    assert options["device"] == "cpu"
    assert options["cpu_threads"] == 8


@pytest.mark.parametrize("device", ["gpu", "gpu:1", "GPU:1 "])
def test_paddle_runs_on_the_gpu_chosen(fake_paddle, device) -> None:
    fake_paddle(device)
    paddle_ocr._load()
    (options,) = FakePaddleOCR.made
    assert options["device"] == device.strip().lower()
    assert "cpu_threads" not in options  # CPU-only options are not sent to a GPU
    assert paddle_ocr._device == device.strip().lower()


@pytest.mark.parametrize("device", ["cuda", "gpu:x", "metal"])
def test_an_unknown_device_is_the_cpu(fake_paddle, device) -> None:
    fake_paddle(device)
    paddle_ocr._load()
    assert FakePaddleOCR.made[0]["device"] == "cpu"


def test_a_cpu_build_of_paddle_reads_on_the_cpu(fake_paddle, caplog) -> None:
    fake_paddle("gpu", cuda=False)
    paddle_ocr._load()
    assert [o["device"] for o in FakePaddleOCR.made] == ["cpu"]
    assert "PaddleOCR cannot use the GPU, using the CPU" in caplog.text


def test_a_gpu_paddle_cannot_load_on_reads_on_the_cpu(fake_paddle, monkeypatch) -> None:
    fake_paddle("gpu")
    monkeypatch.setattr(FakePaddleOCR, "fail_on", ("gpu",))
    paddle_ocr._load()
    assert paddle_ocr._device == "cpu"
    assert [o["device"] for o in FakePaddleOCR.made] == ["cpu"]


def test_a_page_the_gpu_fails_on_is_read_again_on_the_cpu(fake_paddle, monkeypatch, caplog):
    fake_paddle("gpu")
    monkeypatch.setattr(FakePaddleOCR, "fail_predict_on", ("gpu",))
    page = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(page, "PNG")
    lines = paddle_ocr._lines(page.getvalue())
    assert [text for text, _, _ in lines] == [STATEMENT_LINES[0][0], STATEMENT_LINES[1][0]]
    assert [o["device"] for o in FakePaddleOCR.made] == ["gpu", "cpu"]
    assert paddle_ocr._device == "cpu"  # the rest of this process reads on the CPU
    assert "PaddleOCR failed on the GPU, using the CPU" in caplog.text
