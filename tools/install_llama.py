"""Install llama.cpp Windows binaries for the local models.

The bot needs ``llama-server.exe`` before it can run Gemma/Qwen. This script
downloads the official Windows build from the latest llama.cpp release,
chooses CPU / Vulkan / CUDA automatically and can point ``config.env`` at the
result. It does not download models; ``install_models.bat`` does that.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import requests

API_URL = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"
USER_AGENT = "tender-bot-installer"


def _get_json(url: str):
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
    response.raise_for_status()
    return response.json()


def latest_release() -> dict:
    """The newest release that actually ships Windows zip assets."""
    releases = _get_json(API_URL)
    for release in releases:
        assets = release.get("assets") or []
        if any(asset.get("name", "").endswith(".zip") for asset in assets):
            return release
    raise SystemExit("Не нашёл релиз llama.cpp с Windows-сборками.")


def _arch() -> str:
    machine = platform.machine().lower()
    return "arm64" if machine in {"arm64", "aarch64"} else "x64"


def _gpu_names() -> str:
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_VideoController).Name",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001 - detection is best effort
        return ""
    return (result.stdout or "").lower()


def detect_backend(explicit: str = "auto") -> str:
    if explicit and explicit != "auto":
        return explicit
    names = _gpu_names()
    if "nvidia" in names:
        return "cuda12"
    if "amd" in names or "radeon" in names or "intel" in names:
        return "vulkan"
    return "cpu"


def select_assets(
    release: dict, backend: str, arch: str = "x64"
) -> list[dict]:
    """Pick the llama.cpp zip plus the CUDA runtime zip when needed."""
    tag = release.get("tag_name", "")
    assets = release.get("assets") or []
    by_name = {asset["name"]: asset for asset in assets}
    suffix = {
        "cpu": f"llama-{tag}-bin-win-cpu-{arch}.zip",
        "vulkan": f"llama-{tag}-bin-win-vulkan-{arch}.zip",
        "cuda12": f"llama-{tag}-bin-win-cuda-12.4-{arch}.zip",
        "cuda13": f"llama-{tag}-bin-win-cuda-13.5-{arch}.zip",
    }.get(backend)
    if not suffix or suffix not in by_name:
        raise SystemExit(
            f"В релизе {tag} нет сборки {backend}/{arch}. "
            f"Доступны: {', '.join(sorted(by_name))}"
        )
    chosen = [by_name[suffix]]
    if backend in {"cuda12", "cuda13"}:
        cuda = {
            "cuda12": f"cudart-llama-bin-win-cuda-12.4-{arch}.zip",
            "cuda13": f"cudart-llama-bin-win-cuda-13.5-{arch}.zip",
        }[backend]
        if cuda in by_name:
            chosen.append(by_name[cuda])
    return chosen


def _download(url: str, target: Path) -> None:
    print(f"Скачиваю {url}")
    with requests.get(
        url, headers={"User-Agent": USER_AGENT}, stream=True, timeout=120
    ) as response:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with target.open("wb") as handle:
            for chunk in response.iter_content(1024 * 1024):
                if not chunk:
                    continue
                handle.write(chunk)
                done += len(chunk)
                if total:
                    percent = done * 100 // total
                    print(f"\r  {percent:3d}%  {done / 1_048_576:.1f} МБ", end="")
    print()


def _extract(archive: Path, dest: Path) -> None:
    print(f"Распаковываю {archive.name}")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(dest)


def _find_server(dest: Path) -> Path | None:
    for candidate in dest.rglob("llama-server.exe"):
        return candidate
    return None


def copy_msvc_runtime(dest: Path) -> bool:
    """Put the MSVC runtime next to llama-server.exe when Windows has it.

    The official llama.cpp build links against the Visual C++ runtime. A fresh
    Windows may not have ``msvcp140.dll``; the installer script offers to
    install the redistributable, and this copy makes the binaries independent
    of PATH once it is present.
    """
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    copied = False
    for name in (
        "msvcp140.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "concrt140.dll",
    ):
        source = system32 / name
        if source.exists():
            shutil.copy2(source, dest / name)
            copied = True
    return copied


def _update_env(server: Path) -> None:
    env_path = Path("config.env")
    if not env_path.exists():
        print("config.env не найден — пропишите LLAMACPP_EXECUTABLE вручную.")
        return
    lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    values = {
        "LLAMACPP_EXECUTABLE": str(server.resolve()),
        "DEEP_LLAMA_EXECUTABLE": str(server.resolve()),
    }
    seen: set[str] = set()
    output: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in values:
            output.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            output.append(line)
    for key, value in values.items():
        if key not in seen:
            output.append(f"{key}={value}")
    env_path.write_text("\n".join(output) + "\n", encoding="utf-8")
    print(f"config.env обновлён: {server}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Установить llama.cpp для TenderBot")
    parser.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "cpu", "vulkan", "cuda12", "cuda13"],
    )
    parser.add_argument("--dest", default="bin/llama")
    parser.add_argument("--write-config", action="store_true")
    args = parser.parse_args(argv)

    backend = detect_backend(args.backend)
    arch = _arch()
    print(f"Сборка: {backend}, архитектура: {arch}")
    release = latest_release()
    print(f"Релиз llama.cpp: {release.get('tag_name')}")
    assets = select_assets(release, backend, arch)
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="llama_install_") as temp:
        for asset in assets:
            archive = Path(temp) / asset["name"]
            _download(asset["browser_download_url"], archive)
            _extract(archive, dest)

    server = _find_server(dest)
    if server is None:
        raise SystemExit("llama-server.exe не найден после распаковки.")
    runtime_copied = copy_msvc_runtime(server.parent)
    if not runtime_copied:
        print(
            "Внимание: не найден msvcp140.dll. Установите Microsoft Visual C++ "
            "2015-2022 Redistributable (x64), иначе llama-server не запустится."
        )
    print()
    print(f"llama-server: {server}")
    if args.write_config:
        _update_env(server)
    else:
        print("Пропишите в config.env:")
        print(f"  LLAMACPP_EXECUTABLE={server}")
        print(f"  DEEP_LLAMA_EXECUTABLE={server}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
