from __future__ import annotations

from pathlib import Path

from tools import enable_local_model as addon


def _config(root: Path, text: str) -> Path:
    path = root / "config.env"
    path.write_text(text, encoding="utf-8")
    return path


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake")


def test_enable_fills_paths_and_switches_mode(tmp_path):
    config_path = _config(
        tmp_path,
        "# cloud settings\nMODEL_MODE=cloud\nDEEP_AI_URL=https://cloud.example\n"
        "DEEP_AI_KEY=secret\nLLAMACPP_AUTOSTART=false\n",
    )
    gemma = tmp_path / "data" / "models" / "gemma" / "gemma-4-E4B-it-Q4_0.gguf"
    qwen = tmp_path / "data" / "models" / "qwen" / "Qwen3.6-35B-A3B-IQ4_XS.gguf"
    server = tmp_path / "bin" / "llama" / "llama-server.exe"
    for path in (gemma, qwen, server):
        _touch(path)

    assert addon.enable(tmp_path) == 0

    values = addon._read_env(config_path)
    assert values["MODEL_MODE"] == "local"
    assert values["LLAMACPP_AUTOSTART"] == "true"
    assert values["DEEP_AUTOSTART"] == "true"
    assert values["LLAMACPP_MODEL_PATH"] == str(gemma)
    assert values["DEEP_LLAMA_EXECUTABLE"] == str(server)
    assert values["DEEP_LLAMA_ARGS"].startswith("-m ")
    assert qwen.relative_to(tmp_path).as_posix() in values["DEEP_LLAMA_ARGS"]
    assert values["DEEP_AI_URL"] == "http://127.0.0.1:8081"
    text = config_path.read_text(encoding="utf-8")
    assert "# cloud settings" in text
    assert "DEEP_AI_KEY=secret" in text


def test_disable_returns_to_cloud_and_clears_local_urls(tmp_path):
    config_path = _config(
        tmp_path,
        "MODEL_MODE=local\nDEEP_AI_URL=http://127.0.0.1:8081\n"
        "LLAMACPP_URL=http://127.0.0.1:8080\n"
        "DEEP_AUTOSTART=true\nLLAMACPP_AUTOSTART=true\n",
    )

    assert addon.disable(tmp_path) == 0

    values = addon._read_env(config_path)
    assert values["MODEL_MODE"] == "cloud"
    assert values["DEEP_AUTOSTART"] == "false"
    assert values["LLAMACPP_AUTOSTART"] == "false"
    assert values["DEEP_AI_URL"] == ""
    assert values["LLAMACPP_URL"] == ""


def test_disable_keeps_a_cloud_endpoint(tmp_path):
    config_path = _config(
        tmp_path,
        "MODEL_MODE=local\nDEEP_AI_URL=https://cloud.example\n",
    )

    assert addon.disable(tmp_path) == 0

    values = addon._read_env(config_path)
    assert values["DEEP_AI_URL"] == "https://cloud.example"


def test_write_env_replaces_duplicates_and_appends_missing(tmp_path):
    config_path = _config(tmp_path, "A=1\nA=2\n# keep\n")

    addon._write_env(config_path, {"A": "3", "B": "4"})

    text = config_path.read_text(encoding="utf-8")
    assert text.count("A=3") == 2
    assert "B=4" in text
    assert "# keep" in text
