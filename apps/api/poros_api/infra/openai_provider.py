"""OpenAI-compatible Chat Completions transport; no business prompts live here."""

import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from poros_api.config import env_bool, env_int, env_value, get_settings
from poros_api.infra.llm_contracts import LLMProviderError
from poros_api.infra.llm_resilience import TRANSPORT_ERRORS, http_failure, network_failure, request_timeout


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a bearer token to a redirect target.
        return None


def configuration() -> tuple[str, str, str]:
    get_settings()
    return validate_configuration(env_value("POROS_OPENAI_BASE_URL", "") or "",
                                  env_value("POROS_OPENAI_API_KEY", "") or "",
                                  env_value("POROS_OPENAI_MODEL", "") or "")


def validate_configuration(base: str, key: str, model: str) -> tuple[str, str, str]:
    base, key, model = base.strip().rstrip("/"), key.strip(), model.strip()
    if not all((base, key, model)):
        raise LLMProviderError("Set POROS_OPENAI_BASE_URL, POROS_OPENAI_API_KEY and POROS_OPENAI_MODEL in apps/api/.env.")
    try:
        parsed = urlsplit(base)
        parsed.port
    except ValueError:
        raise LLMProviderError("Base URL is invalid; check host and port.") from None
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query
            or parsed.fragment or not (parsed.scheme == "https" or (local and parsed.scheme == "http"))):
        raise LLMProviderError("Base URL must use HTTPS (HTTP is allowed only on loopback), without credentials, query or fragment.")
    if parsed.path.endswith("/chat/completions"):
        raise LLMProviderError("Set the API base URL, without /chat/completions.")
    if any(char in key for char in "\r\n"):
        raise LLMProviderError("API key contains an invalid newline.")
    return base, key, model


def request_openai_json(system: str, prompt: str) -> dict:
    base, key, model = configuration()
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system + "\nReturn one JSON object only, without markdown fences."},
            {"role": "user", "content": prompt},
        ],
    }
    if env_bool("POROS_OPENAI_JSON_MODE", True):
        body["response_format"] = {"type": "json_object"}
    request = Request(base + "/chat/completions", data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + key,
    })
    try:
        with build_opener(NoRedirect()).open(
            request, timeout=request_timeout(env_int("POROS_OPENAI_TIMEOUT_SECONDS", 90, 5, 300))
        ) as response:
            payload = json.load(response)
    except HTTPError as exc:
        raise http_failure(exc.code, exc.headers) from None
    except TRANSPORT_ERRORS as exc:
        raise network_failure(exc) from None
    except ValueError:
        raise LLMProviderError("Model returned an invalid envelope.", code="invalid_response", retryable=True,
                               response_issue="envelope_json") from None
    try:
        choice = payload["choices"][0]
        reason = choice.get("finish_reason")
        message = choice["message"]
        refusal = message.get("refusal")
        content = message.get("content")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise LLMProviderError("Model returned an invalid envelope structure.", code="invalid_response", retryable=True,
                               response_issue="envelope_shape") from None
    if reason == "content_filter" or refusal:
        raise LLMProviderError("Model refused this request.", code="blocked")
    if reason not in (None, "stop"):
        raise LLMProviderError("Model returned an incomplete completion.", code="incomplete_response")
    if content is None or isinstance(content, str) and not content.strip():
        raise LLMProviderError("Model returned empty content.", code="invalid_response", retryable=True,
                               response_issue="empty_content")
    if not isinstance(content, str):
        raise LLMProviderError("Model returned unsupported content.", code="invalid_response", retryable=True,
                               response_issue="content_type")
    try:
        result = json.loads(content)
    except ValueError:
        raise LLMProviderError("Model content is not valid JSON.", code="invalid_response", retryable=True,
                               response_issue="content_json") from None
    if not isinstance(result, dict):
        raise LLMProviderError("Model JSON is not an object.", code="invalid_response", retryable=True,
                               response_issue="result_shape")
    return result
