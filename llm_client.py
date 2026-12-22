#!/usr/bin/env python3
"""Multi-provider LLM client with native web search support (OpenAI, Gemini, Anthropic)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SUPPORTED_PROVIDERS = ("openai", "gemini", "anthropic")

PROVIDER_API_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}

DEFAULT_MODELS = {
    "openai": "gpt-5.6-luna",
    "gemini": "gemini-2.5-pro",
    "anthropic": "claude-sonnet-4-6",
}


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request_headers = {"User-Agent": "cg-news-bot/2.0", **(headers or {})}
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    request = urllib.request.Request(
        url, data=body, headers=request_headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {detail}") from exc


def normalize_provider(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    aliases = {
        "gpt": "openai",
        "google": "gemini",
        "claude": "anthropic",
    }
    value = aliases.get(value, value)
    if value not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported LLM provider '{raw}'. Supported: {', '.join(SUPPORTED_PROVIDERS)}"
        )
    return value


def infer_provider(model: str, fallback: str = "openai") -> str:
    lower = model.strip().lower()
    if lower.startswith("gemini") or lower.startswith("models/gemini"):
        return "gemini"
    if lower.startswith("claude"):
        return "anthropic"
    if lower.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")):
        return "openai"
    return normalize_provider(fallback)


def parse_model_spec(spec: str, current_provider: str = "openai") -> tuple[str, str]:
    """Parse either 'provider/model' or 'model' and return (provider, model)."""
    cleaned = spec.strip()
    if "/" in cleaned:
        maybe_provider, maybe_model = cleaned.split("/", 1)
        if maybe_provider.strip().lower() in (*SUPPORTED_PROVIDERS, "gpt", "google", "claude"):
            return normalize_provider(maybe_provider), maybe_model.strip()
    provider = infer_provider(cleaned, fallback=current_provider)
    return provider, cleaned


def _supports_openai_reasoning(model: str) -> bool:
    lower = model.strip().lower()
    return lower.startswith(("gpt-5", "o1", "o3", "o4"))


def extract_openai_output_text(response: dict[str, Any]) -> str:
    if isinstance(response.get("output_text"), str) and response["output_text"].strip():
        return response["output_text"].strip()
    pieces: list[str] = []
    for item in response.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") == "output_text" and content.get("text"):
                pieces.append(content["text"])
    if not pieces:
        raise RuntimeError("OpenAI response did not contain output text")
    return "\n".join(pieces).strip()


def extract_gemini_output_text(response: dict[str, Any]) -> str:
    pieces: list[str] = []
    for candidate in response.get("candidates", []):
        content = candidate.get("content") or {}
        for part in content.get("parts", []):
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                pieces.append(text.strip())
        if pieces:
            break
    if not pieces:
        raise RuntimeError("Gemini response did not contain output text")
    return "\n".join(pieces).strip()


def extract_anthropic_output_text(response: dict[str, Any]) -> str:
    pieces: list[str] = []
    for block in response.get("content", []):
        if block.get("type") == "text" and block.get("text"):
            pieces.append(str(block["text"]).strip())
    if not pieces:
        raise RuntimeError("Anthropic response did not contain output text")
    return "\n".join(pieces).strip()


def generate_with_openai(
    prompt: str,
    *,
    api_key: str,
    model: str,
    reasoning_effort: str | None = "medium",
    timeout: int = 300,
) -> str:
    payload: dict[str, Any] = {
        "model": model,
        "tools": [{"type": "web_search"}],
        "input": prompt,
    }
    if reasoning_effort and _supports_openai_reasoning(model):
        payload["reasoning"] = {"effort": reasoning_effort}
    response = http_json(
        "https://api.openai.com/v1/responses",
        method="POST",
        headers={"Authorization": f"Bearer {api_key}"},
        payload=payload,
        timeout=timeout,
    )
    return extract_openai_output_text(response)


def generate_with_gemini(
    prompt: str,
    *,
    api_key: str,
    model: str,
    timeout: int = 300,
) -> str:
    model_id = model.removeprefix("models/").strip()
    encoded_model = urllib.parse.quote(model_id, safe="")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{encoded_model}:generateContent"
    payload: dict[str, Any] = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
    }
    response = http_json(
        url,
        method="POST",
        headers={"x-goog-api-key": api_key},
        payload=payload,
        timeout=timeout,
    )
    return extract_gemini_output_text(response)


def generate_with_anthropic(
    prompt: str,
    *,
    api_key: str,
    model: str,
    max_tokens: int = 4096,
    timeout: int = 300,
) -> str:
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "tools": [
            {
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": 10,
            }
        ],
        "messages": [{"role": "user", "content": prompt}],
    }
    response = http_json(
        "https://api.anthropic.com/v1/messages",
        method="POST",
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
        payload=payload,
        timeout=timeout,
    )
    return extract_anthropic_output_text(response)


def get_api_key_for_provider(provider: str) -> str:
    normalized = normalize_provider(provider)
    env_name = PROVIDER_API_KEY_ENV[normalized]
    value = os.getenv(env_name, "").strip()
    if not value:
        raise RuntimeError(
            f"Required environment variable for provider '{normalized}' is missing: {env_name}"
        )
    return value


def generate_text(
    prompt: str,
    *,
    provider: str,
    model: str,
    api_key: str | None = None,
    reasoning_effort: str | None = "medium",
    timeout: int = 300,
) -> str:
    normalized = normalize_provider(provider)
    key = api_key if api_key is not None else get_api_key_for_provider(normalized)
    if normalized == "openai":
        return generate_with_openai(
            prompt,
            api_key=key,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=timeout,
        )
    if normalized == "gemini":
        return generate_with_gemini(
            prompt,
            api_key=key,
            model=model,
            timeout=timeout,
        )
    if normalized == "anthropic":
        return generate_with_anthropic(
            prompt,
            api_key=key,
            model=model,
            timeout=timeout,
        )
    raise ValueError(f"Unsupported provider: {provider}")
