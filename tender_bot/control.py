"""Signed remote control list: suspend a license or a machine.

The seller publishes ``control.json`` next to ``version.json``. The file is
signed with the same Ed25519 key as licenses and updates and lists suspended
license numbers and machine IDs. The client downloads the list and checks it
locally, so no machine ID or license is sent to the seller.

If the list cannot be fetched, the last verified copy is used for
``grace_days`` (default 14). After that the program fails open: a hosting
outage must not stop a paying customer's bot. A determined user can block the
domain or patch the code anyway; this is a contractual tool, not DRM.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

log = logging.getLogger(__name__)

DEFAULT_GRACE_DAYS = 14
MODES = {"active", "read_only", "suspended"}
DIAGNOSTIC_ACTIONS = {
    "other",
    "check",
    "license",
    "doctor",
    "backup",
    "update",
    "update_check",
    "update_auto",
    "stats",
    "status",
    "init_client",
    "export_outcomes",
    "control_check",
}
AI_ACTIONS = {"review", "deep", "worker", "worker_once", "gate_agent"}


class ControlError(RuntimeError):
    """The control list cannot be verified or read."""


@dataclass(frozen=True)
class ControlStatus:
    mode: str = "active"
    message: str = ""
    reason: str = ""
    updated_at: str = ""

    @property
    def suspended(self) -> bool:
        return self.mode == "suspended"

    @property
    def read_only(self) -> bool:
        return self.mode in {"read_only", "suspended"}


def _canonical(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _b64decode(value: str) -> bytes:
    import base64

    text = str(value or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def control_public_key() -> bytes:
    from .licensing import PUBLIC_KEY_PATH

    try:
        return PUBLIC_KEY_PATH.read_bytes()
    except OSError as exc:
        raise ControlError("нет публичного ключа управления") from exc


def verify_control(
    document: dict, public_key_pem: bytes | str | None = None
) -> dict:
    if not isinstance(document, dict):
        raise ControlError("список управления имеет неверный формат")
    payload = document.get("payload")
    signature = str(document.get("signature") or "")
    if not isinstance(payload, dict) or not signature:
        raise ControlError("в списке управления нет данных или подписи")
    payload = dict(payload)  # never mutate the signed document
    key = serialization.load_pem_public_key(
        public_key_pem or control_public_key()
    )
    if not isinstance(key, Ed25519PublicKey):
        raise ControlError("публичный ключ имеет неверный тип")
    try:
        key.verify(_b64decode(signature), _canonical(payload))
    except (InvalidSignature, ValueError) as exc:
        raise ControlError("подпись списка управления не совпадает") from exc
    mode = str(payload.get("mode") or "active").lower()
    if mode not in MODES:
        raise ControlError(f"неизвестный режим управления: {mode}")
    payload["mode"] = mode
    for key_name in ("suspended_licenses", "suspended_machines"):
        values = payload.get(key_name)
        payload[key_name] = [
            str(item).upper() for item in values
        ] if isinstance(values, list) else []
    return payload


def control_url(config) -> str:
    explicit = str(getattr(config, "control_url", "") or "").strip()
    if explicit:
        return explicit
    update_url = str(getattr(config, "update_url", "") or "").strip()
    if not update_url:
        return ""
    parts = urlsplit(update_url)
    path = parts.path.rsplit("/", 1)[0] + "/control.json"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _cache_path(config) -> Path:
    root = Path(getattr(config, "root", Path.cwd()))
    return Path(getattr(config, "data_dir", root / "data")) / "control_state.json"


def read_cache(config) -> tuple[dict | None, str]:
    try:
        data = json.loads(_cache_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, ""
    if not isinstance(data, dict):
        return None, ""
    document = data.get("document")
    fetched_at = str(data.get("fetched_at") or "")
    if not isinstance(document, dict):
        return None, ""
    try:
        payload = verify_control(document)
    except ControlError as exc:
        log.warning("Список управления в кэше повреждён: %s", exc)
        return None, ""
    return payload, fetched_at


def refresh_control(config, *, timeout: float = 15.0) -> str:
    """Fetch and verify the control list; never raises. Returns a log line."""
    url = control_url(config)
    if not url:
        return "no-url"
    try:
        response = requests.get(url, timeout=timeout)
        if response.status_code != 200:
            return f"http {response.status_code}"
        document = response.json()
        payload = verify_control(document)
    except (requests.RequestException, ValueError, ControlError) as exc:
        log.warning("Список управления не получен: %s", exc)
        return f"error: {exc}"
    path = _cache_path(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now().isoformat(timespec="seconds"),
                    "document": document,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except (OSError, ValueError) as exc:
        log.warning("Не удалось сохранить список управления: %s", exc)
    return f"ok: {payload.get('mode', 'active')}"


def _installed_license_id(config) -> str:
    from .licensing import license_path, verify_license

    path = license_path(config)
    if not path.exists():
        return ""
    try:
        return verify_license(path.read_text(encoding="utf-8")).license_id
    except Exception:  # noqa: BLE001 - a broken key is handled by licensing
        return ""


def control_status(config) -> ControlStatus:
    payload, fetched_at = read_cache(config)
    if payload is None:
        return ControlStatus()
    grace = DEFAULT_GRACE_DAYS
    try:
        grace = max(1, int(payload.get("grace_days") or DEFAULT_GRACE_DAYS))
    except (TypeError, ValueError):
        pass
    if fetched_at:
        try:
            age = datetime.now() - datetime.fromisoformat(fetched_at)
            if age > timedelta(days=grace):
                log.warning(
                    "Список управления устарел (%s дн.) — работа продолжается",
                    age.days,
                )
                return ControlStatus()
        except ValueError:
            pass

    from .licensing import machine_id

    mode = str(payload.get("mode") or "active")
    message = str(payload.get("message") or "")
    reason = ""
    if mode == "suspended":
        reason = "приостановлено поставщиком"
    machine = machine_id()
    license_id = _installed_license_id(config)
    if machine in payload.get("suspended_machines", []):
        mode, reason = "suspended", "компьютер в списке приостановки"
    if license_id and license_id.upper() in payload.get("suspended_licenses", []):
        mode, reason = "suspended", "лицензия в списке приостановки"
    if mode == "suspended":
        message = message or (
            "Доступ приостановлен. Свяжитесь с поставщиком TenderBot."
        )
    return ControlStatus(
        mode=mode,
        message=message,
        reason=reason,
        updated_at=str(payload.get("updated_at") or ""),
    )


def gate_action(config, action: str) -> tuple[bool, str]:
    """Should this CLI action be blocked by the control list?"""
    status = control_status(config)
    if status.mode == "active":
        return False, ""
    if status.mode == "suspended":
        if action in DIAGNOSTIC_ACTIONS:
            return False, ""
        return True, (
            f"{status.message} Причина: {status.reason}. "
            "Доступны --license, --doctor, --backup, --version и обновления."
        )
    if action in AI_ACTIONS:
        return True, (
            f"Глубокий разбор приостановлен поставщиком. {status.message}"
        )
    return False, ""


def status_text(config) -> str:
    status = control_status(config)
    if status.mode == "active":
        return "Управление: активно"
    lines = [f"Управление: {status.mode}", f"Причина: {status.reason}"]
    if status.message:
        lines.append(status.message)
    if status.updated_at:
        lines.append(f"Обновлено: {status.updated_at}")
    return "\n".join(lines)
