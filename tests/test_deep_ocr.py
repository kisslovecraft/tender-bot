from __future__ import annotations

from pathlib import Path

import pytest

from tender_bot.deep import extract as extract_module
from tender_bot.deep import pdf_reader
from tender_bot.deep.ocr import (
    OCRPagesResult,
    OCRSettings,
    _parse_tesseract_tsv,
    _words_to_text,
    tesseract_languages,
)


def _blank_pdf(path: Path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    document = pymupdf.open()
    document.new_page(width=200, height=200)
    document.save(str(path))
    document.close()


def test_ocr_settings_defaults() -> None:
    settings = OCRSettings()

    assert settings.enabled is True
    assert settings.engine == "auto"
    assert settings.max_pages >= 1
    assert settings.dpi >= 100
    assert "ru" in settings.languages


def test_tesseract_language_mapping() -> None:
    assert tesseract_languages(("ru", "en-US")) == ("rus", "eng")
    assert tesseract_languages(("en",)) == ("eng",)


def test_text_quality_separates_clean_and_broken_ocr() -> None:
    clean = "Текущий ремонт кровельного покрытия библиотеки"
    broken = "ТDудозатDаты Dабочих и экспJlyamaцш машпн"
    assert pdf_reader.text_quality(clean) > 0.95
    assert pdf_reader.text_quality(broken) < 0.7


def test_tesseract_tsv_preserves_table_columns() -> None:
    raw = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
            "left\ttop\twidth\theight\tconf\ttext",
            "5\t1\t1\t1\t1\t1\t10\t20\t40\t12\t95\tНаименование",
            "5\t1\t1\t1\t1\t2\t200\t20\t40\t12\t95\tЦена",
            "5\t1\t1\t1\t1\t3\t400\t20\t30\t12\t95\tСумма",
            "5\t1\t1\t1\t2\t1\t10\t40\t60\t12\t95\tКровля",
            "5\t1\t1\t1\t2\t2\t200\t40\t40\t12\t95\t100",
            "5\t1\t1\t1\t2\t3\t400\t40\t30\t12\t95\t100",
        ]
    )
    words = _parse_tesseract_tsv(raw)
    text = _words_to_text(words)

    assert "Наименование | Цена | Сумма" in text
    assert "Кровля | 100 | 100" in text


def test_scanned_pdf_uses_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "scan.pdf"
    _blank_pdf(path)

    def fake_ocr(pdf_path, *, pages=None, settings=None, **kwargs):
        return OCRPagesResult(
            pages={0: "ЗАДАНИЕ на текущий ремонт кровельного покрытия"},
            language="rus+eng",
            engine="tesseract",
            total_pages=1,
            requested=1,
        )

    monkeypatch.setattr(pdf_reader, "ocr_pdf_pages", fake_ocr)
    result = pdf_reader.read_pdf(path, OCRSettings(engine="tesseract"))

    assert "ремонт кровельного покрытия" in result.text
    assert "Tesseract" in result.note
    assert result.ocr_pages == 1


def test_bad_text_layer_is_replaced_by_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "smeta.pdf"
    path.write_bytes(b"not a real pdf")
    monkeypatch.setattr(
        pdf_reader,
        "_read_layers",
        lambda pdf_path, pymupdf: (
            ["ТDудозатDаты Dабочих и экспJlyamaцш машпн"],
            [0.2],
        ),
    )

    def fake_ocr(pdf_path, *, pages=None, settings=None, **kwargs):
        return OCRPagesResult(
            pages={0: "Трудозатраты рабочих и эксплуатация машин"},
            language="rus",
            engine="tesseract",
            total_pages=1,
            requested=1,
        )

    monkeypatch.setattr(pdf_reader, "ocr_pdf_pages", fake_ocr)
    result = pdf_reader.read_pdf(path, OCRSettings())

    assert "Трудозатраты рабочих" in result.text
    assert "ТDудозатDаты" not in result.text
    assert result.ocr_pages == 1


def test_clean_text_layer_is_not_ocrd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clean.pdf"
    path.write_bytes(b"not a real pdf")
    monkeypatch.setattr(
        pdf_reader,
        "_read_layers",
        lambda pdf_path, pymupdf: (
            ["Текущий ремонт кровельного покрытия библиотеки"],
            [1.0],
        ),
    )

    def fail_ocr(*args, **kwargs):
        raise AssertionError("OCR не должен вызываться для чистого текста")

    monkeypatch.setattr(pdf_reader, "ocr_pdf_pages", fail_ocr)
    result = pdf_reader.read_pdf(path, OCRSettings())

    assert "ремонт кровельного" in result.text
    assert result.ocr_pages == 0
    assert result.note == "PyMuPDF"


def test_ocr_that_loses_too_much_text_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "page.pdf"
    path.write_bytes(b"not a real pdf")
    layer = "Текущий ремонт кровельного покрытия " + "слово " * 100
    monkeypatch.setattr(
        pdf_reader,
        "_read_layers",
        lambda pdf_path, pymupdf: ([layer], [0.7]),
    )

    def short_ocr(pdf_path, *, pages=None, settings=None, **kwargs):
        return OCRPagesResult(
            pages={0: "Ремонт кровли"},
            language="rus",
            engine="tesseract",
            total_pages=1,
            requested=1,
        )

    monkeypatch.setattr(pdf_reader, "ocr_pdf_pages", short_ocr)
    result = pdf_reader.read_pdf(path, OCRSettings())

    assert result.ocr_pages == 0
    assert "слово" in result.text


def test_scanned_pdf_ocr_can_be_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "scan.pdf"
    _blank_pdf(path)
    called = False

    def fake_ocr(*args, **kwargs):
        nonlocal called
        called = True
        return OCRPagesResult({0: "не должно использоваться"})

    monkeypatch.setattr(pdf_reader, "ocr_pdf_pages", fake_ocr)
    result = pdf_reader.read_pdf(path, OCRSettings(enabled=False))

    assert result.text == ""
    assert "OCR выключен" in result.note
    assert called is False


def test_pdf_ocr_failure_keeps_scan_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "scan.pdf"
    _blank_pdf(path)

    def broken_ocr(*args, **kwargs):
        raise RuntimeError("нет языкового пакета")

    monkeypatch.setattr(pdf_reader, "ocr_pdf_pages", broken_ocr)
    result = pdf_reader.read_pdf(path, OCRSettings())

    assert not result.text
    assert "OCR не сработал" in result.note


def test_image_prefers_ocr_over_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    path = tmp_path / "scan.png"
    Image.new("RGB", (20, 20), "white").save(path)
    monkeypatch.setattr(
        extract_module,
        "ocr_image",
        lambda image_path, *, settings: "Смета: 15 494,75 BYN",
    )
    vision_calls: list[Path] = []

    result = extract_module.extract_document(
        path, vision=lambda image_path: vision_calls.append(image_path) or "vision"
    )

    assert not result.error
    assert "15 494,75 BYN" in result.text
    assert "OCR" in result.note
    assert vision_calls == []


def test_image_falls_back_to_vision_when_ocr_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    path = tmp_path / "scan.png"
    Image.new("RGB", (20, 20), "white").save(path)
    monkeypatch.setattr(
        extract_module, "ocr_image", lambda image_path, *, settings: ""
    )

    result = extract_module.extract_document(
        path, vision=lambda image_path: "Текст из vision"
    )

    assert result.text == "Текст из vision"
    assert "vision" in result.note


def test_image_reports_ocr_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    path = tmp_path / "scan.png"
    Image.new("RGB", (20, 20), "white").save(path)

    def broken_ocr(*args, **kwargs):
        raise RuntimeError("Windows OCR недоступен")

    monkeypatch.setattr(extract_module, "ocr_image", broken_ocr)
    result = extract_module.extract_document(path)

    assert not result.error
    assert result.chars == 0
    assert "OCR" in result.note
