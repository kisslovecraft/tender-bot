"""Structure-aware PDF reading: page-by-page text plus OCR only where needed.

Digital pages are read with ``pypdf`` (BSD-3-Clause), which keeps the product
free of the AGPL PyMuPDF dependency. Pages with no usable text layer, or with a
text layer produced by a
bad OCR pass (mixed Cyrillic/Latin words are a strong signal), are re-read with
Windows OCR. Each page keeps its own source, so a mixed PDF (digital text plus
scanned inserts) is handled page by page instead of all-or-nothing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .ocr import OCRPagesResult, OCRSettings, ocr_pdf_pages

log = logging.getLogger(__name__)

MIN_PAGE_TEXT_CHARS = 40
QUALITY_THRESHOLD = 0.92
QUALITY_GAIN = 0.02
MIN_WORD_RETENTION = 0.5

_WORD_RE = re.compile(r"[A-Za-z\u0400-\u04FF]+")
_CYR_RE = re.compile(r"[\u0400-\u04FF]")
_LAT_RE = re.compile(r"[A-Za-z]")


@dataclass
class PDFReadResult:
    text: str
    pages: int = 0
    ocr_pages: int = 0
    language: str = ""
    note: str = ""


def text_quality(text: str) -> float:
    """Heuristic 0..1 score for extracted text.

    Bad OCR of Russian text usually mixes Latin and Cyrillic letters inside a
    single word (``ТDудозатDаты``), so the share of mixed-script words is the
    main penalty. Short tokens are penalised only above a natural level
    (prepositions and table cells produce many one- and two-letter words).
    """
    words = _WORD_RE.findall(text or "")
    if not words:
        return 0.0
    mixed = 0
    short = 0
    for word in words:
        if _CYR_RE.search(word) and _LAT_RE.search(word):
            mixed += 1
        if len(word) <= 2:
            short += 1
    mixed_ratio = mixed / len(words)
    short_ratio = short / len(words)
    score = 1.0 - 2.5 * mixed_ratio - max(0.0, short_ratio - 0.45) * 0.4
    if "\ufffd" in text:
        score -= 0.2
    return round(max(0.0, min(1.0, score)), 3)


def _word_count(text: str) -> int:
    return len(_WORD_RE.findall(text or ""))


def _clean(text: str) -> str:
    if not text:
        return ""
    text = str(text).replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    result: list[str] = []
    blank = 0
    for line in lines:
        if not line:
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        result.append(line)
    return "\n".join(result).strip()


def _read_layers(path: Path) -> tuple[list[str], list[float]]:
    """Text layer per page with pypdf; encrypted files are opened empty-password."""
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:  # noqa: BLE001 - protected PDF, keep pages empty
            log.warning("PDF %s защищён паролем: %s", Path(path).name, exc)
    layers: list[str] = []
    qualities: list[float] = []
    for page in reader.pages:
        try:
            text = _clean(page.extract_text() or "")
        except Exception as exc:  # noqa: BLE001 - one bad page must not kill the doc
            log.warning("pypdf не прочитал страницу %s: %s", Path(path).name, exc)
            text = ""
        layers.append(text)
        qualities.append(text_quality(text))
    return layers, qualities


def read_pdf(
    path: Path | str, settings: OCRSettings | None = None
) -> PDFReadResult:
    """Read a PDF page by page, using OCR where the text layer is missing/bad."""
    path = Path(path)
    options = settings if settings is not None else OCRSettings()
    layers, qualities = _read_layers(path)
    total = len(layers)

    ocr_texts: dict[int, str] = {}
    language = ""
    engine_name = ""
    candidates: list[int] = []
    if options.enabled and total:
        limit = min(total, max(1, int(options.max_pages)))
        candidates = [
            index
            for index in range(limit)
            if len(layers[index]) < MIN_PAGE_TEXT_CHARS
            or qualities[index] < QUALITY_THRESHOLD
        ]
        if candidates:
            try:
                ocr: OCRPagesResult = ocr_pdf_pages(
                    path,
                    pages=candidates,
                    max_pages=len(candidates),
                    settings=options,
                )
                language = ocr.language
                engine_name = ocr.engine
                ocr_texts = {
                    index: _clean(text)
                    for index, text in ocr.pages.items()
                    if text and text.strip()
                }
            except Exception as exc:  # noqa: BLE001 - OCR must not kill the doc
                log.warning("OCR для %s не сработал: %s", path.name, exc)

    chosen: list[str] = []
    ocr_pages = 0
    for index, layer in enumerate(layers):
        ocr_text = ocr_texts.get(index)
        if ocr_text:
            score = text_quality(ocr_text)
            needs_ocr = len(layer) < MIN_PAGE_TEXT_CHARS
            better = score > qualities[index] + QUALITY_GAIN
            if better and _word_count(layer) > 0:
                better = (
                    _word_count(ocr_text)
                    >= _word_count(layer) * MIN_WORD_RETENTION
                )
            if needs_ocr or better:
                chosen.append(ocr_text)
                ocr_pages += 1
                continue
        chosen.append(layer)

    parts: list[str] = []
    for index, text in enumerate(chosen):
        if total > 1:
            parts.append(f"--- стр. {index + 1} ---\n{text}")
        else:
            parts.append(text)
    full_text = "\n\n".join(parts).strip()

    note_parts = ["pypdf"]
    if ocr_pages:
        label = {
            "tesseract": "Tesseract",
            "windows": "Windows OCR",
        }.get(engine_name, engine_name or "OCR")
        note_parts.append(f"{label} ({language or '?'}): {ocr_pages} стр.")
    elif candidates:
        note_parts.append("OCR не улучшил текст")
    if not full_text:
        if not options.enabled:
            note_parts.append("текстового слоя нет, OCR выключен")
        elif not ocr_texts:
            note_parts.append("текстового слоя нет, OCR не сработал")
        else:
            note_parts.append("OCR не нашёл текст")
    limit = min(total, max(1, int(options.max_pages))) if options.enabled else 0
    if total > limit and any(not text for text in layers[limit:]):
        note_parts.append(f"OCR ограничен {limit} стр.")

    return PDFReadResult(
        text=full_text,
        pages=total,
        ocr_pages=ocr_pages,
        language=language,
        note="; ".join(note_parts),
    )
