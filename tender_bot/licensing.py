"""Offline license keys: Ed25519-signed JSON, optional expiry, machine binding.

The seller keeps ``license_private.pem`` and issues a small text file per
customer; the program ships only ``license_public.pem`` and can verify but not
forge a key. No network call is made: activation is fully offline.

A license is valid for one machine unless it was issued with ``--any-machine``.
Trial state lives in ``data/license_trial.json``; deleting it restarts the trial,
which is acceptable for a locally installed product (the code itself is on the
customer's disk anyway).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import platform
import socket
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

log = logging.getLogger(__name__)

TOKEN_PREFIX = "TB1"
PUBLIC_KEY_PATH = Path(__file__).with_name("license_public.pem")
TRIAL_DAYS = 14
STATE_LABELS = {
    "off": "проверка лицензии отключена",
    "licensed": "лицензия действует",
    "trial": "пробный период",
    "trial_expired": "пробный период закончился",
    "expired": "срок лицензии истёк",
    "invalid": "лицензия повреждена или подписана другим ключом",
    "machine_mismatch": "лицензия выдана для другого компьютера",
}


class LicenseError(RuntimeError):
    """A license token cannot be read, verified or installed."""


@dataclass(frozen=True)
class LicenseInfo:
    company: str
    machine: str
    issued: str
    expires: str
    edition: str
    license_id: str

    @property
    def expired(self) -> bool:
        if not self.expires:
            return False
        try:
            return date.today() > date.fromisoformat(self.expires)
        except ValueError:
            return True

    @property
    def days_left(self) -> int | None:
        if not self.expires:
            return None
        try:
            return (date.fromisoformat(self.expires) - date.today()).days
        except ValueError:
            return 0


@dataclass(frozen=True)
class LicenseStatus:
    state: str
    machine: str
    info: LicenseInfo | None = None
    days_left: int | None = None
    message: str = ""

    @property
    def deep_allowed(self) -> bool:
        return self.state in {"off", "licensed", "trial"}

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)


def machine_id() -> str:
    """Stable machine fingerprint: Windows MachineGuid, else hostname hash."""
    override = os.getenv("TENDERBOT_MACHINE_ID", "").strip()
    if override:
        return override.upper()
    raw = ""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except OSError:
            raw = ""
    if not raw:
        for candidate in (
            Path("/etc/machine-id"),
            Path("/var/lib/dbus/machine-id"),
        ):
            try:
                raw = candidate.read_text(encoding="utf-8").strip()
                break
            except OSError:
                continue
    if not raw:
        raw = f"{socket.gethostname()}|{platform.machine()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16].upper()


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    text = str(value or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_public_key(path: Path | None = None) -> Ed25519PublicKey:
    key_path = Path(path or PUBLIC_KEY_PATH)
    try:
        data = key_path.read_bytes()
    except OSError as exc:
        raise LicenseError(f"нет публичного ключа {key_path}") from exc
    try:
        key = serialization.load_pem_public_key(data)
    except ValueError as exc:
        raise LicenseError("публичный ключ повреждён") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise LicenseError("публичный ключ имеет неверный тип")
    return key


def sign_license(
    info: LicenseInfo, private_key_pem: bytes | str
) -> str:
    """Issue a token. Used by the seller tool, never by the installed program."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    payload = {
        "company": info.company,
        "machine": info.machine,
        "issued": info.issued,
        "expires": info.expires,
        "edition": info.edition,
        "license_id": info.license_id,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    try:
        key = serialization.load_pem_private_key(
            private_key_pem.encode("utf-8")
            if isinstance(private_key_pem, str)
            else private_key_pem,
            password=None,
        )
    except (ValueError, TypeError) as exc:
        raise LicenseError("приватный ключ не читается") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise LicenseError("приватный ключ имеет неверный тип")
    signature = key.sign(raw)
    return f"{TOKEN_PREFIX}.{_b64encode(raw)}.{_b64encode(signature)}"


def verify_license(
    token: str, public_key_pem: bytes | str | None = None
) -> LicenseInfo:
    """Check the signature and return the payload; raises :class:`LicenseError`."""
    parts = str(token or "").strip().split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise LicenseError("файл лицензии имеет неверный формат")
    try:
        raw = _b64decode(parts[1])
        signature = _b64decode(parts[2])
    except (binascii.Error, ValueError) as exc:
        raise LicenseError("файл лицензии повреждён") from exc
    if public_key_pem is not None:
        key = serialization.load_pem_public_key(
            public_key_pem.encode("utf-8")
            if isinstance(public_key_pem, str)
            else public_key_pem
        )
        if not isinstance(key, Ed25519PublicKey):
            raise LicenseError("публичный ключ имеет неверный тип")
    else:
        key = load_public_key()
    try:
        key.verify(signature, raw)
    except InvalidSignature as exc:
        raise LicenseError("подпись лицензии не совпадает") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise LicenseError("данные лицензии не читаются") from exc
    if not isinstance(payload, dict):
        raise LicenseError("данные лицензии имеют неверный формат")
    info = LicenseInfo(
        company=str(payload.get("company") or ""),
        machine=str(payload.get("machine") or "").upper(),
        issued=str(payload.get("issued") or ""),
        expires=str(payload.get("expires") or ""),
        edition=str(payload.get("edition") or "standard"),
        license_id=str(payload.get("license_id") or ""),
    )
    if info.expires:
        try:
            date.fromisoformat(info.expires)
        except ValueError as exc:
            raise LicenseError("в лицензии неверная дата окончания") from exc
    return info


def license_path(config) -> Path:
    default = Path(getattr(config, "root", Path.cwd())) / "config" / "license.key"
    return Path(getattr(config, "license_path", None) or default)


def _trial_file(config) -> Path:
    override = os.getenv("TENDERBOT_TRIAL_FILE", "").strip()
    if override:
        return Path(override)
    return Path(getattr(config, "data_dir", Path("data"))) / "license_trial.json"


def _read_trial(config) -> datetime | None:
    path = _trial_file(config)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("machine") or "").upper() != machine_id():
        return None
    try:
        return datetime.fromisoformat(str(data.get("started_at") or ""))
    except ValueError:
        return None


def _start_trial(config) -> datetime:
    started = datetime.now()
    path = _trial_file(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"started_at": started.isoformat(timespec="seconds"),
                 "machine": machine_id()},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        log.warning("Не удалось сохранить начало пробного периода: %s", exc)
    return started


def license_status(config) -> LicenseStatus:
    """Resolve the current license state; starts the trial on the first call."""
    mode = str(getattr(config, "license_mode", "enforce") or "enforce").lower()
    machine = machine_id()
    if mode in {"off", "disabled", "none"}:
        return LicenseStatus("off", machine, message=STATE_LABELS["off"])

    path = license_path(config)
    if path.exists():
        try:
            info = verify_license(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, LicenseError) as exc:
            return LicenseStatus("invalid", machine, message=str(exc))
        if info.machine and info.machine != machine:
            return LicenseStatus(
                "machine_mismatch", machine, info=info,
                message=STATE_LABELS["machine_mismatch"],
            )
        if info.expired:
            return LicenseStatus(
                "expired", machine, info=info, days_left=info.days_left,
                message=STATE_LABELS["expired"],
            )
        return LicenseStatus(
            "licensed", machine, info=info, days_left=info.days_left,
            message=STATE_LABELS["licensed"],
        )

    started = _read_trial(config) or _start_trial(config)
    left = TRIAL_DAYS - (datetime.now() - started).days
    if left > 0:
        return LicenseStatus(
            "trial", machine, days_left=left,
            message=f"{STATE_LABELS['trial']}: осталось {left} дн.",
        )
    return LicenseStatus(
        "trial_expired", machine, days_left=0, message=STATE_LABELS["trial_expired"]
    )


def feature_allowed(config, feature: str = "deep_review") -> tuple[bool, str]:
    """Deep review and the AI gate agent need a valid license or a live trial."""
    status = license_status(config)
    if status.deep_allowed:
        return True, ""
    return False, (
        f"{status.label}. Сбор, шлюз по правилам и дайджест продолжают работать; "
        "глубокий разбор и ИИ-агент приостановлены. Установите ключ: "
        "run.py --license-install license.key"
    )


def install_license(config, source: Path | str) -> LicenseInfo:
    """Verify a customer key and copy it to ``config/license.key``."""
    source = Path(source)
    try:
        token = source.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise LicenseError(f"не удалось прочитать {source}: {exc}") from exc
    info = verify_license(token)
    machine = machine_id()
    if info.machine and info.machine != machine:
        raise LicenseError(
            f"ключ выдан для компьютера {info.machine}, а этот — {machine}"
        )
    if info.expired:
        raise LicenseError(f"срок лицензии истёк {info.expires}")
    target = license_path(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(token.strip() + "\n", encoding="utf-8")
    return info


def status_text(config) -> str:
    status = license_status(config)
    lines = [
        f"Лицензия: {status.label}",
        f"Компьютер: {status.machine}",
    ]
    if status.info is not None:
        info = status.info
        lines.append(f"Компания: {info.company or '—'}")
        lines.append(f"Выдана: {info.issued or '—'}")
        lines.append(f"Действует до: {info.expires or 'бессрочно'}")
        if info.license_id:
            lines.append(f"Номер: {info.license_id}")
    if status.days_left is not None:
        lines.append(f"Осталось дней: {status.days_left}")
    if status.state == "trial":
        lines.append(
            "После пробного периода сбор и дайджест продолжат работать, "
            "а глубокий разбор потребует ключ."
        )
    elif status.state in {"expired", "trial_expired", "machine_mismatch", "invalid"}:
        lines.append(
            "Сбор и дайджест работают. Для глубокого разбора установите ключ: "
            "run.py --license-install license.key"
        )
    return "\n".join(lines)
