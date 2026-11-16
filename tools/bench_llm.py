#!/usr/bin/env python3
"""Benchmark local LLMs on the tender goldset.

The harness sends the *same* prompts the production bot sends
(``build_system_prompt`` + ``build_user_prompt``), asks for the same JSON
schema, then applies the production ``normalize_analysis`` and
``apply_guardrails``.  It measures both quality and generation speed, so a
model can be chosen by evidence instead of by running it in production for a
week.

Examples
--------
Benchmark a llama.cpp server on the default port::

    python tools/bench_llm.py --backend llamacpp --label gemma-4-e4b-q4_0

Benchmark an Ollama model::

    python tools/bench_llm.py --backend ollama --model qwen2.5:7b

Compare saved runs::

    python tools/bench_llm.py --compare reports/bench_*.json

Goldset cases use tenders already stored in SQLite.  Status and expiry are
ignored by default (the goldset is labelled by relevance, not by today's
date); the negative-keyword prefilter is still applied, exactly as in
``tools/eval_goldset.py``.
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import logging
import math
import statistics
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests

from tender_bot.ai.analyzer import (
    GUARDRAILS_VERSION,
    apply_guardrails,
    normalize_analysis,
    prefilter,
)
from tender_bot.ai.ollama import parse_json_object
from tender_bot.ai.prompts import (
    OUTPUT_SCHEMA,
    build_system_prompt,
    build_user_prompt,
)
from tender_bot.config import Config
from tender_bot.db import Database
from tender_bot.models import Tender

log = logging.getLogger("bench_llm")

DEFAULT_GOLDSET = ROOT / "tools" / "llm_goldset.json"
DEFAULT_LLAMACPP_URL = "http://127.0.0.1:8080"
REPORT_DIR = ROOT / "reports"


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class BackendError(RuntimeError):
    pass


@dataclass
class LLMResponse:
    content: str
    prompt_tokens: int = 0
    gen_tokens: int = 0
    prompt_tps: float = 0.0
    gen_tps: float = 0.0
    total_ms: float = 0.0
    load_ms: float = 0.0
    wall_s: float = 0.0
    raw: dict[str, Any] | None = None


class Backend:
    name = "base"

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        timeout: float,
        max_tokens: int,
        num_ctx: int,
        temperature: float = 0.0,
        top_p: float = 0.9,
        seed: int | None = None,
        thinking: str = "off",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.num_ctx = num_ctx
        self.temperature = temperature
        self.top_p = top_p
        self.seed = seed
        self.thinking = thinking
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    def chat(self, system: str, user: str, max_tokens: int | None = None) -> LLMResponse:
        raise NotImplementedError

    def close(self) -> None:
        self.session.close()


class LlamaCppBackend(Backend):
    """llama.cpp ``llama-server`` OpenAI-compatible endpoint."""

    name = "llamacpp"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._strict = True

    def _payload(self, system: str, user: str, max_tokens: int, strict: bool) -> dict:
        payload: dict[str, Any] = {
            "model": self.model or "local",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": max_tokens,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "tender_analysis",
                    "schema": OUTPUT_SCHEMA,
                    "strict": strict,
                },
            },
        }
        if self.seed is not None:
            payload["seed"] = self.seed
        if self.thinking != "auto":
            payload["chat_template_kwargs"] = {
                "enable_thinking": self.thinking == "on"
            }
        return payload

    def chat(self, system: str, user: str, max_tokens: int | None = None) -> LLMResponse:
        budget = max_tokens or self.max_tokens
        url = self.base_url + "/v1/chat/completions"
        last_error: Exception | None = None
        for strict in ((True, False) if self._strict else (False,)):
            started = time.perf_counter()
            try:
                response = self.session.post(
                    url,
                    json=self._payload(system, user, budget, strict),
                    timeout=self.timeout,
                )
                if response.status_code == 400 and strict:
                    # Older llama.cpp builds reject ``strict`` or the whole
                    # ``json_schema`` wrapper.  Retry without strict before
                    # giving up.
                    last_error = BackendError(
                        f"HTTP 400: {response.text[:300]}"
                    )
                    continue
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as exc:
                detail = str(exc)
                response = getattr(exc, "response", None)
                if response is not None and response.text:
                    detail = f"{detail}: {response.text[:800]}"
                last_error = BackendError(detail)
                break
            wall = time.perf_counter() - started
            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise BackendError(f"неожиданный ответ llama.cpp: {data!r}") from exc

            timings = data.get("timings") or {}
            usage = data.get("usage") or {}
            prompt_tokens = int(
                timings.get("prompt_n") or usage.get("prompt_tokens") or 0
            )
            gen_tokens = int(
                timings.get("predicted_n") or usage.get("completion_tokens") or 0
            )
            prompt_tps = float(timings.get("prompt_per_second") or 0.0)
            gen_tps = float(timings.get("predicted_per_second") or 0.0)
            total_ms = float(timings.get("prompt_ms") or 0.0) + float(
                timings.get("predicted_ms") or 0.0
            )
            if not gen_tps and gen_tokens and wall > 0:
                gen_tps = gen_tokens / wall
            if not prompt_tps and prompt_tokens and wall > 0:
                prompt_tps = prompt_tokens / wall
            self._strict = strict
            return LLMResponse(
                content=str(content),
                prompt_tokens=prompt_tokens,
                gen_tokens=gen_tokens,
                prompt_tps=prompt_tps,
                gen_tps=gen_tps,
                total_ms=total_ms,
                wall_s=wall,
                raw=data,
            )
        raise BackendError(f"llama.cpp недоступен: {last_error}")


class OllamaBackend(Backend):
    """Ollama ``/api/chat`` endpoint."""

    name = "ollama"

    def __init__(self, *args: Any, keep_alive: str = "10m", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.keep_alive = keep_alive

    def chat(self, system: str, user: str, max_tokens: int | None = None) -> LLMResponse:
        options: dict[str, Any] = {
            "temperature": self.temperature,
            "top_p": self.top_p,
            "num_ctx": self.num_ctx,
            "num_predict": max_tokens or self.max_tokens,
        }
        if self.seed is not None:
            options["seed"] = self.seed
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": OUTPUT_SCHEMA,
            "keep_alive": self.keep_alive,
            "options": options,
        }
        if self.thinking != "auto":
            payload["think"] = self.thinking == "on"
        started = time.perf_counter()
        try:
            response = self.session.post(
                self.base_url + "/api/chat",
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as exc:
            raise BackendError(f"Ollama недоступна: {exc}") from exc
        wall = time.perf_counter() - started

        content = (data.get("message") or {}).get("content", "")
        prompt_tokens = int(data.get("prompt_eval_count") or 0)
        gen_tokens = int(data.get("eval_count") or 0)
        prompt_ns = float(data.get("prompt_eval_duration") or 0.0)
        eval_ns = float(data.get("eval_duration") or 0.0)
        total_ns = float(data.get("total_duration") or 0.0)
        load_ns = float(data.get("load_duration") or 0.0)
        prompt_tps = prompt_tokens / (prompt_ns / 1e9) if prompt_ns else 0.0
        gen_tps = gen_tokens / (eval_ns / 1e9) if eval_ns else 0.0
        if not gen_tps and gen_tokens and wall > 0:
            gen_tps = gen_tokens / wall
        return LLMResponse(
            content=str(content),
            prompt_tokens=prompt_tokens,
            gen_tokens=gen_tokens,
            prompt_tps=prompt_tps,
            gen_tps=gen_tps,
            total_ms=total_ns / 1e6,
            load_ms=load_ns / 1e6,
            wall_s=wall,
            raw=data,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def validate_schema(data: dict) -> tuple[bool, list[str]]:
    """Validate the fields the production normalizer relies on."""
    problems: list[str] = []
    if not isinstance(data, dict):
        return False, ["not an object"]
    score = data.get("score")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 10:
        problems.append("score")
    if not isinstance(data.get("relevant"), bool):
        problems.append("relevant")
    if not isinstance(data.get("category"), str):
        problems.append("category")
    if not isinstance(data.get("reason"), str):
        problems.append("reason")
    signals = data.get("signals")
    if not isinstance(signals, list) or not all(
        isinstance(item, str) for item in signals
    ):
        problems.append("signals")
    return not problems, problems


def extract_guardrail_notes(reason: str) -> str:
    marker = "[Автоограничение: "
    start = reason.find(marker)
    if start < 0:
        return ""
    end = reason.find("]", start)
    if end < 0:
        return reason[start + len(marker) :]
    return reason[start + len(marker) : end]


def safe_div(numerator: float, denominator: float) -> float:
    return numerator / denominator if denominator else 0.0


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * pct / 100.0
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[int(position)]
    return ordered[lower] * (upper - position) + ordered[upper] * (position - lower)


def speed_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {
            "count": 0,
            "mean": 0.0,
            "median": 0.0,
            "min": 0.0,
            "max": 0.0,
            "p90": 0.0,
        }
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 2),
        "median": round(statistics.median(values), 2),
        "min": round(min(values), 2),
        "max": round(max(values), 2),
        "p90": round(percentile(values, 90), 2),
    }


def quality_metrics(
    rows: list[dict[str, Any]], prefix: str, min_score: int = 6
) -> dict[str, Any]:
    """Score accuracy + relevance confusion for ``raw`` or ``prod`` fields.

    The production feed and reports use ``score >= AI_MIN_SCORE``; the
    model's ``relevant`` flag is informational and is not what the user sees.
    """
    if not rows:
        return {
            "n": 0,
            "in_range": 0,
            "in_range_rate": 0.0,
            "exact": 0,
            "exact_rate": 0.0,
            "mae": 0.0,
            "bias": 0.0,
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "tp": 0,
            "fp": 0,
            "tn": 0,
            "fn": 0,
            "critical_fp": 0,
            "critical_fp_ids": [],
            "false_positive_ids": [],
            "false_negative_ids": [],
        }

    score_key = f"{prefix}_score"
    in_range = 0
    exact = 0
    errors: list[float] = []
    bias: list[float] = []
    tp = fp = tn = fn = 0
    critical_fp_ids: list[str] = []
    false_positive_ids: list[str] = []
    false_negative_ids: list[str] = []

    for row in rows:
        score = int(row.get(score_key) or 0)
        target = int(row["target"])
        if row["min"] <= score <= row["max"]:
            in_range += 1
        if score == target:
            exact += 1
        errors.append(abs(score - target))
        bias.append(score - target)

        predicted = score >= min_score
        expected = bool(row["target_relevant"])
        if predicted and expected:
            tp += 1
        elif predicted and not expected:
            fp += 1
            false_positive_ids.append(row["id"])
            if target <= 3:
                critical_fp_ids.append(row["id"])
        elif not predicted and expected:
            fn += 1
            false_negative_ids.append(row["id"])
        else:
            tn += 1

    precision = safe_div(tp, tp + fp)
    recall = safe_div(tp, tp + fn)
    f1 = safe_div(2 * precision * recall, precision + recall)
    return {
        "n": len(rows),
        "in_range": in_range,
        "in_range_rate": round(safe_div(in_range, len(rows)), 4),
        "exact": exact,
        "exact_rate": round(safe_div(exact, len(rows)), 4),
        "mae": round(statistics.fmean(errors), 3),
        "bias": round(statistics.fmean(bias), 3),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "critical_fp": len(critical_fp_ids),
        "critical_fp_ids": critical_fp_ids,
        "false_positive_ids": false_positive_ids,
        "false_negative_ids": false_negative_ids,
    }


def group_metrics(rows: list[dict[str, Any]], min_score: int = 6) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(row["group"], []).append(row)
    result: dict[str, Any] = {}
    for name, items in sorted(groups.items()):
        metrics = quality_metrics(items, "prod", min_score)
        result[name] = {
            "n": len(items),
            "in_range": metrics["in_range"],
            "in_range_rate": metrics["in_range_rate"],
            "mae": metrics["mae"],
            "f1": metrics["f1"],
            "tp": metrics["tp"],
            "fp": metrics["fp"],
            "fn": metrics["fn"],
            "mean_score": round(
                statistics.fmean(int(item["prod_score"] or 0) for item in items), 2
            ),
            "mean_target": round(
                statistics.fmean(int(item["target"]) for item in items), 2
            ),
        }
    return result


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def load_goldset(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"в {path} нет непустого списка cases")
    for case in cases:
        for key in ("id", "source", "group", "target", "min", "max"):
            if key not in case:
                raise ValueError(f"в goldset отсутствует поле {key}: {case!r}")
    return cases


def resolve_backend(args: argparse.Namespace, config: Config) -> tuple[str, str]:
    """Return ``(backend, base_url)``."""
    if args.backend == "ollama":
        return "ollama", args.base_url or config.ollama_url
    if args.backend == "llamacpp":
        return "llamacpp", args.base_url or DEFAULT_LLAMACPP_URL

    # auto: prefer a live llama.cpp server, then Ollama.
    candidates = [args.base_url] if args.base_url else [DEFAULT_LLAMACPP_URL]
    for base_url in candidates:
        try:
            response = requests.get(base_url.rstrip("/") + "/health", timeout=3)
            if response.ok and response.json().get("status") == "ok":
                return "llamacpp", base_url
        except (requests.RequestException, ValueError):
            pass
        try:
            response = requests.get(base_url.rstrip("/") + "/api/tags", timeout=3)
            if response.ok:
                return "ollama", base_url
        except requests.RequestException:
            pass
    try:
        response = requests.get(config.ollama_url + "/api/tags", timeout=3)
        if response.ok:
            return "ollama", config.ollama_url
    except requests.RequestException:
        pass
    raise SystemExit(
        "Не найден ни llama.cpp на 127.0.0.1:8080, ни Ollama на "
        f"{config.ollama_url}. Запустите сервер или укажите --backend/--base-url."
    )


def make_backend(
    args: argparse.Namespace,
    config: Config,
    backend_name: str,
    base_url: str,
) -> Backend:
    common = dict(
        base_url=base_url,
        model=args.model or ("local" if backend_name == "llamacpp" else config.ollama_model),
        timeout=args.timeout,
        max_tokens=args.max_tokens,
        num_ctx=args.num_ctx,
        temperature=args.temperature,
        top_p=args.top_p,
        seed=args.seed,
        thinking=args.thinking,
    )
    if backend_name == "llamacpp":
        return LlamaCppBackend(**common)
    return OllamaBackend(**common, keep_alive=config.ai_keep_alive)


def find_tender(db: Database, source: str, external_id: str) -> Tender | None:
    tender = db.get_tender(source, external_id)
    if tender is not None:
        return tender
    row = db.conn.execute(
        "SELECT source FROM tenders WHERE external_id = ? LIMIT 1", (external_id,)
    ).fetchone()
    if row is None:
        return None
    return db.get_tender(row["source"], external_id)


def run_case(
    case: dict[str, Any],
    tender: Tender | None,
    backend: Backend,
    system_prompt: str,
    config: Config,
    args: argparse.Namespace,
) -> dict[str, Any]:
    target = int(case["target"])
    target_relevant = bool(case.get("relevant", target >= 6))
    row: dict[str, Any] = {
        "id": case["id"],
        "source": case["source"],
        "group": case["group"],
        "target": target,
        "min": int(case["min"]),
        "max": int(case["max"]),
        "target_relevant": target_relevant,
        "note": case.get("note", ""),
        "title": tender.title if tender else "",
        "status": "missing",
        "prefilter_reason": "",
        "error": "",
        "error_kind": "",
        "json_valid": None,
        "schema_valid": None,
        "schema_problems": [],
        "raw_score": 0,
        "raw_relevant": False,
        "raw_category": "",
        "raw_reason": "",
        "prod_score": 0,
        "prod_relevant": False,
        "prod_category": "",
        "prod_reason": "",
        "guardrail_changed": False,
        "guardrail_notes": "",
        "prompt_tokens": 0,
        "gen_tokens": 0,
        "prompt_tps": 0.0,
        "gen_tps": 0.0,
        "wall_s": 0.0,
        "server_total_ms": 0.0,
        "load_ms": 0.0,
        "response_chars": 0,
        "response_preview": "",
    }
    if tender is None:
        return row

    if args.prefilter:
        filtered, reason = prefilter(
            tender,
            config,
            check_status=False,
            check_expiry=False,
        )
        if filtered:
            row["status"] = "prefiltered"
            row["prefilter_reason"] = reason
            return row

    user_prompt = build_user_prompt(tender, include_detail=args.include_detail)
    started = time.perf_counter()
    try:
        response = backend.chat(system_prompt, user_prompt)
    except BackendError as exc:
        row["status"] = "http_error"
        row["error"] = str(exc)[:1000]
        row["error_kind"] = "http"
        row["wall_s"] = round(time.perf_counter() - started, 3)
        return row
    except Exception as exc:  # noqa: BLE001 - benchmark must record anything
        row["status"] = "http_error"
        row["error"] = f"{type(exc).__name__}: {exc}"[:1000]
        row["error_kind"] = "http"
        row["wall_s"] = round(time.perf_counter() - started, 3)
        return row

    row["prompt_tokens"] = response.prompt_tokens
    row["gen_tokens"] = response.gen_tokens
    row["prompt_tps"] = round(response.prompt_tps, 2)
    row["gen_tps"] = round(response.gen_tps, 2)
    row["wall_s"] = round(response.wall_s, 3)
    row["server_total_ms"] = round(response.total_ms, 2)
    row["load_ms"] = round(response.load_ms, 2)
    row["response_chars"] = len(response.content)
    row["response_preview"] = response.content[:1000]

    try:
        data = parse_json_object(response.content)
    except ValueError as exc:
        row["status"] = "json_error"
        row["error"] = str(exc)[:1000]
        row["error_kind"] = "json"
        row["json_valid"] = False
        row["schema_valid"] = False
        return row

    row["json_valid"] = True
    schema_valid, problems = validate_schema(data)
    row["schema_valid"] = schema_valid
    row["schema_problems"] = problems

    raw = normalize_analysis(data, args.label)
    prod = apply_guardrails(tender, raw)
    row.update(
        {
            "status": "ok",
            "raw_score": raw.score,
            "raw_relevant": raw.relevant,
            "raw_category": raw.category,
            "raw_reason": raw.reason,
            "prod_score": prod.score,
            "prod_relevant": prod.relevant,
            "prod_category": prod.category,
            "prod_reason": prod.reason,
            "guardrail_changed": (
                raw.score != prod.score or raw.relevant != prod.relevant
            ),
            "guardrail_notes": extract_guardrail_notes(prod.reason),
        }
    )
    return row


def summarize(rows: list[dict[str, Any]], min_score: int = 6) -> dict[str, Any]:
    attempted = [row for row in rows if row["status"] in {"ok", "json_error", "http_error"}]
    ok_rows = [row for row in rows if row["status"] == "ok"]
    non_missing = [row for row in rows if row["status"] != "missing"]
    errors = [row for row in attempted if row["status"] != "ok"]
    prefiltered = [row for row in rows if row["status"] == "prefiltered"]

    gen_tps = [float(row["gen_tps"]) for row in ok_rows if row["gen_tps"] > 0]
    prompt_tps = [float(row["prompt_tps"]) for row in ok_rows if row["prompt_tps"] > 0]
    wall = [float(row["wall_s"]) for row in attempted if row["wall_s"] > 0]
    gen_tokens = [int(row["gen_tokens"]) for row in ok_rows if row["gen_tokens"] > 0]
    prompt_tokens = [int(row["prompt_tokens"]) for row in ok_rows if row["prompt_tokens"] > 0]

    schema_valid = sum(1 for row in ok_rows if row["schema_valid"])
    changed = [row for row in ok_rows if row["guardrail_changed"]]
    capped = [row for row in ok_rows if row["guardrail_notes"]]

    quality = quality_metrics(ok_rows, "prod", min_score)
    raw_quality = quality_metrics(ok_rows, "raw", min_score)
    pipeline = quality_metrics(non_missing, "prod", min_score)
    pipeline_raw = quality_metrics(non_missing, "raw", min_score)

    return {
        "counts": {
            "total": len(rows),
            "missing": sum(1 for row in rows if row["status"] == "missing"),
            "prefiltered": len(prefiltered),
            "attempted": len(attempted),
            "ok": len(ok_rows),
            "errors": len(errors),
            "json_errors": sum(1 for row in rows if row["status"] == "json_error"),
            "http_errors": sum(1 for row in rows if row["status"] == "http_error"),
        },
        "reliability": {
            "json_valid_rate": round(safe_div(len(ok_rows), len(attempted)), 4),
            "schema_valid_rate": round(safe_div(schema_valid, len(attempted)), 4),
            "error_rate": round(safe_div(len(errors), len(attempted)), 4),
            "schema_valid_count": schema_valid,
        },
        "quality": quality,
        "raw_quality": raw_quality,
        "pipeline": pipeline,
        "pipeline_raw": pipeline_raw,
        "guardrails": {
            "changed": len(changed),
            "changed_rate": round(safe_div(len(changed), len(ok_rows)), 4),
            "capped": len(capped),
            "changed_ids": [row["id"] for row in changed],
        },
        "speed": {
            "gen_tps": speed_stats(gen_tps),
            "prompt_tps": speed_stats(prompt_tps),
            "wall_s": speed_stats(wall),
            "gen_tokens": speed_stats([float(value) for value in gen_tokens]),
            "prompt_tokens": speed_stats([float(value) for value in prompt_tokens]),
        },
        "groups": group_metrics(ok_rows, min_score),
        "prefiltered_ids": [row["id"] for row in prefiltered],
        "error_ids": [row["id"] for row in errors],
        "false_positive_ids": pipeline["false_positive_ids"],
        "false_negative_ids": pipeline["false_negative_ids"],
        "critical_fp_ids": pipeline["critical_fp_ids"],
    }


def print_case_line(index: int, total: int, row: dict[str, Any]) -> None:
    status = row["status"]
    if status == "ok":
        flag = ""
        if row["guardrail_changed"]:
            flag = " guardrail"
        if not row["schema_valid"]:
            flag += " schema!"
        print(
            f"[{index:>2}/{total}] {row['group']:<14} {row['id']:<14} "
            f"target={row['target']:>2} raw={row['raw_score']:>2} "
            f"prod={row['prod_score']:>2} rel={str(row['prod_relevant'])[0]} "
            f"{row['gen_tps']:>6.1f} tok/s {row['wall_s']:>6.1f}s{flag}"
        )
    elif status == "prefiltered":
        print(
            f"[{index:>2}/{total}] {row['group']:<14} {row['id']:<14} "
            f"prefiltered: {row['prefilter_reason']}"
        )
    elif status == "missing":
        print(f"[{index:>2}/{total}] {row['id']:<14} MISSING in DB")
    else:
        print(
            f"[{index:>2}/{total}] {row['group']:<14} {row['id']:<14} "
            f"{status}: {row['error'][:120]}"
        )


def print_summary(summary: dict[str, Any]) -> None:
    counts = summary["counts"]
    reliability = summary["reliability"]
    quality = summary["quality"]
    pipeline = summary["pipeline"]
    speed = summary["speed"]
    guardrails = summary["guardrails"]

    print()
    print("=" * 78)
    print(
        f"cases={counts['total']} ok={counts['ok']} errors={counts['errors']} "
        f"prefiltered={counts['prefiltered']} missing={counts['missing']}"
    )
    print(
        f"JSON valid: {reliability['json_valid_rate']:.1%}  "
        f"schema valid: {reliability['schema_valid_rate']:.1%}  "
        f"error rate: {reliability['error_rate']:.1%}"
    )
    print(
        f"AI quality: in-range {quality['in_range_rate']:.1%}  "
        f"MAE {quality['mae']:.2f}  bias {quality['bias']:+.2f}  "
        f"P {quality['precision']:.2f} R {quality['recall']:.2f} F1 {quality['f1']:.2f}  "
        f"critFP {quality['critical_fp']}"
    )
    print(
        f"Pipeline:  in-range {pipeline['in_range_rate']:.1%}  "
        f"MAE {pipeline['mae']:.2f}  "
        f"P {pipeline['precision']:.2f} R {pipeline['recall']:.2f} F1 {pipeline['f1']:.2f}  "
        f"critFP {pipeline['critical_fp']}"
    )
    print(
        f"Speed: gen {speed['gen_tps']['median']:.1f} tok/s "
        f"(mean {speed['gen_tps']['mean']:.1f}, min {speed['gen_tps']['min']:.1f}, "
        f"p90 {speed['gen_tps']['p90']:.1f})  "
        f"prompt {speed['prompt_tps']['median']:.1f} tok/s  "
        f"wall median {speed['wall_s']['median']:.1f}s "
        f"p90 {speed['wall_s']['p90']:.1f}s"
    )
    print(
        f"Guardrails: changed {guardrails['changed']} "
        f"({guardrails['changed_rate']:.1%}), notes {guardrails['capped']}"
    )
    if summary["critical_fp_ids"]:
        print("Critical false positives: " + ", ".join(summary["critical_fp_ids"]))
    if summary["false_negative_ids"]:
        print("False negatives: " + ", ".join(summary["false_negative_ids"]))
    if summary["error_ids"]:
        print("Errors: " + ", ".join(summary["error_ids"]))
    if summary["prefiltered_ids"]:
        print("Prefiltered: " + ", ".join(summary["prefiltered_ids"]))

    print()
    print("By group (AI quality):")
    print(f"{'group':<16} {'n':>3} {'range':>7} {'MAE':>5} {'F1':>5} {'mean':>5} {'target':>6}")
    for name, metrics in summary["groups"].items():
        print(
            f"{name:<16} {metrics['n']:>3} {metrics['in_range_rate']:>6.1%} "
            f"{metrics['mae']:>5.2f} {metrics['f1']:>5.2f} "
            f"{metrics['mean_score']:>5.2f} {metrics['mean_target']:>6.2f}"
        )
    print("=" * 78)


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = [
        "group",
        "id",
        "source",
        "target",
        "min",
        "max",
        "target_relevant",
        "status",
        "raw_score",
        "raw_relevant",
        "prod_score",
        "prod_relevant",
        "guardrail_changed",
        "guardrail_notes",
        "json_valid",
        "schema_valid",
        "prompt_tokens",
        "gen_tokens",
        "prompt_tps",
        "gen_tps",
        "wall_s",
        "error",
        "title",
        "raw_reason",
        "prod_reason",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, delimiter=";")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in columns})


def slugify(value: str) -> str:
    cleaned = "".join(
        char if char.isalnum() or char in {"-", "_", "."} else "_" for char in value
    )
    return cleaned.strip("_")[:80] or "model"


def run(args: argparse.Namespace) -> int:
    config = Config.load()
    goldset_path = Path(args.goldset)
    if not goldset_path.is_absolute():
        goldset_path = ROOT / goldset_path
    criteria_path = Path(args.criteria) if args.criteria else config.criteria_path
    if not criteria_path.is_absolute():
        criteria_path = ROOT / criteria_path
    db_path = Path(args.db) if args.db else config.db_path
    if not db_path.is_absolute():
        db_path = ROOT / db_path

    criteria = criteria_path.read_text(encoding="utf-8").strip()
    cases = load_goldset(goldset_path)
    if args.group:
        wanted = {item.strip() for item in args.group.split(",") if item.strip()}
        cases = [case for case in cases if case["group"] in wanted]
    if args.ids:
        wanted_ids = {item.strip() for item in args.ids.split(",") if item.strip()}
        cases = [case for case in cases if case["id"] in wanted_ids]
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        print("Нет кейсов после фильтрации.", file=sys.stderr)
        return 2

    backend_name, base_url = resolve_backend(args, config)
    if args.label:
        label = args.label
    elif args.model:
        label = Path(args.model).stem if backend_name == "llamacpp" else args.model
    elif backend_name == "llamacpp":
        label = "llamacpp"
    else:
        label = config.ollama_model
    args.label = label
    backend = make_backend(args, config, backend_name, base_url)
    system_prompt = build_system_prompt(criteria)

    print(f"Backend: {backend_name}  URL: {base_url}")
    print(f"Model: {backend.model}  Label: {label}")
    print(
        f"Criteria: {criteria_path} ({len(criteria)} chars)  "
        f"system prompt: {len(system_prompt)} chars"
    )
    print(
        f"Goldset: {goldset_path} ({len(cases)} cases)  "
        f"detail={args.include_detail}  prefilter={args.prefilter}  "
        f"max_tokens={args.max_tokens}  ctx={args.num_ctx}"
    )

    # Warm up the model / prompt cache so the first measured case is not
    # penalised by a cold start.  The response is not evaluated.
    if args.prefilter:
        config = replace(config, prefilter_enabled=True)

    rows: list[dict[str, Any]] = []
    started_at = datetime.now().isoformat(timespec="seconds")
    started = time.perf_counter()
    interrupted = False
    try:
        with Database(db_path) as db:
            if args.warmup > 0:
                for case in cases:
                    tender = find_tender(db, case["source"], case["id"])
                    if tender is None:
                        continue
                    if args.prefilter:
                        filtered, _ = prefilter(
                            tender,
                            config,
                            check_status=False,
                            check_expiry=False,
                        )
                        if filtered:
                            continue
                    print("Warmup...", end="", flush=True)
                    try:
                        backend.chat(
                            system_prompt,
                            build_user_prompt(
                                tender, include_detail=args.include_detail
                            ),
                            max_tokens=min(16, args.max_tokens),
                        )
                        print(" ok")
                    except Exception as exc:  # noqa: BLE001
                        print(f" failed: {exc}")
                    break

            for index, case in enumerate(cases, start=1):
                tender = find_tender(db, case["source"], case["id"])
                attempts = [
                    run_case(
                        case,
                        tender,
                        backend,
                        system_prompt,
                        config,
                        args,
                    )
                    for _ in range(max(1, args.repeats))
                ]
                chosen = next(
                    (row for row in attempts if row["status"] == "ok"),
                    attempts[0],
                )
                if len(attempts) > 1:
                    ok_attempts = [
                        row for row in attempts if row["status"] == "ok"
                    ]
                    if ok_attempts:
                        chosen["gen_tps"] = round(
                            statistics.median(
                                float(row["gen_tps"]) for row in ok_attempts
                            ),
                            2,
                        )
                        chosen["prompt_tps"] = round(
                            statistics.median(
                                float(row["prompt_tps"]) for row in ok_attempts
                            ),
                            2,
                        )
                        chosen["wall_s"] = round(
                            statistics.median(
                                float(row["wall_s"]) for row in ok_attempts
                            ),
                            3,
                        )
                        chosen["server_total_ms"] = round(
                            statistics.median(
                                float(row["server_total_ms"])
                                for row in ok_attempts
                            ),
                            2,
                        )
                        chosen["load_ms"] = round(
                            statistics.median(
                                float(row["load_ms"]) for row in ok_attempts
                            ),
                            2,
                        )
                        chosen["gen_tokens"] = int(
                            statistics.median(
                                int(row["gen_tokens"]) for row in ok_attempts
                            )
                        )
                        chosen["prompt_tokens"] = int(
                            statistics.median(
                                int(row["prompt_tokens"]) for row in ok_attempts
                            )
                        )
                rows.append(chosen)
                print_case_line(index, len(cases), chosen)
    except KeyboardInterrupt:
        interrupted = True
        print("\nПрервано пользователем, сохраняю частичный результат...")

    finished_at = datetime.now().isoformat(timespec="seconds")
    elapsed = time.perf_counter() - started
    summary = summarize(rows, config.ai_min_score)
    payload = {
        "meta": {
            "label": label,
            "backend": backend_name,
            "base_url": base_url,
            "model": backend.model,
            "criteria_path": str(criteria_path),
            "criteria_chars": len(criteria),
            "system_prompt_chars": len(system_prompt),
            "guardrails_version": GUARDRAILS_VERSION,
            "min_score": config.ai_min_score,
            "goldset": str(goldset_path),
            "db": str(db_path),
            "include_detail": args.include_detail,
            "prefilter": args.prefilter,
            "warmup": args.warmup,
            "repeats": args.repeats,
            "max_tokens": args.max_tokens,
            "num_ctx": args.num_ctx,
            "temperature": args.temperature,
            "top_p": args.top_p,
            "seed": args.seed,
            "thinking": args.thinking,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_s": round(elapsed, 2),
            "interrupted": interrupted,
        },
        "summary": summary,
        "cases": rows,
    }

    out_path = Path(args.out) if args.out else (
        REPORT_DIR
        / f"bench_{slugify(label)}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    write_json(out_path, payload)
    if not args.no_csv:
        csv_path = out_path.with_suffix(".csv")
        write_csv(csv_path, rows)
        print(f"CSV: {csv_path}")
    print_summary(summary)
    print(f"JSON: {out_path}")
    backend.close()
    return 0


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------


def compare(paths: Iterable[str]) -> int:
    runs = []
    expanded: list[Path] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_absolute():
            path = ROOT / path
        if any(char in str(path) for char in "*?["):
            matches = [Path(item) for item in glob.glob(str(path))]
            if not matches:
                print(f"Нет файлов по шаблону: {path}", file=sys.stderr)
                return 2
            expanded.extend(matches)
        else:
            expanded.append(path)
    for path in expanded:
        if not path.exists():
            print(f"Нет файла: {path}", file=sys.stderr)
            return 2
        runs.append(json.loads(path.read_text(encoding="utf-8")))
    if not runs:
        print("Нет файлов для сравнения.", file=sys.stderr)
        return 2

    def sort_key(run: dict[str, Any]) -> tuple:
        pipeline = run["summary"]["pipeline"]
        speed = run["summary"]["speed"]["gen_tps"]["median"]
        return (
            pipeline["in_range_rate"],
            pipeline["f1"],
            -pipeline["mae"],
            speed,
        )

    runs.sort(key=sort_key, reverse=True)
    headers = [
        "label",
        "backend",
        "n",
        "json%",
        "schema%",
        "range%",
        "MAE",
        "F1",
        "P",
        "R",
        "critFP",
        "guard",
        "gen/s",
        "wall",
    ]
    table: list[list[str]] = []
    for run in runs:
        meta = run["meta"]
        summary = run["summary"]
        pipeline = summary["pipeline"]
        speed = summary["speed"]
        table.append(
            [
                str(meta.get("label", "?"))[:28],
                str(meta.get("backend", "?"))[:10],
                str(summary["counts"]["ok"]),
                f"{summary['reliability']['json_valid_rate']:.0%}",
                f"{summary['reliability']['schema_valid_rate']:.0%}",
                f"{pipeline['in_range_rate']:.0%}",
                f"{pipeline['mae']:.2f}",
                f"{pipeline['f1']:.2f}",
                f"{pipeline['precision']:.2f}",
                f"{pipeline['recall']:.2f}",
                str(pipeline["critical_fp"]),
                str(summary["guardrails"]["changed"]),
                f"{speed['gen_tps']['median']:.1f}",
                f"{speed['wall_s']['median']:.1f}s",
            ]
        )

    widths = [
        max(len(headers[index]), *(len(row[index]) for row in table))
        for index in range(len(headers))
    ]
    line = "  ".join(
        header.ljust(widths[index]) for index, header in enumerate(headers)
    )
    print(line)
    print("-" * len(line))
    for row in table:
        print(
            "  ".join(
                value.ljust(widths[index]) for index, value in enumerate(row)
            )
        )

    best_quality = runs[0]
    best_speed = max(
        runs, key=lambda run: run["summary"]["speed"]["gen_tps"]["median"]
    )
    print()
    print(
        "Quality-first: "
        f"{best_quality['meta'].get('label')} "
        f"(pipeline in-range {best_quality['summary']['pipeline']['in_range_rate']:.0%}, "
        f"F1 {best_quality['summary']['pipeline']['f1']:.2f}, "
        f"MAE {best_quality['summary']['pipeline']['mae']:.2f})"
    )
    print(
        "Fastest: "
        f"{best_speed['meta'].get('label')} "
        f"({best_speed['summary']['speed']['gen_tps']['median']:.1f} tok/s)"
    )
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Сравнение локальных LLM на реальных тендерах: качество и скорость.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "llamacpp", "ollama"],
        default="auto",
        help="Тип сервера. auto сначала ищет llama.cpp на 8080, затем Ollama.",
    )
    parser.add_argument("--base-url", default="", help="URL сервера")
    parser.add_argument(
        "--model",
        default="",
        help="Имя модели для Ollama или путь/имя для llama.cpp",
    )
    parser.add_argument("--label", default="", help="Короткое имя прогона")
    parser.add_argument("--goldset", default=str(DEFAULT_GOLDSET))
    parser.add_argument("--criteria", default="", help="Файл критериев")
    parser.add_argument("--db", default="", help="SQLite база с тендерами")
    parser.add_argument("--out", default="", help="JSON-файл результата")
    parser.add_argument("--no-csv", action="store_true", help="Не писать CSV")
    parser.add_argument("--limit", type=int, default=0, help="Первые N кейсов")
    parser.add_argument("--group", default="", help="Фильтр групп через запятую")
    parser.add_argument("--ids", default="", help="Фильтр id через запятую")
    parser.add_argument(
        "--prefilter",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Применять отрицательные ключевые слова предфильтра",
    )
    parser.add_argument(
        "--include-detail",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Передавать лоты и документы в промпт",
    )
    parser.add_argument("--warmup", type=int, default=1, help="Прогрев перед замером")
    parser.add_argument("--repeats", type=int, default=1, help="Повторов на кейс")
    parser.add_argument("--max-tokens", type=int, default=0, help="0 = из config.env")
    parser.add_argument("--num-ctx", type=int, default=0, help="0 = из config.env")
    parser.add_argument("--timeout", type=float, default=0, help="0 = из config.env")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--top-p", type=float, default=0.9)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument(
        "--thinking",
        choices=["off", "on", "auto"],
        default="off",
        help="Отключать reasoning/thinking у моделей, которые его поддерживают",
    )
    parser.add_argument(
        "--compare",
        nargs="+",
        metavar="JSON",
        help="Сравнить сохранённые прогоны и выйти",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.compare:
        return compare(args.compare)

    config = Config.load()
    if not args.max_tokens:
        args.max_tokens = config.ai_num_predict
    if not args.num_ctx:
        args.num_ctx = config.ai_num_ctx
    if not args.timeout:
        args.timeout = config.ai_timeout
    if args.repeats < 1:
        parser.error("--repeats должен быть >= 1")
    if args.warmup < 0:
        parser.error("--warmup должен быть >= 0")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
