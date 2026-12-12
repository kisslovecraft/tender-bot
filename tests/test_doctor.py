from __future__ import annotations

import zipfile
from dataclasses import replace

from tender_bot.doctor import build_report, mask_secrets, write_bundle


def test_mask_secrets_hides_values_but_keeps_names():
    text = (
        "TELEGRAM_BOT_TOKEN=123:super-secret\n"
        "SERPER_API_KEY=also-secret\n"
        "TELEGRAM_CHAT_ID=-100123\n"
        "# KEY=comment stays\n"
        "DEEP_AI_URL=http://127.0.0.1:8081\n"
    )

    masked = mask_secrets(text)

    assert "TELEGRAM_BOT_TOKEN=***" in masked
    assert "SERPER_API_KEY=***" in masked
    assert "TELEGRAM_CHAT_ID=***" in masked
    assert "super-secret" not in masked
    assert "also-secret" not in masked
    assert "# KEY=comment stays" in masked
    assert "DEEP_AI_URL=http://127.0.0.1:8081" in masked


def test_report_warns_about_weak_machine(config, monkeypatch):
    monkeypatch.setattr("tender_bot.doctor.total_ram_gb", lambda: 8.0)
    monkeypatch.setattr("tender_bot.doctor.gpu_info", lambda: ("", 0.0))
    monkeypatch.setattr("tender_bot.doctor._task_status", lambda name: "Ready")

    report = build_report(config)
    text = report.text()

    assert "TenderBot" in text
    assert "Лицензия" in text
    assert any("RAM" in problem for problem in report.problems)
    assert any("GGUF" in problem for problem in report.problems)


def test_cloud_report_does_not_require_local_models(config, monkeypatch):
    monkeypatch.setattr("tender_bot.doctor.total_ram_gb", lambda: 8.0)
    monkeypatch.setattr("tender_bot.doctor.gpu_info", lambda: ("", 0.0))
    monkeypatch.setattr("tender_bot.doctor._task_status", lambda name: "Ready")
    cloud = replace(
        config,
        model_mode="cloud",
        deep_autostart=False,
        llamacpp_autostart=False,
        deep_ai_url="https://cloud.example",
    )

    report = build_report(cloud)
    text = report.text()

    assert "Модель: облако" in text
    assert "https://cloud.example" in text
    assert not any("GGUF" in problem for problem in report.problems)


def test_bundle_redacts_config_and_includes_logs(config):
    (config.root / "config.env").write_text(
        "TELEGRAM_BOT_TOKEN=super-secret\nDEEP_AI_URL=http://127.0.0.1:8081\n",
        encoding="utf-8",
    )
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    (config.logs_dir / "tender_bot.log").write_text(
        "2026-12-06 INFO старт\n2026-12-06 INFO конец\n", encoding="utf-8"
    )

    path = write_bundle(config, config.root / "reports")

    assert path.exists()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        blob = "".join(
            archive.read(name).decode("utf-8", "replace") for name in names
        )
    assert "report.txt" in names
    assert "versions.json" in names
    assert "logs/tender_bot.log" in names
    assert "super-secret" not in blob
    assert "config.redacted.env" in names
