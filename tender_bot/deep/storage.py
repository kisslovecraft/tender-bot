from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse

from ..documents import download_url
from ..http import HttpClient
from ..textutils import now_iso

log = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^0-9A-Za-zА-Яа-яЁё._ ()\[\]-]+")
_CONTENT_TYPE_EXT = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/html": ".html",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/tiff": ".tif",
    "image/webp": ".webp",
}
_MAGIC_EXT = (
    (b"%PDF", ".pdf"),
    (b"PK\x03\x04", ".zip"),
    (b"\xd0\xcf\x11\xe0", ".doc"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
)


def safe_filename(name: str, fallback: str = "document") -> str:
    """Return a filesystem-safe single path component (Cyrillic is kept)."""
    raw = unquote(str(name or "")).strip().replace("\\", "/").split("/")[-1]
    raw = _SAFE_NAME_RE.sub("_", raw).strip(" .")
    if not raw:
        raw = fallback
    if len(raw) > 150:
        stem = Path(raw).stem[:120]
        suffix = Path(raw).suffix[:12]
        raw = stem + suffix
    return raw


def _content_disposition_name(value: str) -> str:
    if not value:
        return ""
    match = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", value, re.IGNORECASE)
    if match:
        return unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename\s*=\s*"([^"]+)"', value, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"filename\s*=\s*([^;]+)", value, re.IGNORECASE)
    if match:
        return match.group(1).strip().strip('"')
    return ""


def guess_extension(name: str, content_type: str, data: bytes) -> str:
    suffix = Path(name).suffix.lower()
    if suffix:
        return suffix
    for prefix, extension in _MAGIC_EXT:
        if data.startswith(prefix):
            return extension
    content_type = (content_type or "").split(";")[0].strip().lower()
    return _CONTENT_TYPE_EXT.get(content_type, "")


@dataclass
class StoredDocument:
    name: str
    path: str
    url: str = ""
    size: int = 0
    sha256: str = ""
    content_type: str = ""
    downloaded_at: str = ""
    error: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DocumentStore:
    """Download tender attachments into a temporary per-tender folder.

    The store is deliberately simple: one directory per tender, a JSON
    manifest with download metadata, and a TTL cleanup.  It is safe to call
    ``store_documents`` repeatedly: already downloaded files are reused by URL.
    """

    root: Path
    ttl_days: int = 7
    max_file_bytes: int = 25 * 1024 * 1024
    max_documents: int = 12
    _last_manifest: dict = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.root = Path(self.root)

    def tender_dir(self, source: str, external_id: str) -> Path:
        key = safe_filename(f"{source}_{external_id}", "tender")
        path = self.root / key
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def manifest_path(directory: Path) -> Path:
        return Path(directory) / "manifest.json"

    def load_manifest(self, directory: Path) -> dict:
        path = self.manifest_path(directory)
        if not path.exists():
            return {"documents": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            log.warning("Не удалось прочитать манифест %s", path)
            return {"documents": []}
        if not isinstance(data, dict):
            return {"documents": []}
        data.setdefault("documents", [])
        return data

    def save_manifest(self, directory: Path, manifest: dict) -> None:
        manifest["updated_at"] = now_iso()
        path = self.manifest_path(directory)
        temp = path.with_suffix(".tmp")
        temp.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp.replace(path)

    def _download_one(
        self,
        client: HttpClient,
        document: dict,
        directory: Path,
        index: int,
    ) -> StoredDocument:
        name = str(document.get("name") or f"document_{index}")
        url = str(document.get("url") or download_url(str(document.get("info_url") or "")))
        if not url:
            return StoredDocument(name=name, path="", error="нет ссылки на файл")
        try:
            response = client.get(url)
        except Exception as exc:  # noqa: BLE001 - network errors are recorded per file
            return StoredDocument(name=name, path="", url=url, error=f"ошибка скачивания: {exc}")

        data = response.content or b""
        content_type = response.headers.get("Content-Type", "")
        if not data:
            return StoredDocument(
                name=name, path="", url=url, content_type=content_type, error="пустой файл"
            )
        if len(data) > self.max_file_bytes:
            return StoredDocument(
                name=name,
                path="",
                url=url,
                size=len(data),
                content_type=content_type,
                error=f"файл больше лимита {self.max_file_bytes // (1024 * 1024)} МБ",
            )
        lowered_type = content_type.split(";")[0].strip().lower()
        if lowered_type in {"application/json", "text/json"} and data.lstrip()[:1] in {b"{", b"["}:
            return StoredDocument(
                name=name,
                path="",
                url=url,
                size=len(data),
                content_type=content_type,
                error="сайт вернул JSON вместо файла (возможно, нужна сессия)",
            )

        header_name = _content_disposition_name(response.headers.get("Content-Disposition", ""))
        filename = safe_filename(header_name or name, f"document_{index}")
        extension = guess_extension(filename, content_type, data)
        if extension and not Path(filename).suffix:
            filename += extension
        path = Path(directory) / f"{index:02d}_{filename}"
        try:
            path.write_bytes(data)
        except OSError as exc:
            return StoredDocument(
                name=filename, path="", url=url, size=len(data), error=f"ошибка записи: {exc}"
            )
        return StoredDocument(
            name=filename,
            path=str(path),
            url=url,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            content_type=content_type,
            downloaded_at=now_iso(),
        )

    def store_documents(
        self,
        client: HttpClient,
        source: str,
        external_id: str,
        documents: list[dict] | None,
        *,
        force: bool = False,
    ) -> list[StoredDocument]:
        directory = self.tender_dir(source, external_id)
        manifest = self.load_manifest(directory)
        existing = {
            str(item.get("url") or ""): item
            for item in manifest.get("documents", [])
            if isinstance(item, dict)
        }
        stored: list[StoredDocument] = []
        for index, document in enumerate((documents or [])[: self.max_documents], start=1):
            if not isinstance(document, dict):
                continue
            url = str(document.get("url") or download_url(str(document.get("info_url") or "")))
            cached = existing.get(url) if url else None
            if cached and not force:
                cached_path = Path(str(cached.get("path") or ""))
                if cached_path.exists() and cached_path.is_file():
                    stored.append(
                        StoredDocument(
                            name=str(cached.get("name") or cached_path.name),
                            path=str(cached_path),
                            url=url,
                            size=int(cached.get("size") or cached_path.stat().st_size),
                            sha256=str(cached.get("sha256") or ""),
                            content_type=str(cached.get("content_type") or ""),
                            downloaded_at=str(cached.get("downloaded_at") or ""),
                            note="из кэша",
                        )
                    )
                    continue
            item = self._download_one(client, document, directory, index)
            stored.append(item)
            manifest["documents"] = [
                entry for entry in manifest.get("documents", [])
                if str(entry.get("url") or "") != url
            ]
            manifest["documents"].append(item.to_dict())
            self.save_manifest(directory, manifest)
            existing[url] = item.to_dict()
        manifest["source"] = source
        manifest["external_id"] = external_id
        manifest["documents"] = [
            item.to_dict() for item in stored if item.path
        ] or manifest.get("documents", [])
        self.save_manifest(directory, manifest)
        return stored

    def cleanup(self, now: datetime | None = None) -> int:
        """Remove tender folders older than ``ttl_days``. Returns count removed."""
        if not self.root.exists():
            return 0
        cutoff = (now or datetime.now()) - timedelta(days=max(1, self.ttl_days))
        removed = 0
        for directory in self.root.iterdir():
            if not directory.is_dir():
                continue
            manifest = self.load_manifest(directory)
            stamp = str(manifest.get("updated_at") or "")
            try:
                updated = datetime.fromisoformat(stamp)
            except (TypeError, ValueError):
                updated = datetime.fromtimestamp(directory.stat().st_mtime)
            if updated < cutoff:
                try:
                    shutil.rmtree(directory)
                    removed += 1
                except OSError as exc:
                    log.warning("Не удалось удалить %s: %s", directory, exc)
        return removed

    def folder_size(self, source: str, external_id: str) -> int:
        directory = self.root / safe_filename(f"{source}_{external_id}", "tender")
        if not directory.exists():
            return 0
        return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


def document_url(document: dict) -> str:
    """Resolve the direct URL for a stored document record."""
    return str(document.get("url") or download_url(str(document.get("info_url") or "")))


def url_basename(url: str) -> str:
    return safe_filename(Path(urlparse(url).path).name or "document")
