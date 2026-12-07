"""Signed source updates: manifest, archive verification, apply and rollback.

The customer's installation is a source tree, so an update is a zip with the
new runtime files. The manifest (``version.json``) is signed with the same
Ed25519 key as the licenses; the archive is checked by SHA-256 before anything
is replaced. The previous source tree is snapshotted to ``backups/`` and can be
restored with ``--update-rollback``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .licensing import PUBLIC_KEY_PATH

log = logging.getLogger(__name__)

MANIFEST_NAME = "version.json"
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
PROTECTED_PREFIXES = (
    ".git/",
    ".venv/",
    "backups/",
    "config/",
    "data/",
    "logs/",
    "reports/",
    "updates/",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
)
PROTECTED_NAMES = {
    "config.env",
    "license_private.pem",
    "license.key",
}


class UpdateError(RuntimeError):
    """The update cannot be verified, downloaded or applied."""


@dataclass(frozen=True)
class UpdateManifest:
    version: str
    url: str
    sha256: str
    notes: str = ""
    created_at: str = ""
    min_version: str = ""


@dataclass
class UpdateStatus:
    current: str
    manifest: UpdateManifest
    newer: bool
    message: str


@dataclass
class ApplyResult:
    from_version: str
    to_version: str
    changed_files: list[str] = field(default_factory=list)
    backup: Path | None = None


def version_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in str(text or "").strip().split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])


def is_newer(candidate: str, current: str) -> bool:
    return version_tuple(candidate) > version_tuple(current)


def canonical_payload(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    text = str(value or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_manifest(payload: dict, private_key_pem: bytes | str) -> dict:
    """Wrap a payload into ``{"payload": ..., "signature": ...}``."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = serialization.load_pem_private_key(
        private_key_pem.encode("utf-8")
        if isinstance(private_key_pem, str)
        else private_key_pem,
        password=None,
    )
    if not isinstance(key, Ed25519PrivateKey):
        raise UpdateError("приватный ключ имеет неверный тип")
    return {
        "payload": payload,
        "signature": _b64encode(key.sign(canonical_payload(payload))),
    }


def verify_manifest_document(
    document: dict, public_key_pem: bytes | str | None = None
) -> UpdateManifest:
    if not isinstance(document, dict):
        raise UpdateError("манифест обновления имеет неверный формат")
    payload = document.get("payload")
    signature = str(document.get("signature") or "")
    if not isinstance(payload, dict) or not signature:
        raise UpdateError("в манифесте нет данных или подписи")
    if public_key_pem is None:
        try:
            public_key_pem = PUBLIC_KEY_PATH.read_bytes()
        except OSError as exc:
            raise UpdateError("нет публичного ключа обновлений") from exc
    key = serialization.load_pem_public_key(
        public_key_pem.encode("utf-8")
        if isinstance(public_key_pem, str)
        else public_key_pem
    )
    if not isinstance(key, Ed25519PublicKey):
        raise UpdateError("публичный ключ имеет неверный тип")
    try:
        key.verify(_b64decode(signature), canonical_payload(payload))
    except (InvalidSignature, binascii.Error, ValueError) as exc:
        raise UpdateError("подпись манифеста не совпадает") from exc
    version = str(payload.get("version") or "").strip()
    url = str(payload.get("url") or "").strip()
    digest = str(payload.get("sha256") or "").strip().lower()
    if not version or not url or not digest:
        raise UpdateError("в манифесте нет версии, ссылки или SHA-256")
    return UpdateManifest(
        version=version,
        url=url,
        sha256=digest,
        notes=str(payload.get("notes") or ""),
        created_at=str(payload.get("created_at") or ""),
        min_version=str(payload.get("min_version") or ""),
    )


class UpdateClient:
    """Fetches the manifest and the archive over HTTP."""

    def __init__(self, session: requests.Session | None = None, timeout: float = 60.0):
        self.session = session or requests.Session()
        self.timeout = timeout

    def fetch_manifest(self, url: str) -> tuple[UpdateManifest, str]:
        try:
            response = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise UpdateError(f"не удалось скачать манифест: {exc}") from exc
        if response.status_code != 200:
            raise UpdateError(f"манифест: HTTP {response.status_code}")
        try:
            document = response.json()
        except ValueError as exc:
            raise UpdateError("манифест — не JSON") from exc
        manifest = verify_manifest_document(document)
        absolute = urljoin(url, manifest.url)
        manifest = UpdateManifest(
            version=manifest.version,
            url=absolute,
            sha256=manifest.sha256,
            notes=manifest.notes,
            created_at=manifest.created_at,
            min_version=manifest.min_version,
        )
        return manifest, url

    def download(self, manifest: UpdateManifest, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        try:
            with self.session.get(manifest.url, stream=True, timeout=self.timeout) as response:
                if response.status_code != 200:
                    raise UpdateError(f"архив: HTTP {response.status_code}")
                with target.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_ARCHIVE_BYTES:
                            raise UpdateError("архив обновления слишком большой")
                        digest.update(chunk)
                        handle.write(chunk)
        except requests.RequestException as exc:
            raise UpdateError(f"не удалось скачать архив: {exc}") from exc
        actual = digest.hexdigest()
        if actual != manifest.sha256:
            target.unlink(missing_ok=True)
            raise UpdateError(
                f"SHA-256 не совпадает: ожидался {manifest.sha256[:12]}…, "
                f"получен {actual[:12]}…"
            )
        return target


def _is_protected(relative: str) -> bool:
    name = relative.replace("\\", "/")
    if name in PROTECTED_NAMES:
        return True
    return any(name.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def _safe_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    members: list[zipfile.ZipInfo] = []
    for info in archive.infolist():
        name = info.filename.replace("\\", "/")
        if name.endswith("/"):
            continue
        if name.startswith("/") or ".." in name.split("/") or ":" in name:
            raise UpdateError(f"в архиве недопустимый путь: {info.filename}")
        members.append(info)
    return members


def _current_version() -> str:
    from . import __version__

    return __version__


def _snapshot(config, target: Path) -> Path:
    """Zip the runtime source tree that an update is allowed to replace."""
    root = Path(getattr(config, "root", Path.cwd()))
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if _is_protected(relative):
                continue
            archive.write(path, relative)
    return target


def apply_update(
    config, archive_path: Path, manifest: UpdateManifest | None = None
) -> ApplyResult:
    """Replace runtime files from a verified zip; roll back on any error."""
    root = Path(getattr(config, "root", Path.cwd()))
    archive_path = Path(archive_path)
    if manifest is not None:
        digest = hashlib.sha256()
        with archive_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != manifest.sha256:
            raise UpdateError("SHA-256 архива не совпадает с манифестом")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    from_version = _current_version()
    to_version = manifest.version if manifest else from_version
    backup = Path(getattr(config, "root", root)) / "backups" / (
        f"source_before_{from_version}_{stamp}.zip"
    )
    _snapshot(config, backup)

    staging = Path(tempfile.mkdtemp(prefix="tender_update_"))
    changed: list[str] = []
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = _safe_members(archive)
            for info in members:
                archive.extract(info, staging)
        for info in members:
            relative = info.filename.replace("\\", "/")
            if _is_protected(relative):
                continue
            source = staging / relative
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            changed.append(relative)
    except Exception as exc:  # noqa: BLE001 - restore whatever was replaced
        log.exception("Обновление не применилось, откатываюсь")
        try:
            _extract_over(backup, root)
        except Exception:  # noqa: BLE001 - report the original failure
            log.exception("Откат тоже не удался: %s", backup)
        raise UpdateError(f"обновление не применилось: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return ApplyResult(
        from_version=from_version,
        to_version=to_version,
        changed_files=changed,
        backup=backup,
    )


def _extract_over(archive_path: Path, root: Path) -> int:
    count = 0
    with zipfile.ZipFile(archive_path) as archive:
        for info in _safe_members(archive):
            relative = info.filename.replace("\\", "/")
            if _is_protected(relative):
                continue
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as handle:
                shutil.copyfileobj(source, handle)
            count += 1
    return count


def rollback(config, archive: Path | None = None) -> Path:
    """Restore the newest ``source_before_*`` snapshot (or a given one)."""
    root = Path(getattr(config, "root", Path.cwd()))
    if archive is None:
        candidates = sorted((root / "backups").glob("source_before_*.zip"))
        if not candidates:
            raise UpdateError("нет резервных копий исходников для отката")
        archive = candidates[-1]
    archive = Path(archive)
    if not archive.exists():
        raise UpdateError(f"нет файла {archive}")
    _extract_over(archive, root)
    return archive


def check_for_update(config, url: str | None = None) -> UpdateStatus:
    target = str(url or getattr(config, "update_url", "") or "").strip()
    if not target:
        raise UpdateError(
            "не задан UPDATE_URL (или передайте адрес: --update-check URL)"
        )
    client = UpdateClient()
    manifest, _ = client.fetch_manifest(target)
    current = _current_version()
    newer = is_newer(manifest.version, current)
    if newer:
        message = f"Доступна версия {manifest.version} (установлена {current})."
        if manifest.notes:
            message += f" {manifest.notes}"
    else:
        message = f"Обновлений нет: установлена {current}, на сервере {manifest.version}."
    return UpdateStatus(current=current, manifest=manifest, newer=newer, message=message)


def _state_path(config) -> Path:
    root = Path(getattr(config, "root", Path.cwd()))
    return Path(getattr(config, "data_dir", root / "data")) / "update_state.json"


def _read_state(config) -> dict:
    try:
        data = json.loads(_state_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(config, state: dict) -> None:
    path = _state_path(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        log.warning("Не удалось сохранить состояние обновлений: %s", exc)


def auto_update(config) -> str:
    """Best-effort update before a scheduled run; never raises and never blocks.

    Returns a short status for the log: ``disabled``, ``cooldown``, ``locked``,
    ``up-to-date``, ``updated X->Y`` or ``error: ...``.
    """
    from .lock import SingleInstanceLock

    from .control import control_url, refresh_control

    url = str(getattr(config, "update_url", "") or "").strip()
    has_control = bool(control_url(config))
    if not url and not has_control:
        return "disabled"
    state = _read_state(config)
    try:
        minutes = max(1, int(getattr(config, "update_check_minutes", 60)))
    except (TypeError, ValueError):
        minutes = 60
    last = str(state.get("last_check") or "")
    if last:
        try:
            age = datetime.now() - datetime.fromisoformat(last)
            if age.total_seconds() < minutes * 60:
                return "cooldown"
        except ValueError:
            pass

    control_message = ""
    if has_control:
        control_message = refresh_control(config)
        log.info("Список управления: %s", control_message)
    if not url:
        return f"control {control_message}".strip()

    root = Path(getattr(config, "root", Path.cwd()))
    data_dir = Path(getattr(config, "data_dir", root / "data"))
    # Never swap files while a collect or a deep review is running: a mixed
    # tree inside one job is worse than one more cycle on the old version.
    for name in ("ai.lock", "deep.lock", "bot.lock"):
        probe = SingleInstanceLock(data_dir / name)
        if not probe.acquire():
            return "busy"
        probe.release()

    lock = SingleInstanceLock(data_dir / "update.lock")
    if not lock.acquire():
        return "locked"
    try:
        status = check_for_update(config, url)
        if not status.newer:
            state.update(
                last_check=datetime.now().isoformat(timespec="seconds"),
                last_result="up-to-date",
                last_version=status.manifest.version,
            )
            _write_state(config, state)
            return "up-to-date"
        updates_dir = root / "updates"
        archive = updates_dir / f"tenderbot-{status.manifest.version}.zip"
        UpdateClient().download(status.manifest, archive)
        result = apply_update(config, archive, status.manifest)
        message = f"updated {result.from_version}->{result.to_version}"
        state.update(
            last_check=datetime.now().isoformat(timespec="seconds"),
            last_result=message,
            last_version=result.to_version,
        )
        _write_state(config, state)
        log.info("Автообновление: %s", message)
        return message
    except Exception as exc:  # noqa: BLE001 - a failed check must not stop work
        log.warning("Автообновление не удалось: %s", exc)
        state.update(
            last_check=datetime.now().isoformat(timespec="seconds"),
            last_result=f"error: {exc}",
        )
        _write_state(config, state)
        return f"error: {exc}"
    finally:
        lock.release()


def run_update(
    config, url: str | None = None, *, apply: bool = False
) -> tuple[UpdateStatus, ApplyResult | None]:
    status = check_for_update(config, url)
    if not status.newer and apply:
        return status, None
    if not apply:
        return status, None
    target = Path(getattr(config, "root", Path.cwd())) / "updates"
    archive = target / f"tenderbot-{status.manifest.version}.zip"
    client = UpdateClient()
    client.download(status.manifest, archive)
    result = apply_update(config, archive, status.manifest)
    return status, result
