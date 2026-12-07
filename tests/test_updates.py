from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tender_bot import updates
from tender_bot.updates import (
    ApplyResult,
    UpdateError,
    UpdateManifest,
    UpdateStatus,
    apply_update,
    auto_update,
    is_newer,
    rollback,
    sign_manifest,
    verify_manifest_document,
)
from tools.make_update import main as make_update_main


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


def _zip(path: Path, files: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(path: Path, version: str = "1.1.1") -> UpdateManifest:
    return UpdateManifest(version=version, url="", sha256=_sha(path))


def _config(root: Path) -> SimpleNamespace:
    return SimpleNamespace(root=root)


def test_version_comparison():
    assert is_newer("1.1.1", "1.1.0")
    assert is_newer("1.2", "1.1.9")
    assert is_newer("2.0.0", "1.99.99")
    assert not is_newer("1.1.0", "1.1.0")
    assert not is_newer("1.0.9", "1.1.0")


def test_manifest_signature_round_trip(tmp_path):
    private_pem, public_pem = _keys(tmp_path)
    document = sign_manifest(
        {
            "version": "1.1.1",
            "url": "tenderbot-1.1.1.zip",
            "sha256": "a" * 64,
            "notes": "test",
        },
        private_pem,
    )

    manifest = verify_manifest_document(document, public_pem)

    assert manifest.version == "1.1.1"
    assert manifest.sha256 == "a" * 64


def test_tampered_manifest_is_rejected(tmp_path):
    private_pem, public_pem = _keys(tmp_path)
    document = sign_manifest(
        {"version": "1.1.1", "url": "x.zip", "sha256": "a" * 64}, private_pem
    )
    document["payload"]["version"] = "9.9.9"

    with pytest.raises(UpdateError, match="подпись"):
        verify_manifest_document(document, public_pem)


def test_apply_update_keeps_config_and_data(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    (root / "run.py").write_text("old run", encoding="utf-8")
    (root / "tender_bot").mkdir()
    (root / "tender_bot" / "mod.py").write_text("old mod", encoding="utf-8")
    (root / "config.env").write_text("SECRET=1", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "client.json").write_text("client", encoding="utf-8")
    (root / "data").mkdir()
    (root / "data" / "db.sqlite3").write_text("db", encoding="utf-8")
    archive = _zip(
        tmp_path / "update.zip",
        {
            "run.py": "new run",
            "tender_bot/mod.py": "new mod",
            "config.env": "HACKED=1",
            "config/client.json": "hacked",
            "data/db.sqlite3": "hacked",
        },
    )

    result = apply_update(_config(root), archive, _manifest(archive))

    assert (root / "run.py").read_text(encoding="utf-8") == "new run"
    assert (root / "tender_bot" / "mod.py").read_text(encoding="utf-8") == "new mod"
    assert (root / "config.env").read_text(encoding="utf-8") == "SECRET=1"
    assert (root / "config" / "client.json").read_text(encoding="utf-8") == "client"
    assert (root / "data" / "db.sqlite3").read_text(encoding="utf-8") == "db"
    assert result.backup is not None and result.backup.exists()
    assert "run.py" in result.changed_files


def test_apply_rejects_path_traversal(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    archive = _zip(tmp_path / "evil.zip", {"../outside.txt": "evil"})

    with pytest.raises(UpdateError, match="недопустимый путь"):
        apply_update(_config(root), archive)

    assert not (tmp_path / "outside.txt").exists()


def test_failed_copy_rolls_back(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    (root / "run.py").write_text("old run", encoding="utf-8")
    # a file where the update needs a directory makes the copy fail
    (root / "tender_bot").write_text("not a directory", encoding="utf-8")
    archive = _zip(
        tmp_path / "update.zip",
        {"run.py": "new run", "tender_bot/mod.py": "new mod"},
    )

    with pytest.raises(UpdateError):
        apply_update(_config(root), archive, _manifest(archive))

    assert (root / "run.py").read_text(encoding="utf-8") == "old run"


def test_rollback_restores_previous_source(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    (root / "run.py").write_text("old run", encoding="utf-8")
    archive = _zip(tmp_path / "update.zip", {"run.py": "new run"})
    apply_update(_config(root), archive, _manifest(archive))
    assert (root / "run.py").read_text(encoding="utf-8") == "new run"

    used = rollback(_config(root))

    assert used.exists()
    assert (root / "run.py").read_text(encoding="utf-8") == "old run"


def _auto_config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        root=tmp_path,
        data_dir=tmp_path / "data",
        update_url="http://example.test/version.json",
        update_check_minutes=60,
    )


def test_auto_update_disabled_without_url(tmp_path):
    config = _auto_config(tmp_path)
    config.update_url = ""

    assert auto_update(config) == "disabled"


def test_auto_update_respects_cooldown(tmp_path):
    config = _auto_config(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps({"last_check": datetime.now().isoformat()}),
        encoding="utf-8",
    )

    assert auto_update(config) == "cooldown"


def test_auto_update_applies_new_version(tmp_path, monkeypatch):
    config = _auto_config(tmp_path)
    manifest = UpdateManifest(version="1.2.1", url="x.zip", sha256="a" * 64)
    monkeypatch.setattr(
        updates,
        "check_for_update",
        lambda config, url=None: UpdateStatus(
            current="1.2.0", manifest=manifest, newer=True, message="new"
        ),
    )
    monkeypatch.setattr(
        updates.UpdateClient, "download", lambda self, manifest, target: target
    )
    monkeypatch.setattr(
        updates,
        "apply_update",
        lambda config, archive, manifest=None: ApplyResult(
            from_version="1.2.0", to_version="1.2.1"
        ),
    )

    assert auto_update(config) == "updated 1.2.0->1.2.1"
    state = json.loads(
        (tmp_path / "data" / "update_state.json").read_text(encoding="utf-8")
    )
    assert state["last_result"] == "updated 1.2.0->1.2.1"


def test_auto_update_swallows_errors(tmp_path, monkeypatch):
    config = _auto_config(tmp_path)

    def broken(config, url=None):
        raise UpdateError("hosting is down")

    monkeypatch.setattr(updates, "check_for_update", broken)

    assert auto_update(config).startswith("error: ")



def test_auto_update_skips_while_a_job_is_running(tmp_path):
    from tender_bot.lock import SingleInstanceLock

    config = _auto_config(tmp_path)
    (tmp_path / "data").mkdir()
    lock = SingleInstanceLock(tmp_path / "data" / "ai.lock")
    assert lock.acquire()
    try:
        assert auto_update(config) == "busy"
    finally:
        lock.release()

def test_make_update_builds_signed_manifest_without_secrets(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "run.py").write_text("print('hi')", encoding="utf-8")
    (root / "tender_bot").mkdir()
    (root / "tender_bot" / "mod.py").write_text("x = 1", encoding="utf-8")
    (root / "config.env").write_text("SECRET=1", encoding="utf-8")
    (root / "license_private.pem").write_text("PRIVATE", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "client.json").write_text("client", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("def test(): pass", encoding="utf-8")
    private_pem, public_pem = _keys(tmp_path)
    key_path = tmp_path / "private.pem"
    key_path.write_bytes(private_pem)

    code = make_update_main(
        [
            "--version",
            "1.1.1",
            "--root",
            str(root),
            "--out-dir",
            "dist",
            "--private-key",
            str(key_path),
        ]
    )
    assert code == 0

    manifest_path = root / "dist" / "version.json"
    archive_path = root / "dist" / "tenderbot-1.1.1.zip"
    assert manifest_path.exists() and archive_path.exists()
    manifest = verify_manifest_document(
        json.loads(manifest_path.read_text(encoding="utf-8")), public_pem
    )
    assert manifest.version == "1.1.1"
    assert manifest.sha256 == _sha(archive_path)

    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
    assert "run.py" in names
    assert "tender_bot/mod.py" in names
    assert "config.env" not in names
    assert "license_private.pem" not in names
    assert "config/client.json" not in names
    assert not any(name.startswith("tests/") for name in names)
