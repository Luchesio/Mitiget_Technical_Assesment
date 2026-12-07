"""LLM provider adapters."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

import httpx
from django.conf import settings


class AIProviderError(Exception):
    """Any failure talking to, or understanding, the model."""


@dataclass
class LLMResponse:
    data: dict
    model: str
    latency_ms: int


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def parse_json_object(text: str) -> dict:
    """Models sometimes wrap JSON in ``` fences or add chatter – extract the object."""
    cleaned = _FENCE.sub("", text or "").strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise AIProviderError("Model response did not contain a JSON object.")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise AIProviderError(f"Model returned invalid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise AIProviderError("Model JSON must be an object.")
    return data


class OpenAICompatibleProvider:
    """Calls ``POST {base_url}/chat/completions`` – the de-facto standard LLM API."""

    name = "openai_compatible"

    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float, json_mode: bool = True):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.json_mode = json_mode

    def complete_json(self, *, system: str, user: str) -> LLMResponse:
        payload = {
            "model": self.model,
            "temperature": 0.2,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        started = time.monotonic()
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
        except httpx.TimeoutException as exc:
            raise AIProviderError("AI provider timed out.") from exc
        except httpx.HTTPStatusError as exc:
            raise AIProviderError(f"AI provider returned HTTP {exc.response.status_code}.") from exc
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            raise AIProviderError(f"AI provider call failed: {exc.__class__.__name__}.") from exc
        latency = int((time.monotonic() - started) * 1000)
        return LLMResponse(data=parse_json_object(content), model=self.model, latency_ms=latency)


def get_llm_provider() -> OpenAICompatibleProvider | None:
    """Return the configured LLM, or ``None`` to use the rule-based assistant."""
    if not settings.AI_API_KEY:
        return None
    return OpenAICompatibleProvider(
        base_url=settings.AI_BASE_URL,
        api_key=settings.AI_API_KEY,
        model=settings.AI_MODEL,
        timeout=settings.AI_TIMEOUT_SECONDS,
        json_mode=settings.AI_JSON_MODE,
    )
