from __future__ import annotations

import html as html_module
import logging
import re
import shutil
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from xml.etree import ElementTree

from .ocr import OCRSettings, ocr_image, ocr_pdf
from .storage import safe_filename

log = logging.getLogger(__name__)

# A PDF with less extracted text than this is treated as a scan and OCR'd.
MIN_PDF_TEXT_CHARS = 200

TEXT_EXTENSIONS = {
    ".txt",
    ".csv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".rtf",
    ".md",
    ".log",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
OFFICE_EXTENSIONS = {".docx", ".docm", ".xlsx", ".xlsm", ".pptx"}
# 1C 7.7 and Firebird/InterBase database files. They have no text layer, but
# printable strings (table names, smeta rows) are still worth indexing.
BINARY_EXTENSIONS = {
    ".fdb",
    ".ibd",
    ".baz",
    ".arx",
    ".db",
    ".dat",
    ".mdb",
    ".accdb",
}
SUPPORTED_EXTENSIONS = (
    {".doc", ".pdf", ".zip", ".xls"}
    | TEXT_EXTENSIONS
    | IMAGE_EXTENSIONS
    | OFFICE_EXTENSIONS
    | BINARY_EXTENSIONS
)

VisionCallback = Callable[[Path], str]

# Documents that drive the money/legal decision are extracted first, so a long
# application form cannot consume the shared character budget before the
# estimate or the defect act is read.
_PRIORITY_PATTERNS = (
    (
        re.compile(
            r"смет|smet|расч[её]т|raschet|калькул|ведомост|vedomost|"
            r"спецификац|specifikac|объ[её]м",
            re.IGNORECASE,
        ),
        0,
    ),
    (re.compile(r"дефект|defekt", re.IGNORECASE), 1),
    (re.compile(
        r"техническ|задани|(^|[^a-zа-я])(тз|tz)([^a-zа-я]|$)|"
        r"dokumentac|dokument|prilozh",
        re.IGNORECASE,
    ), 2),
    (re.compile(r"договор|contract|dogovor", re.IGNORECASE), 3),
    (re.compile(r"заявк|зои|zoi|извещ|zayavk", re.IGNORECASE), 4),
)


def document_priority(document: dict) -> int:
    """Lower number means the document is more important for analysis."""
    name = str(document.get("name") or "")
    if not name:
        name = Path(str(document.get("path") or "")).name
    for pattern, score in _PRIORITY_PATTERNS:
        if pattern.search(name):
            return score
    return 5


def readable_text(text: str) -> bool:
    """Reject garbage OCR (upside-down drawings, broken scans).

    Russian tender documents are Cyrillic; junk OCR is mostly Latin noise.
    A low Cyrillic share means "not recognised" rather than "empty".
    """
    if len(text) < 150:
        return True
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    cyrillic = sum(1 for ch in letters if "\u0400" <= ch <= "\u04ff")
    return cyrillic / len(letters) >= 0.25


_COMMON_RU = {
    "и", "в", "на", "по", "для", "не", "с", "что", "это", "как", "или",
    "из", "от", "до", "за", "при", "об", "к", "у", "же", "ли", "бы", "то",
    "все", "его", "ее", "их", "мы", "вы", "он", "она", "они", "работ",
    "работы", "работа", "проект", "проекта", "объект", "объекта",
    "заказчик", "заказчика", "смета", "сметы", "цена", "цены", "срок",
    "сроки", "договор", "договора", "акт", "акта", "лист", "листа", "рис",
    "рисунок", "шт", "руб", "byn", "беларусь", "витебск", "ремонт",
    "строитель", "монтаж", "материал", "оборудование", "услуг", "услуги",
    "поставка", "выполнение", "требования", "документ", "документация",
    "таблица", "ведомость", "позиция", "итого", "всего", "ндс", "оплата",
    "приемка", "гарантия",
}


def looks_like_real_text(text: str) -> bool:
    """Stronger OCR gate than a bare Cyrillic share.

    A rotated scan can be mostly Cyrillic yet remain word salad. Real tender
    prose contains common Russian words; broken tables do not.
    """
    if len(text) < 10:
        return False
    if not readable_text(text):
        return False
    letters = [ch for ch in text if ch.isalpha()]
    cyrillic = sum(1 for ch in letters if "\u0400" <= ch <= "\u04ff")
    share = cyrillic / len(letters) if letters else 0.0
    if len(text) < 200:
        # Short snippets (a stamp, a total, a one-line note) are valid even
        # with a few Latin terms; require a clear Cyrillic majority.
        return share >= 0.55
    if share < 0.75:
        # Rotated scans are often transliterated into Latin lookalikes; that
        # is not searchable Russian text, even if a few Cyrillic letters remain.
        return False
    words = re.findall(r"[а-яёa-z]{2,}", text.lower())
    if not words:
        return False
    mixed = sum(
        1
        for word in words
        if re.search(r"[а-яё]", word) and re.search(r"[a-z]", word)
    )
    if mixed / len(words) > 0.10:
        return False
    if len(words) >= 50:
        common = sum(1 for word in words if word in _COMMON_RU)
        if common / len(words) < 0.02:
            return False
    return True


@dataclass
class ExtractedDocument:
    name: str
    path: str
    kind: str = ""
    text: str = ""
    chars: int = 0
    pages: int = 0
    error: str = ""
    note: str = ""
    truncated: bool = False
    purpose: str = ""
    status: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# When the shared character budget is exhausted, every remaining document is
# still read for this many characters. A short head is enough to identify the
# document and index it; silently skipping it is what produced "не прочитано".
MIN_HEAD_CHARS = 2000

_PURPOSE_PATTERNS = (
    (
        re.compile(
            r"смет|smet|расч[её]т|raschet|калькул|ведомост|vedomost|"
            r"спецификац|specifikac|объ[её]м",
            re.IGNORECASE,
        ),
        "смета / расчёт стоимости",
    ),
    (re.compile(r"дефект|defekt", re.IGNORECASE), "дефектный акт"),
    (
        re.compile(
            r"техническ|задани|zadanie|(^|[^a-zа-я])(тз|tz)([^a-zа-я]|$)|"
            r"dokumentac|dokument|prilozh",
            re.IGNORECASE,
        ),
        "техническое задание / документация",
    ),
    (re.compile(r"договор|contract|dogovor", re.IGNORECASE), "договор / контракт"),
    (
        re.compile(r"проект|psd|псд|чертеж|чертёж|схем", re.IGNORECASE),
        "проектная документация / чертёж",
    ),
    (
        re.compile(r"заявк|зои|zoi|извещ|zayavk|форма", re.IGNORECASE),
        "форма заявки / документы участника",
    ),
    (re.compile(r"протокол|protocol", re.IGNORECASE), "протокол"),
    (
        re.compile(r"\.zip.*(?:fdb|ibd|baz|arx)", re.IGNORECASE),
        "архив баз 1С",
    ),
    (re.compile(r"\.fdb\b", re.IGNORECASE), "база Firebird (1С)"),
    (re.compile(r"\.ibd\b", re.IGNORECASE), "база InterBase (1С)"),
    (re.compile(r"\.baz\b", re.IGNORECASE), "база 1С 7.7"),
    (re.compile(r"\.arx\b", re.IGNORECASE), "внешний отчёт/база 1С 7.7"),
    (
        re.compile(r"эксперт|заключен", re.IGNORECASE),
        "экспертиза / заключение",
    ),
    (re.compile(r"архив|zip", re.IGNORECASE), "архив документов"),
    (
        re.compile(r"фото|изображен|scan|скан|jpg|jpeg|png", re.IGNORECASE),
        "скан / изображение",
    ),
)


def document_purpose(name: str, text: str = "", note: str = "") -> str:
    """One-line answer to «что это за документ»."""
    haystack = f"{name} {note}"
    for pattern, label in _PURPOSE_PATTERNS:
        if pattern.search(haystack):
            return label
    for line in (text or "").splitlines():
        line = line.strip()
        if len(line) >= 8:
            return f"документ: {line[:100]}"
    return "документ"


def document_status(document: ExtractedDocument) -> str:
    """Machine-readable status for the document index."""
    if document.error:
        return "error"
    note = (document.note or "").lower()
    if document.chars <= 0:
        if "формат не поддерживается" in note or "не текстовый" in note:
            return "unsupported"
        if "больше лимита" in note:
            return "too_large"
        if "удалён" in note or "удален" in note:
            return "not_cached"
        if "не распознан" in note or "нечитаем" in note or "качество ocr" in note:
            return "ocr_failed"
        if "лимит" in note:
            return "skipped"
        return "empty"
    if "извлечены строки" in note:
        return "binary"
    if document.truncated or "обрезан" in note or "частично" in note:
        return "partial"
    if "ocr" in note or "распознан" in note:
        return "ocr"
    return "read"


def describe_document(
    document: ExtractedDocument, original_name: str = ""
) -> ExtractedDocument:
    """Fill purpose/status so every attachment is indexed, even unreadable."""
    name = original_name or document.name
    document.purpose = document.purpose or document_purpose(
        name, document.text, document.note
    )
    document.status = document.status or document_status(document)
    return document


def build_document_index(
    documents: list[dict] | None, extraction: list[dict] | None
) -> list[dict]:
    """Merge stored attachments and extraction rows into one readable index.

    Old analyses have no ``purpose``/``status`` fields and some documents were
    skipped by the old 24k limit. They still get a reason and a purpose here,
    so the digest can explain every file instead of just saying "not read".
    """
    documents = [item for item in (documents or []) if isinstance(item, dict)]
    extraction = [item for item in (extraction or []) if isinstance(item, dict)]
    by_name = {str(item.get("name") or ""): item for item in extraction}
    index: list[dict] = []
    seen: set[str] = set()
    for document in documents:
        name = str(document.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        extracted = by_name.get(name, {})
        note = str(extracted.get("note") or document.get("note") or "")
        error = str(document.get("error") or extracted.get("error") or "")
        chars = int(extracted.get("chars") or 0)
        probe = ExtractedDocument(
            name=name,
            path=str(document.get("path") or extracted.get("path") or ""),
            kind=str(extracted.get("kind") or ""),
            chars=chars,
            note=note,
            error=error,
            truncated=bool(extracted.get("truncated")),
        )
        index.append(
            {
                "name": name,
                "kind": probe.kind
                or (name.rsplit(".", 1)[-1].lower() if "." in name else ""),
                "chars": chars,
                "purpose": str(
                    extracted.get("purpose") or document_purpose(name, "", note)
                ),
                "status": str(
                    extracted.get("status") or document_status(probe)
                ),
                "note": note,
                "error": error,
                "url": str(document.get("url") or extracted.get("url") or ""),
            }
        )
    for extracted in extraction:
        name = str(extracted.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        note = str(extracted.get("note") or "")
        error = str(extracted.get("error") or "")
        chars = int(extracted.get("chars") or 0)
        probe = ExtractedDocument(
            name=name,
            path=str(extracted.get("path") or ""),
            kind=str(extracted.get("kind") or ""),
            chars=chars,
            note=note,
            error=error,
            truncated=bool(extracted.get("truncated")),
        )
        index.append(
            {
                "name": name,
                "kind": probe.kind,
                "chars": chars,
                "purpose": str(
                    extracted.get("purpose") or document_purpose(name, "", note)
                ),
                "status": str(
                    extracted.get("status") or document_status(probe)
                ),
                "note": note,
                "error": error,
                "url": str(extracted.get("url") or ""),
            }
        )
    return index



def _clean_text(text: str) -> str:
    if not text:
        return ""
    text = str(text).replace("\x00", "").replace("\x07", " | ")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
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


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    text = _clean_text(text)
    if max_chars and len(text) > max_chars:
        return text[:max_chars].rstrip() + "\n… [текст обрезан]", True
    return text, False


def _decode_bytes(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1251", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _docx_media_text(
    path: Path,
    *,
    vision: VisionCallback | None,
    ocr: OCRSettings | None,
    max_images: int = 20,
) -> tuple[str, str]:
    """OCR images embedded in a DOCX (a scanned document without a text layer)."""
    with zipfile.ZipFile(path) as archive:
        media = [
            name
            for name in archive.namelist()
            if name.startswith("word/media/")
            and Path(name).suffix.lower() in IMAGE_EXTENSIONS
        ]
        if not media:
            return "", ""
        folder = path.parent / f"{path.stem}_media"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        parts: list[str] = []
        notes: list[str] = []
        try:
            for index, name in enumerate(media[:max_images], start=1):
                target = folder / (
                    f"{index:02d}_"
                    + safe_filename(Path(name).name, f"image_{index}")
                )
                try:
                    with archive.open(name) as source, target.open("wb") as dest:
                        shutil.copyfileobj(source, dest)
                except (OSError, zipfile.BadZipFile) as exc:
                    notes.append(f"{Path(name).name}: ошибка распаковки: {exc}")
                    continue
                text, note = _image_text(target, vision, ocr)
                if text:
                    if not looks_like_real_text(text):
                        notes.append(
                            f"{Path(name).name}: текст не распознан "
                            "(мало текста или низкое качество OCR)"
                        )
                    else:
                        parts.append(f"### {Path(name).name}\n{text}")
                if note:
                    notes.append(f"{Path(name).name}: {note}")
            if len(media) > max_images:
                notes.append(f"изображений больше {max_images}, остальные не читались")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    return "\n".join(parts), "; ".join(notes)


def _docx_text(
    path: Path,
    *,
    vision: VisionCallback | None = None,
    ocr: OCRSettings | None = None,
) -> tuple[str, str]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if "word/document.xml" not in names:
            raise ValueError("в DOCX нет word/document.xml")
        parts: list[str] = []
        for name in ["word/document.xml"] + sorted(
            item for item in names if re.match(r"word/(header|footer)\d*\.xml$", item)
        ):
            try:
                root = ElementTree.fromstring(archive.read(name))
            except (ElementTree.ParseError, KeyError):
                continue

            def walk(element: ElementTree.Element) -> None:
                tag = element.tag.rsplit("}", 1)[-1]
                if tag == "t":
                    parts.append(element.text or "")
                elif tag == "tab":
                    parts.append("\t")
                elif tag in {"br", "cr"}:
                    parts.append("\n")
                elif tag == "tc":
                    parts.append(" | ")
                elif tag == "instrText":
                    return
                for child in list(element):
                    walk(child)
                if tag == "p":
                    parts.append("\n")
                elif tag == "tr":
                    parts.append("\n")

            walk(root)
        text = "".join(parts)
    text = _clean_text(text)
    note = "OOXML"
    if len(text) < MIN_PDF_TEXT_CHARS:
        media_text, media_note = _docx_media_text(path, vision=vision, ocr=ocr)
        if media_text:
            text = _clean_text(text + "\n" + media_text)
            note = "OOXML + OCR изображений"
        elif media_note:
            note = f"OOXML; изображения: {media_note}"
    return text, note


def _xlsx_text(path: Path) -> tuple[str, str]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root:
                text = "".join(
                    node.text or "" for node in item.iter() if node.tag.rsplit("}", 1)[-1] == "t"
                )
                shared.append(text)
        parts: list[str] = []
        sheets = sorted(name for name in names if re.match(r"xl/worksheets/sheet\d+\.xml$", name))
        for sheet in sheets:
            parts.append(f"\n--- {sheet} ---\n")
            root = ElementTree.fromstring(archive.read(sheet))
            for row in root.iter():
                if row.tag.rsplit("}", 1)[-1] != "row":
                    continue
                cells: list[str] = []
                for cell in row:
                    if cell.tag.rsplit("}", 1)[-1] != "c":
                        continue
                    cell_type = cell.attrib.get("t", "")
                    value = ""
                    for child in cell:
                        local = child.tag.rsplit("}", 1)[-1]
                        if local == "v":
                            value = child.text or ""
                        elif local == "is":
                            value = "".join(
                                node.text or ""
                                for node in child.iter()
                                if node.tag.rsplit("}", 1)[-1] == "t"
                            )
                    if cell_type == "s":
                        try:
                            value = shared[int(value)]
                        except (ValueError, IndexError):
                            pass
                    cells.append(value)
                if any(cells):
                    parts.append(" | ".join(cells))
        return _clean_text("\n".join(parts)), "OOXML XLSX"


def _word_com_text(path: Path) -> tuple[str, str]:
    import pythoncom  # type: ignore[import-not-found]
    import win32com.client  # type: ignore[import-not-found]

    pythoncom.CoInitialize()
    word = None
    document = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        document = word.Documents.Open(
            str(path),
            ConfirmConversions=False,
            ReadOnly=True,
            AddToRecentFiles=False,
        )
        text = document.Content.Text
        return _clean_text(str(text)), "Word COM"
    finally:
        if document is not None:
            try:
                document.Close(0)
            except Exception:  # noqa: BLE001 - best effort COM cleanup
                pass
        if word is not None:
            try:
                word.Quit()
            except Exception:  # noqa: BLE001 - best effort COM cleanup
                pass
        try:
            pythoncom.CoUninitialize()
        except Exception:  # noqa: BLE001 - best effort COM cleanup
            pass


def _xls_text(path: Path) -> tuple[str, str]:
    """Old BIFF .xls via xlrd: rows joined with « | » like the XLSX reader."""
    import xlrd

    book = xlrd.open_workbook(str(path), on_demand=True)
    parts: list[str] = []
    try:
        for sheet in book.sheets():
            parts.append(f"\n--- {sheet.name} ---\n")
            for index in range(sheet.nrows):
                values: list[str] = []
                for value in sheet.row_values(index):
                    text = str(value).strip()
                    if text.endswith(".0") and text[:-2].isdigit():
                        text = text[:-2]
                    values.append(text)
                if any(values):
                    parts.append(" | ".join(values))
    finally:
        book.release_resources()
    return "\n".join(parts), "XLS (xlrd)"


def _binary_text(path: Path) -> str:
    """Crude fallback for legacy binary files: pull readable UTF-16/CP1251 runs."""
    data = path.read_bytes()
    chunks: list[str] = []
    # UTF-16LE runs (Word often stores text this way).
    for match in re.finditer(rb"(?:[\x20-\x7e\xa0-\xff]\x00){4,}", data):
        try:
            chunks.append(match.group(0).decode("utf-16le"))
        except UnicodeDecodeError:
            pass
    # CP1251 runs.
    for match in re.finditer(rb"[\x20-\x7e\xa0-\xff]{6,}", data):
        try:
            text = match.group(0).decode("cp1251")
        except UnicodeDecodeError:
            continue
        letters = sum(ch.isalpha() for ch in text)
        if letters >= max(4, len(text) // 3):
            chunks.append(text)
    return _clean_text("\n".join(chunks))


def _pdf_text(
    path: Path, ocr: OCRSettings | None = None
) -> tuple[str, int, str]:
    settings = ocr if ocr is not None else OCRSettings()
    try:
        from .pdf_reader import read_pdf

        result = read_pdf(path, settings)
        if result.pages:
            return result.text, result.pages, result.note
    except Exception as exc:  # noqa: BLE001 - fall back to the pypdf reader
        log.warning("Умное чтение PDF не сработало для %s: %s", path.name, exc)
    return _pypdf_text(path, settings)


def _pypdf_text(
    path: Path, settings: OCRSettings
) -> tuple[str, int, str]:
    from pypdf import PdfReader  # type: ignore[import-not-found]

    reader = PdfReader(str(path))
    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:  # noqa: BLE001 - one bad page must not kill the doc
            log.warning("PDF %s: не удалось извлечь страницу: %s", path.name, exc)
    text = _clean_text("\n\n".join(pages))
    note = "pypdf"
    if len(text) < MIN_PDF_TEXT_CHARS:
        text, note = _ocr_pdf_text(path, text, settings)
    return text, len(reader.pages), note


def _ocr_pdf_text(path: Path, text: str, settings: OCRSettings) -> tuple[str, str]:
    """OCR a scanned PDF and keep whichever text is richer."""
    if not settings.enabled:
        return text, "pypdf: похоже на скан, текстовый слой отсутствует"
    try:
        result = ocr_pdf(
            path,
            max_pages=settings.max_pages,
            dpi=settings.dpi,
            languages=settings.languages,
        )
    except Exception as exc:  # noqa: BLE001 - OCR must not kill the document
        log.warning("OCR не сработал для %s: %s", path.name, exc)
        return text, f"pypdf: похоже на скан; OCR не сработал: {exc}"

    ocr_text = _clean_text(result.text)
    pages_note = f"OCR Windows ({result.language or '?'}): {result.pages}"
    if result.total_pages > result.pages:
        pages_note += f" из {result.total_pages}"
    pages_note += " стр."
    if not ocr_text:
        return text, "pypdf: текстовый слой отсутствует; OCR не нашёл текст"
    if len(ocr_text) > len(text):
        log.info("PDF %s: OCR дал %d символов", path.name, len(ocr_text))
        return ocr_text, pages_note
    return text, f"pypdf; {pages_note} не улучшил результат"


def _rtf_text(raw: str) -> str:
    def hex_char(match: re.Match[str]) -> str:
        try:
            return bytes([int(match.group(1), 16)]).decode("cp1251")
        except (ValueError, UnicodeDecodeError):
            return ""

    text = re.sub(r"\\'([0-9a-fA-F]{2})", hex_char, raw)
    text = re.sub(
        r"\\u(-?\d+)\??",
        lambda match: chr(int(match.group(1)) % 65536),
        text,
    )
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
    text = text.replace("{", "").replace("}", "")
    return _clean_text(text)


def _html_text(raw: str) -> str:
    try:
        from bs4 import BeautifulSoup

        return _clean_text(BeautifulSoup(raw, "html.parser").get_text("\n", strip=True))
    except Exception:  # noqa: BLE001 - regex fallback is fine
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        return _clean_text(html_module.unescape(text))


def _image_text(
    path: Path,
    vision: VisionCallback | None,
    ocr: OCRSettings | None = None,
) -> tuple[str, str]:
    settings = ocr if ocr is not None else OCRSettings()
    note_parts: list[str] = []
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(path) as image:
            note_parts.append(f"{image.width}x{image.height}px")
    except Exception as exc:  # noqa: BLE001 - metadata is optional
        note_parts.append(f"размер не определён: {exc}")
    if settings.enabled:
        try:
            text = _clean_text(ocr_image(path, settings=settings))
            if text.strip():
                if not looks_like_real_text(text):
                    note_parts.append(
                        "OCR: текст не распознан (похоже на битый скан)"
                    )
                    return "", "; ".join(note_parts)
                note_parts.append("OCR")
                return text, "; ".join(note_parts)
            note_parts.append("OCR: текст не найден")
        except Exception as exc:  # noqa: BLE001 - OCR is best effort
            note_parts.append(f"OCR не сработал: {exc}")
    if vision is None:
        note_parts.append("OCR/vision не подключён")
        return "", "; ".join(note_parts)
    try:
        text = vision(path)
        note_parts.append("vision")
        return _clean_text(text), "; ".join(note_parts)
    except Exception as exc:  # noqa: BLE001 - vision is best effort
        note_parts.append(f"vision не сработал: {exc}")
        return "", "; ".join(note_parts)


def _zip_text(
    path: Path,
    *,
    vision: VisionCallback | None,
    max_chars: int,
    depth: int,
    ocr: OCRSettings | None = None,
) -> tuple[str, str]:
    unpacked = path.parent / f"{path.stem}_unpacked"
    if unpacked.exists():
        shutil.rmtree(unpacked, ignore_errors=True)
    unpacked.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []
    notes: list[str] = []
    total = 0
    binary_found = False
    with zipfile.ZipFile(path) as archive:
        entries = [item for item in archive.infolist() if not item.is_dir()]
        for index, entry in enumerate(entries[:40], start=1):
            name = entry.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                continue
            if name.lower().startswith("__macosx/"):
                continue
            filename = safe_filename(Path(name).name, f"file_{index}")
            if not Path(filename).suffix:
                continue
            suffix = Path(filename).suffix.lower()
            if suffix not in SUPPORTED_EXTENSIONS:
                notes.append(f"{filename}: формат не поддерживается")
                continue
            total += entry.file_size
            if total > 40 * 1024 * 1024:
                notes.append("архив обрезан: больше 40 МБ распакованных данных")
                break
            target = unpacked / f"{index:02d}_{filename}"
            try:
                with archive.open(entry) as source, target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
            except (OSError, zipfile.BadZipFile) as exc:
                notes.append(f"{filename}: ошибка распаковки: {exc}")
                continue
            extracted = extract_document(
                target,
                vision=vision,
                max_chars=max_chars,
                ocr=ocr,
                _depth=depth + 1,
            )
            if extracted.text:
                parts.append(f"\n### {filename}\n{extracted.text}")
                if "извлечены строки" in extracted.note:
                    binary_found = True
            if suffix in BINARY_EXTENSIONS:
                labels = {
                    ".fdb": "база Firebird (1С)",
                    ".ibd": "база InterBase (1С)",
                    ".baz": "база 1С 7.7",
                    ".arx": "внешний отчёт/база 1С 7.7",
                    ".mdb": "база Access",
                    ".accdb": "база Access",
                }
                notes.append(
                    f"{filename}: {labels.get(suffix, 'бинарный формат')}"
                )
            if extracted.error:
                notes.append(f"{filename}: {extracted.error}")
    text, truncated = _truncate("\n".join(parts), max_chars)
    note = f"архив: {len(entries)} файлов"
    if notes:
        note += "; " + "; ".join(notes[:8])
    if truncated:
        note += "; текст обрезан"
    if text and not binary_found and not looks_like_real_text(text):
        note += "; текст не распознан (низкое качество OCR)"
        text = ""
    return text, note


def extract_document(
    path: Path | str,
    *,
    vision: VisionCallback | None = None,
    max_chars: int = 12000,
    ocr: OCRSettings | None = None,
    _depth: int = 0,
) -> ExtractedDocument:
    """Extract readable text from one tender attachment.

    Supported: DOCX/DOCM, legacy DOC via Word COM (with a binary fallback),
    PDF via pypdf with Windows OCR for scans, XLSX via OOXML, ZIP archives,
    text/HTML/RTF/CSV/JSON/XML, and images via Windows OCR or a vision callback.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    name = path.name
    kind = suffix.lstrip(".") or "unknown"
    settings = ocr if ocr is not None else OCRSettings()
    try:
        if suffix in {".docx", ".docm"}:
            text, note = _docx_text(path, vision=vision, ocr=settings)
        elif suffix == ".xlsx" or suffix == ".xlsm":
            try:
                text, note = _xlsx_text(path)
            except Exception as exc:  # noqa: BLE001 - old XLS renamed to .xlsx
                log.warning(
                    "XLSX %s не читается как OOXML (%s), пробую старый XLS",
                    path.name,
                    exc,
                )
                try:
                    text, note = _xls_text(path)
                except Exception:  # noqa: BLE001 - last resort
                    text = _binary_text(path)
                    note = (
                        "файл не OOXML и не BIFF; извлечён бинарный текст, "
                        "проверьте вручную"
                    )
        elif suffix == ".doc":
            try:
                text, note = _word_com_text(path)
            except Exception as exc:  # noqa: BLE001 - fall back to binary text
                log.warning("Word COM не сработал для %s: %s", path, exc)
                text = _binary_text(path)
                note = f"Word COM недоступен ({exc}); извлечён бинарный текст"
        elif suffix == ".pdf":
            text, pages, note = _pdf_text(path, settings)
            text, truncated = _truncate(text, max_chars)
            if truncated and "обрезан" not in note:
                note = (note + "; текст обрезан").strip("; ")
            return ExtractedDocument(
                name=name,
                path=str(path),
                kind=kind,
                text=text,
                chars=len(text),
                pages=pages,
                note=note,
                truncated=truncated,
            )
        elif suffix == ".xls":
            try:
                text, note = _xls_text(path)
            except Exception as exc:  # noqa: BLE001 - fall back to binary text
                log.warning("XLS %s не читается через xlrd (%s)", path.name, exc)
                text = _binary_text(path)
                note = "старый XLS: бинарное извлечение, проверьте вручную"
        elif suffix == ".zip" and _depth < 2:
            text, note = _zip_text(
                path,
                vision=vision,
                max_chars=max_chars,
                depth=_depth,
                ocr=settings,
            )
        elif suffix in {".html", ".htm"}:
            text = _html_text(_decode_bytes(path.read_bytes()))
            note = "HTML"
        elif suffix == ".rtf":
            text = _rtf_text(_decode_bytes(path.read_bytes()))
            note = "RTF"
        elif suffix in TEXT_EXTENSIONS:
            text = _clean_text(_decode_bytes(path.read_bytes()))
            note = "текст"
        elif suffix in IMAGE_EXTENSIONS:
            text, note = _image_text(path, vision, settings)
        elif suffix in BINARY_EXTENSIONS:
            labels = {
                ".fdb": "база Firebird (1С)",
                ".ibd": "база InterBase (1С)",
                ".baz": "база 1С 7.7",
                ".arx": "внешний отчёт/база 1С 7.7",
                ".db": "бинарная база",
                ".dat": "бинарные данные",
                ".mdb": "база Access",
                ".accdb": "база Access",
            }
            label = labels.get(suffix, "бинарный формат")
            text = _binary_text(path)
            note = (
                f"{label}: извлечены строки"
                if text
                else f"{label}: текстовых строк не найдено"
            )
        elif suffix == ".zip":
            text, note = "", "вложенный архив: глубина распаковки превышена"
        else:
            raw = path.read_bytes()
            text = _clean_text(_decode_bytes(raw))
            note = "неизвестный формат: попытка текстового извлечения"
        text, truncated = _truncate(text, max_chars)
        if truncated and "обрезан" not in note:
            note = (note + "; текст обрезан").strip("; ")
        return ExtractedDocument(
            name=name,
            path=str(path),
            kind=kind,
            text=text,
            chars=len(text),
            note=note,
            truncated=truncated,
        )
    except Exception as exc:  # noqa: BLE001 - one attachment must not kill the run
        log.warning("Не удалось извлечь %s: %s", path, exc)
        return ExtractedDocument(
            name=name,
            path=str(path),
            kind=kind,
            error=f"{type(exc).__name__}: {exc}",
        )


def extract_all(
    documents: list[dict],
    *,
    vision: VisionCallback | None = None,
    max_chars_per_doc: int = 12000,
    max_total_chars: int = 24000,
    ocr: OCRSettings | None = None,
) -> list[ExtractedDocument]:
    results: list[ExtractedDocument] = []
    total = 0
    ordered = sorted(documents, key=document_priority)
    for document in ordered:
        original_name = str(document.get("name") or "")
        path_value = str(document.get("path") or "")
        if not path_value:
            results.append(
                describe_document(
                    ExtractedDocument(
                        name=original_name or "document",
                        path="",
                        error=str(document.get("error") or "файл не скачан"),
                    ),
                    original_name,
                )
            )
            continue
        remaining = max(0, max_total_chars - total)
        if remaining > MIN_HEAD_CHARS:
            budget = min(max_chars_per_doc, remaining)
        else:
            # Never skip a document silently: read at least its head so it can
            # be indexed and the report can say what it is. The total may grow
            # by MIN_HEAD_CHARS per remaining document, which is bounded.
            budget = MIN_HEAD_CHARS
        extracted = extract_document(
            path_value,
            vision=vision,
            max_chars=budget,
            ocr=ocr,
        )
        if remaining <= MIN_HEAD_CHARS and extracted.chars > 0:
            extracted.truncated = True
            if "общий лимит" not in extracted.note:
                extracted.note = (
                    extracted.note + "; прочитан частично: общий лимит текста"
                ).strip("; ")
            log.info(
                "Извлечение: %s прочитан частично (общий лимит), %d символов",
                (original_name or extracted.name)[:40],
                extracted.chars,
            )
        # Keep the tender's original attachment name (without the numeric
        # download prefix) so the report can match extraction to documents.
        if original_name:
            extracted.name = original_name
        describe_document(extracted, original_name)
        total += extracted.chars
        results.append(extracted)
    return results


def total_chars(documents: list[ExtractedDocument]) -> int:
    return sum(item.chars for item in documents)


def extraction_summary(documents: list[ExtractedDocument]) -> list[dict]:
    return [item.to_dict() for item in documents]
