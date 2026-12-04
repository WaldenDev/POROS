"""Provider-neutral JSON completion boundary for business modules."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from poros_api.config import env_value, get_settings
from poros_api.infra.gemini_provider import request_gemini_json
from poros_api.infra.llm_contracts import LLMProviderError
from poros_api.infra.llm_resilience import complete_with_retry
from poros_api.infra.openai_provider import configuration, request_openai_json


@dataclass(frozen=True)
class Provider:
    model: Callable[[], str]
    available: Callable[[], bool]
    complete: Callable[[str, str], dict]


_extensions: dict[str, Provider] = {}


def register_provider(name: str, provider: Provider) -> None:
    if name in {"gemini", "openai"} or name in _extensions:
        raise ValueError("Provider already registered")
    _extensions[name] = provider


def llm_provider() -> str:
    get_settings()
    return env_value("POROS_LLM_PROVIDER", "gemini")


def llm_model() -> str:
    provider = llm_provider()
    if provider == "openai":
        return env_value("POROS_OPENAI_MODEL", "")
    if provider in _extensions:
        return _extensions[provider].model()
    return get_settings().gemini_model if provider == "gemini" else ""


def llm_available() -> bool:
    if llm_provider() == "openai":
        try:
            configuration()
            return True
        except (LLMProviderError, ValueError):
            return False
    if llm_provider() in _extensions:
        return _extensions[llm_provider()].available()
    return llm_provider() == "gemini" and bool(get_settings().gemini_key)


def request_llm_json(system: str, prompt: str) -> dict:
    provider = llm_provider()
    return complete_with_retry(lambda: _request_once(provider, system, prompt), provider)


def _request_once(provider: str, system: str, prompt: str) -> dict:
    if provider == "gemini":
        return request_gemini_json(system, prompt)
    if provider == "openai":
        return request_openai_json(system, prompt)
    if provider in _extensions:
        return _extensions[provider].complete(system, prompt)
    raise LLMProviderError("Unsupported LLM provider; configure gemini or openai in apps/api/.env.")
