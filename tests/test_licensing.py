from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tender_bot import licensing
from tender_bot.licensing import (
    LicenseError,
    LicenseInfo,
    feature_allowed,
    install_license,
    license_status,
    machine_id,
    sign_license,
    verify_license,
)


def _keys(tmp_path: Path) -> tuple[bytes, Path]:
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_path = tmp_path / "public.pem"
    public_path.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return private_pem, public_path


def _config(tmp_path: Path, mode: str = "enforce") -> SimpleNamespace:
    return SimpleNamespace(
        root=tmp_path,
        data_dir=tmp_path / "data",
        license_mode=mode,
        license_path=tmp_path / "config" / "license.key",
    )


def _info(**overrides) -> LicenseInfo:
    values = {
        "company": "ООО Тест",
        "machine": "MACHINE1",
        "issued": "2026-12-07",
        "expires": "2099-12-07",
        "edition": "standard",
        "license_id": "TB-2026-TEST",
    }
    values.update(overrides)
    return LicenseInfo(**values)


def test_sign_and_verify_round_trip(tmp_path):
    private_pem, public_path = _keys(tmp_path)
    info = _info()

    token = sign_license(info, private_pem)

    assert verify_license(token, public_path.read_bytes()) == info


def test_tampered_token_is_rejected(tmp_path):
    private_pem, public_path = _keys(tmp_path)
    token = sign_license(_info(), private_pem)
    prefix, payload, signature = token.split(".")
    tampered = f"{prefix}.{payload[:-2]}AA.{signature}"

    with pytest.raises(LicenseError):
        verify_license(tampered, public_path.read_bytes())


def test_foreign_key_is_rejected(tmp_path):
    private_pem, _ = _keys(tmp_path)
    # a second, independent pair
    other = Ed25519PrivateKey.generate()
    other_public_path = tmp_path / "other.pem"
    other_public_path.write_bytes(
        other.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    token = sign_license(_info(), private_pem)

    with pytest.raises(LicenseError):
        verify_license(token, other_public_path.read_bytes())


def test_expired_license_reports_days_left():
    info = _info(expires="2000-01-01")

    assert info.expired is True
    assert info.days_left is not None and info.days_left < 0


def test_machine_id_can_be_overridden(monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "abc123")

    assert machine_id() == "ABC123"


def test_trial_starts_and_expires(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "MACHINE1")
    trial_file = tmp_path / "trial.json"
    monkeypatch.setenv("TENDERBOT_TRIAL_FILE", str(trial_file))
    _, public_path = _keys(tmp_path)
    monkeypatch.setattr(licensing, "PUBLIC_KEY_PATH", public_path)
    config = _config(tmp_path)

    status = license_status(config)
    assert status.state == "trial"
    assert status.days_left == licensing.TRIAL_DAYS
    assert trial_file.exists()

    data = json.loads(trial_file.read_text(encoding="utf-8"))
    data["started_at"] = (
        datetime.now() - timedelta(days=licensing.TRIAL_DAYS + 3)
    ).isoformat(timespec="seconds")
    trial_file.write_text(json.dumps(data), encoding="utf-8")

    status = license_status(config)
    assert status.state == "trial_expired"
    allowed, message = feature_allowed(config)
    assert allowed is False
    assert "--license-install" in message


def test_license_status_licensed_and_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "MACHINE1")
    monkeypatch.setenv("TENDERBOT_TRIAL_FILE", str(tmp_path / "trial.json"))
    private_pem, public_path = _keys(tmp_path)
    monkeypatch.setattr(licensing, "PUBLIC_KEY_PATH", public_path)
    config = _config(tmp_path)
    config.license_path.parent.mkdir(parents=True)
    config.license_path.write_text(
        sign_license(_info(), private_pem), encoding="utf-8"
    )

    status = license_status(config)
    assert status.state == "licensed"
    assert feature_allowed(config)[0] is True

    config.license_path.write_text(
        sign_license(_info(machine="OTHER9"), private_pem), encoding="utf-8"
    )
    assert license_status(config).state == "machine_mismatch"


def test_mode_off_skips_everything(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "MACHINE1")
    monkeypatch.setenv("TENDERBOT_TRIAL_FILE", str(tmp_path / "trial.json"))

    status = license_status(_config(tmp_path, "off"))

    assert status.state == "off"
    assert status.deep_allowed is True


def test_install_license_writes_key_and_rejects_other_machine(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "MACHINE1")
    monkeypatch.setenv("TENDERBOT_TRIAL_FILE", str(tmp_path / "trial.json"))
    private_pem, public_path = _keys(tmp_path)
    monkeypatch.setattr(licensing, "PUBLIC_KEY_PATH", public_path)
    config = _config(tmp_path)
    source = tmp_path / "incoming.key"
    source.write_text(sign_license(_info(), private_pem), encoding="utf-8")

    info = install_license(config, source)

    assert info.company == "ООО Тест"
    assert config.license_path.exists()

    source.write_text(
        sign_license(_info(machine="OTHER9"), private_pem), encoding="utf-8"
    )
    with pytest.raises(LicenseError, match="OTHER9"):
        install_license(config, source)


def test_install_rejects_expired_license(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "MACHINE1")
    private_pem, public_path = _keys(tmp_path)
    monkeypatch.setattr(licensing, "PUBLIC_KEY_PATH", public_path)
    config = _config(tmp_path)
    source = tmp_path / "old.key"
    source.write_text(
        sign_license(_info(expires="2000-01-01"), private_pem), encoding="utf-8"
    )

    with pytest.raises(LicenseError, match="истёк"):
        install_license(config, source)


def test_shipped_public_key_is_valid():
    key = licensing.load_public_key()

    assert key is not None
