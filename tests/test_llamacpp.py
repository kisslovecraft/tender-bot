from __future__ import annotations

from dataclasses import replace

import pytest

from tender_bot.ai.llamacpp import (
    LlamaCppClient,
    LlamaCppError,
    LlamaCppLifecycle,
    _model_matches,
)
from tender_bot.ai.local import wait_for_llm


def _llamacpp_config(config, tmp_path, **overrides):
    model = tmp_path / "gemma-4-E4B-it-Q4_0.gguf"
    model.write_bytes(b"fake")
    base = replace(
        config,
        ai_backend="llamacpp",
        llamacpp_model_path=str(model),
        llamacpp_executable="llama-server",
        llamacpp_wait_seconds=0.0,
        llamacpp_wait_interval=1.0,
        llamacpp_gpu_layers=99,
        llamacpp_reasoning="off",
        llamacpp_backend_path="",
    )
    return replace(base, **overrides), model


@pytest.mark.parametrize(
    ("available", "requested", "expected"),
    [
        (r"C:\models\a.gguf", r"C:\models\a.gguf", True),
        (r"C:\models\a.gguf", r"c:\MODELS\A.GGUF", True),
        (r"C:\models\a.gguf", r"C:\models\b.gguf", False),
        (r"C:\models\a.gguf", "", True),
    ],
)
def test_model_matches(available, requested, expected):
    assert _model_matches(available, requested) is expected


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self._data = data or {}
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(self.text)

    def json(self):
        return self._data


def test_client_chat_json_parses_content_and_disables_thinking(config, tmp_path):
    llamacpp_config, _ = _llamacpp_config(config, tmp_path)
    client = LlamaCppClient(llamacpp_config)
    captured = {}

    def fake_post(url, json=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        return FakeResponse(
            data={
                "choices": [
                    {
                        "message": {
                            "content": '{"score": 7, "relevant": true, '
                            '"category": "ЖД", "reason": "ок", "signals": []}'
                        }
                    }
                ]
            }
        )

    client.session.post = fake_post
    result = client.chat_json("system", "user")

    assert result["score"] == 7
    assert captured["url"].endswith("/v1/chat/completions")
    assert captured["json"]["response_format"]["type"] == "json_schema"
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["json"]["max_tokens"] == llamacpp_config.ai_num_predict


def test_client_reports_reasoning_only_response(config, tmp_path):
    llamacpp_config, _ = _llamacpp_config(config, tmp_path)
    client = LlamaCppClient(llamacpp_config)
    client.session.post = lambda *args, **kwargs: FakeResponse(
        data={
            "choices": [
                {
                    "message": {
                        "content": "",
                        "reasoning_content": "thinking...",
                    }
                }
            ]
        }
    )

    with pytest.raises(LlamaCppError, match="reasoning"):
        client.chat_json("system", "user")


def test_client_check_model_rejects_another_model(config, tmp_path):
    llamacpp_config, _ = _llamacpp_config(config, tmp_path)
    client = LlamaCppClient(llamacpp_config)
    client.list_models = lambda: [r"C:\models\other.gguf"]

    with pytest.raises(LlamaCppError, match="другую модель"):
        client.check_model()


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)

    def list_models(self):
        if not self.responses:
            raise LlamaCppError("connection refused")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FakeProcess:
    def __init__(self, pid: int = 4321, returncode: int | None = None):
        self.pid = pid
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.waits: list[float | None] = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


def test_lifecycle_command_contains_model_and_gpu_options(config, tmp_path, monkeypatch):
    llamacpp_config, model = _llamacpp_config(config, tmp_path)
    process = FakeProcess()
    commands = []
    monkeypatch.setattr(
        "tender_bot.ai.llamacpp.subprocess.Popen",
        lambda command, **kwargs: commands.append(command) or process,
    )
    lifecycle = LlamaCppLifecycle(llamacpp_config)

    assert lifecycle.ensure_running(FakeClient([LlamaCppError("down"), []])) is True

    command = commands[0]
    assert command[0] == "llama-server"
    assert command[command.index("-m") + 1] == str(model)
    assert command[command.index("-c") + 1] == str(llamacpp_config.ai_num_ctx)
    assert command[command.index("-ngl") + 1] == "99"
    assert "--reasoning" in command
    assert command[command.index("--reasoning") + 1] == "off"
    assert "--reasoning-budget" in command
    assert command[command.index("--reasoning-budget") + 1] == "0"

    lifecycle.stop()
    assert process.terminated is True


def test_lifecycle_sets_cuda_backend_env(config, tmp_path, monkeypatch):
    backend = tmp_path / "cuda" / "ggml-cuda.dll"
    backend.parent.mkdir()
    backend.write_bytes(b"dll")
    llamacpp_config, _ = _llamacpp_config(
        config, tmp_path, llamacpp_backend_path=str(backend)
    )
    environments = []
    monkeypatch.setattr(
        "tender_bot.ai.llamacpp.subprocess.Popen",
        lambda command, **kwargs: environments.append(kwargs["env"]) or FakeProcess(),
    )
    lifecycle = LlamaCppLifecycle(llamacpp_config)

    assert lifecycle.ensure_running(FakeClient([LlamaCppError("down"), []])) is True

    assert environments[0]["GGML_BACKEND_PATH"] == str(backend)
    assert str(backend.parent) in environments[0]["PATH"].split(";")
    lifecycle.stop()


def test_lifecycle_requires_model_path(config, tmp_path, monkeypatch):
    llamacpp_config, _ = _llamacpp_config(
        config, tmp_path, llamacpp_model_path=""
    )
    started = []
    monkeypatch.setattr(
        "tender_bot.ai.llamacpp.subprocess.Popen",
        lambda *args, **kwargs: started.append(True),
    )
    lifecycle = LlamaCppLifecycle(llamacpp_config)

    with pytest.raises(LlamaCppError, match="LLAMACPP_MODEL_PATH"):
        lifecycle.ensure_running(FakeClient([LlamaCppError("down")]))
    assert started == []


def test_lifecycle_does_not_start_when_autostart_disabled(config, tmp_path, monkeypatch):
    llamacpp_config, _ = _llamacpp_config(
        config, tmp_path, llamacpp_autostart=False
    )
    started = []
    monkeypatch.setattr(
        "tender_bot.ai.llamacpp.subprocess.Popen",
        lambda *args, **kwargs: started.append(True),
    )
    lifecycle = LlamaCppLifecycle(llamacpp_config)

    assert lifecycle.ensure_running(FakeClient([LlamaCppError("down")])) is False
    assert started == []


def test_lifecycle_reports_immediate_exit(config, tmp_path, monkeypatch):
    llamacpp_config, _ = _llamacpp_config(config, tmp_path)
    process = FakeProcess(returncode=1)
    monkeypatch.setattr(
        "tender_bot.ai.llamacpp.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    lifecycle = LlamaCppLifecycle(llamacpp_config)
    client = FakeClient(
        [LlamaCppError("down"), LlamaCppError("down"), LlamaCppError("down")]
    )

    with pytest.raises(LlamaCppError, match="завершился сразу"):
        lifecycle.ensure_running(client)

    assert lifecycle.owned_pid is None
    assert process.terminated is False


def test_lifecycle_stops_owned_server_on_start_timeout(config, tmp_path, monkeypatch):
    llamacpp_config, _ = _llamacpp_config(config, tmp_path)
    process = FakeProcess()
    monkeypatch.setattr(
        "tender_bot.ai.llamacpp.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    lifecycle = LlamaCppLifecycle(llamacpp_config)

    with pytest.raises(LlamaCppError, match="не ответил"):
        lifecycle.ensure_running(FakeClient([LlamaCppError("down")]))

    assert process.terminated is True
    assert lifecycle.owned_pid is None


def test_wait_for_llm_retries_until_available():
    class FlakyLLM:
        def __init__(self):
            self.calls = 0

        def check_model(self):
            self.calls += 1
            if self.calls <= 2:
                raise LlamaCppError("down")

    client = FlakyLLM()
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    wait_for_llm(
        client,
        timeout=10,
        interval=2,
        clock=lambda: now[0],
        sleep=sleep,
    )

    assert client.calls == 3
    assert sleeps == [2.0, 2.0]


def test_wait_for_llm_raises_after_timeout():
    class FlakyLLM:
        def __init__(self):
            self.calls = 0

        def check_model(self):
            self.calls += 1
            raise LlamaCppError("down")

    client = FlakyLLM()
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    with pytest.raises(LlamaCppError):
        wait_for_llm(
            client,
            timeout=3,
            interval=2,
            clock=lambda: now[0],
            sleep=sleep,
        )

    assert sleeps == [2.0, 1.0]

def test_client_shrinks_prompt_when_context_exceeded(config, tmp_path):
    llamacpp_config, _ = _llamacpp_config(config, tmp_path)
    client = LlamaCppClient(llamacpp_config)
    sizes = []

    def fake_post(url, json=None, timeout=None):
        sizes.append(len(json["messages"][1]["content"]))
        if len(sizes) == 1:
            return FakeResponse(
                status_code=400,
                text=(
                    '{"error":{"code":400,"message":"request (17240 tokens) '
                    'exceeds the available context size (16384 tokens)",'
                    '"n_prompt_tokens":17240,"n_ctx":16384}}'
                ),
                data={"error": {"n_prompt_tokens": 17240, "n_ctx": 16384}},
            )
        return FakeResponse(
            data={"choices": [{"message": {"content": '{"ok": true}'}}]}
        )

    client.session.post = fake_post
    result = client.chat_json("system", "документ сметы " * 4000)

    assert result == {"ok": True}
    assert len(sizes) == 2
    assert sizes[1] < sizes[0] * 0.9

def test_client_uses_api_key_and_model_name(config):
    client = LlamaCppClient(
        replace(
            config,
            llamacpp_api_key="secret",
            llamacpp_model_name="qwen-max",
        )
    )

    assert client.session.headers["Authorization"] == "Bearer secret"
    assert client._payload("system", "user")["model"] == "qwen-max"


def test_client_requires_configured_url(config):
    client = LlamaCppClient(replace(config, llamacpp_url=""))

    with pytest.raises(LlamaCppError, match="DEEP_AI_URL"):
        client.list_models()


def test_deep_llm_uses_cloud_key_and_model(config):
    from tender_bot.deep.llm import DeepLLM

    cfg = replace(
        config,
        deep_ai_url="https://cloud.example",
        deep_ai_key="cloud-key",
        deep_model_name="qwen-max",
        deep_model_hint="",
    )

    llm = DeepLLM(cfg)

    assert llm.client.session.headers["Authorization"] == "Bearer cloud-key"
    assert llm.client._payload("system", "user")["model"] == "qwen-max"
