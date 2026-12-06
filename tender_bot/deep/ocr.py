"""OCR for scanned PDFs and images.

Two local engines are supported:

* **Tesseract** (recommended). Gives word boxes, confidence and robust layout
  analysis, works at any resolution and usually reads Russian scans better.
* **Windows OCR** (``Windows.Media.Ocr`` via ``winsdk``). Always present on
  Windows 10/11, needs no installation, but caps images at 2600 px, so pages
  are rendered as overlapping tiles.

``DEEP_OCR_ENGINE=auto`` uses Tesseract when it can be found and falls back to
Windows OCR. Everything here is best effort: if no engine or language pack is
available, the caller keeps the old behaviour and reports that the document
looks like a scan.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_LANGUAGES: tuple[str, ...] = ("ru", "en-US")
DEFAULT_DPI = 300
DEFAULT_MAX_PAGES = 12
MAX_TILES_PER_PAGE = 9
TESSERACT_MIN_CONF = 15.0
TESSERACT_TIMEOUT = 180.0

_LANG_CODES = {
    "ru": "rus",
    "en": "eng",
    "be": "bel",
    "uk": "ukr",
    "kk": "kaz",
    "de": "deu",
    "fr": "fra",
    "pl": "pol",
}


class OCRError(RuntimeError):
    """OCR engine is unavailable or failed to process the document."""


@dataclass(frozen=True)
class OCRSettings:
    """How OCR should run. ``enabled=False`` keeps the old pypdf-only path."""

    enabled: bool = True
    engine: str = "auto"
    max_pages: int = DEFAULT_MAX_PAGES
    dpi: int = DEFAULT_DPI
    languages: tuple[str, ...] = DEFAULT_LANGUAGES
    tesseract_exe: str = ""
    tessdata_dir: Path | None = None
    psm: int = 3


@dataclass
class OCRResult:
    text: str
    pages: int = 0
    total_pages: int = 0
    language: str = ""
    engine: str = ""

    @property
    def chars(self) -> int:
        return len(self.text)


@dataclass
class OCRPagesResult:
    """OCR text keyed by zero-based page index."""

    pages: dict[int, str]
    language: str = ""
    engine: str = ""
    total_pages: int = 0
    requested: int = 0


@dataclass
class _Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class _EngineChoice:
    kind: str
    exe: Path | None = None
    languages: tuple[str, ...] = ()
    tessdata: str = ""


_available_cache: dict[tuple[str, ...], bool] = {}
_tesseract_cache: dict[tuple[str, str, tuple[str, ...]], _EngineChoice | None] = {}


def _pick_language(languages: tuple[str, ...]):
    """Return the first installed Windows recognizer matching ``languages``."""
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


def tesseract_languages(languages: tuple[str, ...]) -> tuple[str, ...]:
    """Map ``ru,en-US`` to Tesseract codes such as ``rus,eng``."""
    result: list[str] = []
    for raw in languages:
        tag = str(raw or "").strip().lower()
        if not tag:
            continue
        base = tag.split("-")[0]
        code = _LANG_CODES.get(base, tag if len(tag) == 3 else "")
        if code and code not in result:
            result.append(code)
    return tuple(result)


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _find_tesseract(settings: OCRSettings) -> _EngineChoice | None:
    if settings.engine == "windows":
        return None
    candidates: list[Path] = []
    if settings.tesseract_exe:
        candidates.append(Path(settings.tesseract_exe))
    found = shutil.which("tesseract")
    if found:
        candidates.append(Path(found))
    local = os.environ.get("LOCALAPPDATA")
    known = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]
    if local:
        known.append(str(Path(local) / "Programs" / "Tesseract-OCR" / "tesseract.exe"))
    candidates.extend(Path(path) for path in known)

    tessdata = ""
    if settings.tessdata_dir and Path(settings.tessdata_dir).is_dir():
        tessdata = str(Path(settings.tessdata_dir))
    wanted = tesseract_languages(settings.languages)
    if not wanted:
        return None

    for exe in candidates:
        if not exe.is_file():
            continue
        key = (str(exe).lower(), tessdata, wanted)
        if key not in _tesseract_cache:
            _tesseract_cache[key] = _probe_tesseract(exe, tessdata, wanted)
        choice = _tesseract_cache[key]
        if choice is not None:
            return choice
    return None


def _probe_tesseract(
    exe: Path, tessdata: str, wanted: tuple[str, ...]
) -> _EngineChoice | None:
    command = [str(exe), "--list-langs"]
    if tessdata:
        command.extend(["--tessdata-dir", tessdata])
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=_creation_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if process.returncode != 0:
        return None
    installed = {
        line.strip().lower()
        for line in (process.stdout or "").splitlines()
        if line.strip() and " " not in line.strip()
    }
    usable = tuple(code for code in wanted if code in installed)
    if not usable:
        return None
    return _EngineChoice("tesseract", exe=exe, languages=usable, tessdata=tessdata)


def _select_engine(settings: OCRSettings) -> _EngineChoice:
    tesseract = _find_tesseract(settings)
    if tesseract is not None:
        return tesseract
    if settings.engine == "tesseract":
        raise OCRError(
            "Tesseract не найден или нет нужного языкового пакета "
            f"({', '.join(tesseract_languages(settings.languages))})"
        )
    if settings.engine in {"auto", "windows"} and available(settings.languages):
        return _EngineChoice("windows")
    raise OCRError("не найден ни Tesseract, ни Windows OCR")


def _max_dimension() -> int:
    try:
        from winsdk.windows.media.ocr import OcrEngine  # type: ignore[import-not-found]

        return int(OcrEngine.max_image_dimension)
    except Exception:  # noqa: BLE001 - fall back to the documented limit
        return 2600


async def _recognize(engine, path: Path):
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
        return await engine.recognize_async(bitmap)
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - closing a WinRT stream is best effort
            pass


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


def _prepare_png(source: Path, target: Path, *, autocontrast: bool = True) -> None:
    """Grayscale the image; optional autocontrast helps the Windows engine."""
    try:
        from PIL import Image, ImageOps  # type: ignore[import-not-found]

        with Image.open(source) as image:
            gray = image.convert("L")
            if autocontrast:
                gray = ImageOps.autocontrast(gray, cutoff=1)
            if max(gray.size) < 40:
                scale = 40 / max(1, max(gray.size))
                size = (
                    max(40, int(gray.width * scale)),
                    max(40, int(gray.height * scale)),
                )
                gray = gray.resize(size, Image.NEAREST)
            gray.save(target, format="PNG")
    except Exception:  # noqa: BLE001 - preprocessing is optional
        shutil.copyfile(source, target)


def _prepare_image(source: Path, target: Path, max_dim: int) -> None:
    from PIL import Image, ImageOps  # type: ignore[import-not-found]

    with Image.open(source) as image:
        gray = ImageOps.autocontrast(image.convert("L"), cutoff=1)
        size = max(gray.size)
        if size > max_dim:
            scale = max_dim / size
            gray = gray.resize(
                (max(1, int(gray.width * scale)), max(1, int(gray.height * scale))),
                Image.LANCZOS,
            )
        elif size < 40:
            scale = 40 / max(1, size)
            gray = gray.resize(
                (max(40, int(gray.width * scale)), max(40, int(gray.height * scale))),
                Image.NEAREST,
            )
        gray.save(target, format="PNG")


def _tesseract_command(
    choice: _EngineChoice, image: Path, psm: int, *, tsv: bool
) -> list[str]:
    command = [
        str(choice.exe),
        str(image),
        "stdout",
        "-l",
        "+".join(choice.languages),
        "--psm",
        str(max(0, min(13, int(psm)))),
    ]
    if choice.tessdata:
        command.extend(["--tessdata-dir", choice.tessdata])
    if tsv:
        command.append("tsv")
    return command


def _run_tesseract(
    choice: _EngineChoice, image: Path, psm: int, *, tsv: bool
) -> str:
    try:
        process = subprocess.run(
            _tesseract_command(choice, image, psm, tsv=tsv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TESSERACT_TIMEOUT,
            creationflags=_creation_flags(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OCRError(f"Tesseract не запустился: {exc}") from exc
    if process.returncode != 0:
        detail = (process.stderr or "").strip().splitlines()
        raise OCRError(
            "Tesseract завершился с ошибкой: "
            + (detail[-1] if detail else f"код {process.returncode}")
        )
    return process.stdout or ""


def _parse_tesseract_tsv(
    raw: str,
    *,
    scale: float = 1.0,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
) -> list[_Word]:
    words: list[_Word] = []
    for line in raw.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) < 12 or parts[0].strip() != "5":
            continue
        text = parts[11].strip()
        if not text:
            continue
        try:
            confidence = float(parts[10])
            left = int(parts[6])
            top = int(parts[7])
            width = int(parts[8])
            height = int(parts[9])
        except ValueError:
            continue
        if confidence < TESSERACT_MIN_CONF:
            continue
        x0 = origin_x + left * scale
        y0 = origin_y + top * scale
        words.append(
            _Word(text, x0, y0, x0 + width * scale, y0 + height * scale)
        )
    return words


def _tesseract_page_text(
    page, choice: _EngineChoice, settings: OCRSettings, tmp: Path, index: int
) -> str:
    raw_png = tmp / f"page_{index:03d}_raw.png"
    gray_png = tmp / f"page_{index:03d}_gray.png"
    _render_png(page, settings.dpi, None, raw_png)
    _prepare_png(raw_png, gray_png, autocontrast=False)
    output = _run_tesseract(choice, gray_png, settings.psm, tsv=True)
    words = _parse_tesseract_tsv(
        output,
        scale=72.0 / settings.dpi,
        origin_x=0.0,
        origin_y=0.0,
    )
    if words:
        return _words_to_text(words)
    # A tessdata folder without configs cannot emit TSV; plain text still works.
    return _run_tesseract(choice, gray_png, settings.psm, tsv=False).strip()


@dataclass(frozen=True)
class _Rect:
    """Page rectangle in points with the top-left origin (PyMuPDF order)."""

    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0


@dataclass
class _PdfPage:
    """Adapter over ``pypdfium2.PdfPage`` with the attributes OCR code needs."""

    page: object
    width: float
    height: float

    @property
    def rect(self) -> _Rect:
        return _Rect(0.0, 0.0, self.width, self.height)


def _render_png(
    page: _PdfPage, dpi: int, clip: _Rect | None, target: Path
) -> None:
    """Render a page (or a tile of it) to PNG with pypdfium2."""
    scale = max(0.1, float(dpi) / 72.0)
    crop = (0.0, 0.0, 0.0, 0.0)
    if clip is not None:
        # pypdfium2.crop is the amount cut off (left, bottom, right, top).
        crop = (
            max(0.0, clip.x0),
            max(0.0, page.height - clip.y1),
            max(0.0, page.width - clip.x1),
            max(0.0, clip.y0),
        )
    image = page.page.render(scale=scale, crop=crop).to_pil()
    image.save(str(target))


def _tile_rects(rect: _Rect, dpi: int, max_dim: int) -> tuple[int, list]:
    """Split a page into tiles no larger than the OCR engine accepts.

    Returns the effective DPI (reduced for enormous pages) and page-space
    rectangles with a small overlap so words at the seam are not cut in half.
    """
    dpi = max(72, int(dpi))
    while True:
        width = rect.width * dpi / 72.0
        height = rect.height * dpi / 72.0
        cols = max(1, math.ceil(width / max_dim))
        rows = max(1, math.ceil(height / max_dim))
        if cols * rows <= MAX_TILES_PER_PAGE or dpi <= 100:
            break
        dpi = int(dpi * 0.8)

    tile_w = rect.width / cols
    tile_h = rect.height / rows
    overlap_x = min(tile_w * 0.35, 24.0)
    overlap_y = min(tile_h * 0.35, 24.0)
    rects = []
    for row in range(rows):
        for col in range(cols):
            x0 = max(rect.x0, rect.x0 + col * tile_w - overlap_x)
            y0 = max(rect.y0, rect.y0 + row * tile_h - overlap_y)
            x1 = min(rect.x1, rect.x0 + (col + 1) * tile_w + overlap_x)
            y1 = min(rect.y1, rect.y0 + (row + 1) * tile_h + overlap_y)
            rects.append(_Rect(x0, y0, x1, y1))
    return dpi, rects


def _words_to_text(words: list[_Word]) -> str:
    """Merge words into page lines, keeping wide table gaps as ``|``."""
    if not words:
        return ""
    heights = sorted(word.y1 - word.y0 for word in words)
    median_h = heights[len(heights) // 2] or 8.0

    ordered = sorted(words, key=lambda word: ((word.y0 + word.y1) / 2, word.x0))
    lines: list[list[_Word]] = []
    current: list[_Word] = []
    line_cy = 0.0
    for word in ordered:
        centre = (word.y0 + word.y1) / 2
        if not current or abs(centre - line_cy) <= max(3.0, median_h * 0.55):
            current.append(word)
            line_cy = sum((item.y0 + item.y1) / 2 for item in current) / len(current)
        else:
            lines.append(current)
            current = [word]
            line_cy = centre
    if current:
        lines.append(current)

    rendered: list[str] = []
    for line in lines:
        line.sort(key=lambda word: word.x0)
        parts = [line[0].text]
        for previous, word in zip(line, line[1:]):
            gap = word.x0 - previous.x1
            parts.append(" | " if gap > median_h * 2.2 else " ")
            parts.append(word.text)
        rendered.append("".join(parts))
    return "\n".join(rendered)


def _windows_page_words(
    page,
    *,
    dpi: int,
    max_dim: int,
    languages: tuple[str, ...],
    tmp: Path,
    index: int,
) -> tuple[list[_Word], str]:
    effective_dpi, clips = _tile_rects(page.rect, dpi, max_dim)
    tiles: list[tuple[Path, object]] = []
    for number, clip in enumerate(clips):
        raw = tmp / f"page_{index:03d}_{number:02d}.png"
        prepared = tmp / f"page_{index:03d}_{number:02d}_gray.png"
        _render_png(page, effective_dpi, clip, raw)
        _prepare_png(raw, prepared)
        tiles.append((prepared, clip))

    async def work() -> tuple[list[_Word], str]:
        engine = _create_engine(languages)
        if engine is None:
            raise OCRError("Windows OCR недоступен или не установлен языковой пакет")
        words: list[_Word] = []
        seen: set[tuple[str, int, int]] = set()
        scale = 72.0 / effective_dpi
        language = ""
        for image_path, clip in tiles:
            result = await _recognize(engine, image_path)
            language = str(engine.recognizer_language.language_tag)
            for line in result.lines:
                for word in line.words:
                    rect = word.bounding_rect
                    x0 = clip.x0 + rect.x * scale
                    y0 = clip.y0 + rect.y * scale
                    x1 = x0 + rect.width * scale
                    y1 = y0 + rect.height * scale
                    key = (
                        "".join(word.text.split()).lower(),
                        round((x0 + x1) / 2 / 2),
                        round((y0 + y1) / 2 / 2),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    words.append(_Word(word.text, x0, y0, x1, y1))
        return words, language

    return _run(work())


def ocr_image(
    path: Path | str,
    *,
    languages: tuple[str, ...] = DEFAULT_LANGUAGES,
    settings: OCRSettings | None = None,
) -> str:
    """Recognize text on a single image file."""
    options = settings or OCRSettings(languages=languages)
    choice = _select_engine(options)
    max_dim = 6000 if choice.kind == "tesseract" else _max_dimension()

    with tempfile.TemporaryDirectory(prefix="tender_ocr_img_") as tmp:
        prepared = Path(tmp) / "image.png"
        try:
            _prepare_image(Path(path), prepared, max_dim)
        except Exception:  # noqa: BLE001 - leave the original image as is
            prepared = Path(path)

        if choice.kind == "tesseract":
            output = _run_tesseract(choice, prepared, options.psm, tsv=True)
            words = _parse_tesseract_tsv(output)
            if words:
                return _words_to_text(words)
            return _run_tesseract(
                choice, prepared, options.psm, tsv=False
            ).strip()

        async def work() -> str:
            engine = _create_engine(options.languages)
            if engine is None:
                raise OCRError("Windows OCR недоступен или не установлен языковой пакет")
            result = await _recognize(engine, prepared)
            return "\n".join(line.text for line in result.lines)

        return _run(work())


def _ocr_page_sync(
    page,
    *,
    settings: OCRSettings,
    choice: _EngineChoice,
    tmp: Path,
    index: int,
) -> tuple[str, str]:
    if choice.kind == "tesseract":
        return _tesseract_page_text(page, choice, settings, tmp, index), "+".join(
            choice.languages
        )

    words, language = _windows_page_words(
        page,
        dpi=settings.dpi,
        max_dim=_max_dimension(),
        languages=settings.languages,
        tmp=tmp,
        index=index,
    )
    return _words_to_text(words), language


def ocr_pdf_pages(
    path: Path | str,
    *,
    pages: list[int] | None = None,
    settings: OCRSettings | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    dpi: int = DEFAULT_DPI,
    languages: tuple[str, ...] = DEFAULT_LANGUAGES,
) -> OCRPagesResult:
    """OCR selected pages of a PDF (zero-based indices) and return their text."""
    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - optional dependency
        raise OCRError("не установлен pypdfium2") from exc

    options = settings or OCRSettings(
        max_pages=max_pages,
        dpi=dpi,
        languages=languages,
    )
    options = OCRSettings(
        enabled=options.enabled,
        engine=options.engine,
        max_pages=max(1, int(options.max_pages)),
        dpi=max(50, min(600, int(options.dpi))),
        languages=tuple(options.languages),
        tesseract_exe=options.tesseract_exe,
        tessdata_dir=options.tessdata_dir,
        psm=max(0, min(13, int(options.psm))),
    )
    choice = _select_engine(options)

    document = pdfium.PdfDocument(str(path))
    try:
        total_pages = len(document)
        if pages is None:
            indices = list(range(min(total_pages, options.max_pages)))
        else:
            indices = [
                int(index) for index in pages if 0 <= int(index) < total_pages
            ][: options.max_pages]
        if not indices:
            return OCRPagesResult(
                {}, "", choice.kind, total_pages, 0
            )

        result: dict[int, str] = {}
        language = ""
        with tempfile.TemporaryDirectory(prefix="tender_ocr_") as tmp:
            directory = Path(tmp)
            for index in indices:
                raw_page = document[index]
                width, height = raw_page.get_size()
                page = _PdfPage(raw_page, float(width), float(height))
                text, language = _ocr_page_sync(
                    page,
                    settings=options,
                    choice=choice,
                    tmp=directory,
                    index=index,
                )
                result[index] = text
    finally:
        document.close()

    return OCRPagesResult(
        pages=result,
        language=language,
        engine=choice.kind,
        total_pages=total_pages,
        requested=len(result),
    )


def ocr_pdf(
    path: Path | str,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    dpi: int = DEFAULT_DPI,
    languages: tuple[str, ...] = DEFAULT_LANGUAGES,
    settings: OCRSettings | None = None,
) -> OCRResult:
    """OCR the first ``max_pages`` pages and join the text in page order."""
    options = settings or OCRSettings(
        max_pages=max_pages,
        dpi=dpi,
        languages=languages,
    )
    result = ocr_pdf_pages(path, settings=options)
    text = "\n\n".join(
        result.pages[index]
        for index in sorted(result.pages)
        if result.pages[index].strip()
    )
    return OCRResult(
        text=text,
        pages=len(result.pages),
        total_pages=result.total_pages,
        language=result.language,
        engine=result.engine,
    )
