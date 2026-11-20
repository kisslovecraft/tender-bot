from __future__ import annotations

from pathlib import Path

import pytest

from tender_bot.deep import extract as extract_module
from tender_bot.deep.ocr import OCRResult, OCRSettings


def _blank_pdf(path: Path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    document = pymupdf.open()
    document.new_page(width=200, height=200)
    document.save(str(path))
    document.close()


def test_ocr_settings_defaults() -> None:
    settings = OCRSettings()

    assert settings.enabled is True
    assert settings.max_pages >= 1
    assert settings.dpi >= 100
    assert "ru" in settings.languages


def test_scanned_pdf_uses_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "scan.pdf"
    _blank_pdf(path)
    calls: list[tuple] = []

    def fake_ocr(
        pdf_path,
        *,
        max_pages: int,
        dpi: int,
        languages: tuple[str, ...],
    ) -> OCRResult:
        calls.append((Path(pdf_path), max_pages, dpi, tuple(languages)))
        return OCRResult(
            text="ЗАДАНИЕ на текущий ремонт кровельного покрытия",
            pages=1,
            total_pages=1,
            language="ru",
        )

    monkeypatch.setattr(extract_module, "ocr_pdf", fake_ocr)
    result = extract_module.extract_document(
        path,
        ocr=OCRSettings(max_pages=3, dpi=150, languages=("ru",)),
    )

    assert not result.error
    assert "ремонт кровельного покрытия" in result.text
    assert "OCR" in result.note
    assert "ru" in result.note
    assert calls == [(path, 3, 150, ("ru",))]


def test_scanned_pdf_ocr_can_be_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "scan.pdf"
    _blank_pdf(path)
    called = False

    def fake_ocr(*args, **kwargs):
        nonlocal called
        called = True
        return OCRResult(text="не должно использоваться")

    monkeypatch.setattr(extract_module, "ocr_pdf", fake_ocr)
    result = extract_module.extract_document(
        path, ocr=OCRSettings(enabled=False)
    )

    assert not result.error
    assert result.text == ""
    assert "скан" in result.note
    assert called is False


def test_pdf_ocr_failure_keeps_scan_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "scan.pdf"
    _blank_pdf(path)

    def broken_ocr(*args, **kwargs):
        raise RuntimeError("нет языкового пакета")

    monkeypatch.setattr(extract_module, "ocr_pdf", broken_ocr)
    result = extract_module.extract_document(path, ocr=OCRSettings())

    assert not result.error
    assert result.text == ""
    assert "OCR не сработал" in result.note


def test_image_prefers_windows_ocr_over_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    path = tmp_path / "scan.png"
    Image.new("RGB", (20, 20), "white").save(path)
    monkeypatch.setattr(
        extract_module,
        "ocr_image",
        lambda image_path, *, languages: "Смета: 15 494,75 BYN",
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
        extract_module, "ocr_image", lambda image_path, *, languages: ""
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
