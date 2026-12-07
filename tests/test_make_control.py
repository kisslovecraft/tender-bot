from __future__ import annotations

import json
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tender_bot.control import verify_control
from tools.make_control import main


def _keys(tmp_path: Path) -> tuple[Path, bytes]:
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "private.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private, public


def test_make_control_signs_and_inspects(tmp_path: Path):
    private, public = _keys(tmp_path)
    out = tmp_path / "control.json"

    assert (
        main(
            [
                "--mode",
                "suspended",
                "--suspend-license",
                "TB-2026-ABC",
                "--suspend-machine",
                "M1",
                "--message",
                "не оплачен счёт",
                "--private-key",
                str(private),
                "--out",
                str(out),
            ]
        )
        == 0
    )

    document = json.loads(out.read_text(encoding="utf-8"))
    payload = verify_control(document, public)
    assert payload["mode"] == "suspended"
    assert payload["suspended_licenses"] == ["TB-2026-ABC"]
    assert payload["suspended_machines"] == ["M1"]
    # --inspect uses the shipped public key, so a foreign signature is rejected
    assert main(["--inspect", str(out)]) == 2
