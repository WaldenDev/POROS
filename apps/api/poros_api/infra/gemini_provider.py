from __future__ import annotations

import json
import re
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from poros_api.config import get_settings
from poros_api.infra.llm_resilience import TRANSPORT_ERRORS, http_failure, network_failure, request_timeout


from poros_api.infra.llm_contracts import LLMProviderError as GeminiProviderError


def gemini_key() -> str:
    return get_settings().gemini_key


def gemini_model() -> str:
    return get_settings().gemini_model


def gemini_available() -> bool:
    return bool(gemini_key())


def extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?", "", cleaned).strip()
        cleaned = re.sub(r"```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if not match:
            raise
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("Gemini returned JSON, but not an object.")
    return parsed


def request_gemini_json(system: str, prompt: str) -> dict[str, Any]:
    key = gemini_key()
    if not key:
        raise GeminiProviderError("Gemini key is not configured.")
    model = gemini_model()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?{urlencode({'key': key})}"
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.45,
            "topP": 0.9,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "POROS-local-dev"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=request_timeout(get_settings().gemini_timeout_seconds)) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise http_failure(exc.code, exc.headers) from None
    except TRANSPORT_ERRORS as exc:
        raise network_failure(exc) from None
    except ValueError:
        raise GeminiProviderError("Gemini returned an invalid envelope.", code="invalid_response", retryable=True) from None
    try:
        if payload.get("promptFeedback", {}).get("blockReason"):
            raise GeminiProviderError("Gemini blocked this request.", code="blocked")
        candidate = payload.get("candidates", [{}])[0]
        reason = candidate.get("finishReason")
        if reason == "MAX_TOKENS":
            raise GeminiProviderError("Gemini output was truncated.", code="incomplete_response")
        if reason not in (None, "STOP"):
            raise GeminiProviderError("Gemini blocked this response.", code="blocked")
        parts = candidate.get("content", {}).get("parts", [])
        text = "\n".join(str(part.get("text", "")) for part in parts if part.get("text"))
        return extract_json_object(text)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise GeminiProviderError("Gemini returned empty or invalid JSON.", code="invalid_response", retryable=True) from None
