from __future__ import annotations

import pytest

from tools.install_llama import select_assets


RELEASE = {
    "tag_name": "b13023",
    "assets": [
        {"name": "llama-b13023-bin-win-cpu-x64.zip", "browser_download_url": "cpu"},
        {
            "name": "llama-b13023-bin-win-vulkan-x64.zip",
            "browser_download_url": "vulkan",
        },
        {
            "name": "llama-b13023-bin-win-cuda-12.4-x64.zip",
            "browser_download_url": "cuda-llama",
        },
        {
            "name": "cudart-llama-bin-win-cuda-12.4-x64.zip",
            "browser_download_url": "cuda-runtime",
        },
        {
            "name": "llama-b13023-bin-win-cpu-arm64.zip",
            "browser_download_url": "cpu-arm",
        },
    ],
}


def test_select_cpu_asset():
    assets = select_assets(RELEASE, "cpu", "x64")

    assert [asset["browser_download_url"] for asset in assets] == ["cpu"]


def test_select_vulkan_asset():
    assets = select_assets(RELEASE, "vulkan", "x64")

    assert [asset["browser_download_url"] for asset in assets] == ["vulkan"]


def test_cuda_includes_runtime_dlls():
    assets = select_assets(RELEASE, "cuda12", "x64")

    assert [asset["browser_download_url"] for asset in assets] == [
        "cuda-llama",
        "cuda-runtime",
    ]


def test_select_arm64_asset():
    assets = select_assets(RELEASE, "cpu", "arm64")

    assert [asset["browser_download_url"] for asset in assets] == ["cpu-arm"]


def test_missing_build_is_reported():
    with pytest.raises(SystemExit):
        select_assets(RELEASE, "cuda13", "x64")
