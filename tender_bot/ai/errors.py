from __future__ import annotations


class LocalAIError(RuntimeError):
    """Base error for a local LLM backend (llama.cpp or Ollama)."""
