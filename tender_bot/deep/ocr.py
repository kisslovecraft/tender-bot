"""OCR for scanned PDFs and images using the OCR engine built into Windows.

Windows 10/11 ships an OCR engine (``Windows.Media.Ocr``) with language packs
for Russian and English on most systems. We reach it through ``winsdk`` and
render PDF pages to PNG with PyMuPDF, so no external binaries (Tesseract) and
no administrator rights are needed.

Everything here is best effort: if ``winsdk``, ``pymupdf`` or the language
pack is missing, the caller keeps the old behaviour and simply reports that
the document looks like a scan.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_LANGUAGES: tuple[str, ...] = ("ru", "en-US")
DEFAULT_DPI = 200
DEFAULT_MAX_PAGES = 12


class OCRError(RuntimeError):
    """OCR engine is unavailable or failed to process the document."""


@dataclass(frozen=True)
class OCRSettings:
    """How OCR should run. ``enabled=False`` keeps the old pypdf-only path."""

    enabled: bool = True
    max_pages: int = DEFAULT_MAX_PAGES
    dpi: int = DEFAULT_DPI
    languages: tuple[str, ...] = DEFAULT_LANGUAGES


@dataclass
class OCRResult:
    text: str
    pages: int = 0
    total_pages: int = 0
    language: str = ""

    @property
    def chars(self) -> int:
        return len(self.text)


_available_cache: dict[tuple[str, ...], bool] = {}


def _pick_language(languages: tuple[str, ...]):
    """Return the first installed recognizer matching ``languages``."""
    from winsdk.windows.media.ocr import OcrEngine  # type: ignore[import-not-found]

    installed = {
        str(item.language_tag).lower(): item
        for item in OcrEngine.available_recognizer_languages
    }
    for raw in languages:
        tag = str(raw or "").strip().lower()
        if not tag:
            continue
        language = installed.get(tag) or installed.get(tag.split("-")[0])
        if language is not None:
            return language
    return None


def _create_engine(languages: tuple[str, ...]):
    from winsdk.windows.media.ocr import OcrEngine  # type: ignore[import-not-found]

    language = _pick_language(languages)
    if language is not None:
        engine = OcrEngine.try_create_from_language(language)
        if engine is not None:
            return engine
    # Last resort: whatever the user profile has configured.
    try:
        return OcrEngine.try_create_from_user_profile_languages()
    except Exception:  # noqa: BLE001 - engine creation is best effort
        return None


def available(languages: tuple[str, ...] = DEFAULT_LANGUAGES) -> bool:
    """True when a Windows OCR engine can be created for these languages."""
    key = tuple(str(item) for item in languages)
    if key not in _available_cache:
        try:
            _available_cache[key] = _create_engine(key) is not None
        except Exception as exc:  # noqa: BLE001 - missing winsdk/language pack
            log.info("Windows OCR недоступен: %s", exc)
            _available_cache[key] = False
    return _available_cache[key]


async def _recognize(engine, path: Path) -> str:
    from winsdk.windows.graphics.imaging import (  # type: ignore[import-not-found]
        BitmapDecoder,
    )
    from winsdk.windows.storage import (  # type: ignore[import-not-found]
        FileAccessMode,
        StorageFile,
    )

    storage = await StorageFile.get_file_from_path_async(str(path))
    stream = await storage.open_async(FileAccessMode.READ)
    try:
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await engine.recognize_async(bitmap)
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - closing a WinRT stream is best effort
            pass
    return "\n".join(line.text for line in result.lines)


def _run(coro):
    """Run a coroutine even if the caller already has a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, object] = {}

    def target() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller thread
            box["error"] = exc

    thread = threading.Thread(target=target, name="tender-ocr", daemon=True)
    thread.start()
    thread.join()
    error = box.get("error")
    if isinstance(error, BaseException):
        raise error
    return box.get("value")


async def _ocr_images(
    paths: list[Path], languages: tuple[str, ...]
) -> tuple[list[str], str]:
    engine = _create_engine(languages)
    if engine is None:
        raise OCRError("Windows OCR недоступен или не установлен языковой пакет")
    texts = [await _recognize(engine, path) for path in paths]
    return texts, str(engine.recognizer_language.language_tag)


def ocr_image(
    path: Path | str, *, languages: tuple[str, ...] = DEFAULT_LANGUAGES
) -> str:
    """Recognize text on a single image file."""

    async def work() -> str:
        engine = _create_engine(languages)
        if engine is None:
            raise OCRError("Windows OCR недоступен или не установлен языковой пакет")
        return await _recognize(engine, Path(path))

    return _run(work())


def ocr_pdf(
    path: Path | str,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    dpi: int = DEFAULT_DPI,
    languages: tuple[str, ...] = DEFAULT_LANGUAGES,
) -> OCRResult:
    """Render up to ``max_pages`` PDF pages and OCR them."""
    try:
        import pymupdf  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - optional dependency
        raise OCRError("не установлен pymupdf") from exc

    max_pages = max(1, int(max_pages))
    dpi = max(50, min(600, int(dpi)))

    document = pymupdf.open(str(path))
    try:
        total_pages = int(document.page_count)
        limit = min(total_pages, max_pages)
        if limit <= 0:
            return OCRResult(text="", pages=0, total_pages=total_pages)
        with tempfile.TemporaryDirectory(prefix="tender_ocr_") as tmp:
            images: list[Path] = []
            for index in range(limit):
                page = document.load_page(index)
                pixmap = page.get_pixmap(dpi=dpi)
                target = Path(tmp) / f"page_{index + 1:03d}.png"
                pixmap.save(str(target))
                images.append(target)
            texts, language = _run(_ocr_images(images, languages))
    finally:
        document.close()

    text = "\n\n".join(item for item in texts if item.strip())
    return OCRResult(
        text=text,
        pages=limit,
        total_pages=total_pages,
        language=language,
    )
