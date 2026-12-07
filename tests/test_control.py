from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tender_bot import control
from tender_bot.updates import sign_manifest


def _keys(tmp_path: Path) -> tuple[bytes, bytes]:
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def _config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        root=tmp_path,
        data_dir=tmp_path / "data",
        control_url="",
        update_url="",
        license_path=tmp_path / "config" / "license.key",
    )


def _write_cache(
    config, document: dict, *, fetched_at: datetime | None = None
) -> None:
    data = config.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "control_state.json").write_text(
        json.dumps(
            {
                "fetched_at": (fetched_at or datetime.now()).isoformat(
                    timespec="seconds"
                ),
                "document": document,
            }
        ),
        encoding="utf-8",
    )


def test_control_signature_round_trip(tmp_path, monkeypatch):
    private_pem, public_pem = _keys(tmp_path)
    monkeypatch.setattr(control, "control_public_key", lambda: public_pem)
    document = sign_manifest(
        {
            "version": 1,
            "updated_at": "2026-12-07T00:00:00",
            "mode": "suspended",
            "message": "не оплачен счёт",
            "suspended_licenses": ["TB-1"],
            "suspended_machines": ["M1"],
            "grace_days": 14,
        },
        private_pem,
    )

    payload = control.verify_control(document)

    assert payload["mode"] == "suspended"
    assert payload["suspended_licenses"] == ["TB-1"]


def test_tampered_control_is_rejected(tmp_path, monkeypatch):
    private_pem, public_pem = _keys(tmp_path)
    monkeypatch.setattr(control, "control_public_key", lambda: public_pem)
    document = sign_manifest(
        {"version": 1, "mode": "active", "grace_days": 14}, private_pem
    )
    document["payload"]["mode"] = "suspended"

    with pytest.raises(control.ControlError):
        control.verify_control(document)


def test_control_url_is_derived_from_update_url(tmp_path):
    config = _config(tmp_path)
    config.update_url = "https://example.by/tenderbot/version.json"

    assert control.control_url(config) == "https://example.by/tenderbot/control.json"

    config.control_url = "https://other.by/control.json"
    assert control.control_url(config) == "https://other.by/control.json"


def test_suspended_machine_blocks_work(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "M1")
    private_pem, public_pem = _keys(tmp_path)
    monkeypatch.setattr(control, "control_public_key", lambda: public_pem)
    config = _config(tmp_path)
    _write_cache(
        config,
        sign_manifest(
            {
                "version": 1,
                "mode": "active",
                "message": "",
                "suspended_machines": ["M1"],
                "suspended_licenses": [],
                "grace_days": 14,
            },
            private_pem,
        ),
    )

    status = control.control_status(config)

    assert status.mode == "suspended"
    assert control.gate_action(config, "collect")[0] is True
    assert control.gate_action(config, "doctor")[0] is False


def test_read_only_blocks_ai_only(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "M1")
    private_pem, public_pem = _keys(tmp_path)
    monkeypatch.setattr(control, "control_public_key", lambda: public_pem)
    config = _config(tmp_path)
    _write_cache(
        config,
        sign_manifest(
            {"version": 1, "mode": "read_only", "grace_days": 14}, private_pem
        ),
    )

    assert control.gate_action(config, "review")[0] is True
    assert control.gate_action(config, "collect")[0] is False


def test_stale_cache_fails_open(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERBOT_MACHINE_ID", "M1")
    private_pem, public_pem = _keys(tmp_path)
    monkeypatch.setattr(control, "control_public_key", lambda: public_pem)
    config = _config(tmp_path)
    _write_cache(
        config,
        sign_manifest(
            {"version": 1, "mode": "suspended", "grace_days": 14}, private_pem
        ),
        fetched_at=datetime.now() - timedelta(days=30),
    )

    assert control.control_status(config).mode == "active"


def test_refresh_control_caches_verified_list(tmp_path, monkeypatch):
    private_pem, public_pem = _keys(tmp_path)
    monkeypatch.setattr(control, "control_public_key", lambda: public_pem)
    config = _config(tmp_path)
    config.control_url = "https://example.by/control.json"
    document = sign_manifest(
        {"version": 1, "mode": "suspended", "grace_days": 14}, private_pem
    )

    class _Response:
        status_code = 200

        def json(self):
            return document

    monkeypatch.setattr(control.requests, "get", lambda url, timeout=0: _Response())

    result = control.refresh_control(config)

    assert result.startswith("ok: suspended")
    assert (tmp_path / "data" / "control_state.json").exists()
    assert control.control_status(config).mode == "suspended"
