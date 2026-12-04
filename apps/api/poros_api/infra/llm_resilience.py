"""Retry a completion, never a business tool. Diagnostics contain no prompt or provider body."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import logging
import math
import random
import ssl
import time
from urllib.error import URLError
from uuid import uuid4

from poros_api.config import env_int
from poros_api.infra.llm_contracts import LLMProviderError
from poros_api.infra.llm_budget import reserve_attempt

_context = ContextVar("llm_call_context", default=(None, None))
_deadline = ContextVar("llm_call_deadline", default=None)
logger = logging.getLogger(__name__)


@contextmanager
def call_context(*, cancel=None, on_event=None):
    token = _context.set((cancel, on_event))
    try:
        yield
    finally:
        _context.reset(token)


def request_timeout(configured):
    deadline = _deadline.get()
    return min(configured, max(0.1, deadline - time.monotonic())) if deadline else configured


def retry_after_seconds(value):
    if not value:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0, seconds) if math.isfinite(seconds) else None


def http_failure(status, headers):
    code = {400: "bad_request", 401: "authentication", 403: "permission", 404: "not_found",
            408: "timeout", 429: "rate_limit"}.get(status, "upstream" if status >= 500 else "bad_request")
    return LLMProviderError(f"Model API HTTP {status}.", code=code, status=status,
                            retryable=status in {408, 429, 500, 502, 503, 504},
                            retry_after=retry_after_seconds((headers or {}).get("Retry-After")))


def network_failure(exc):
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return LLMProviderError("Model TLS certificate verification failed.", code="tls")
    code = "timeout" if isinstance(reason, TimeoutError) else "network"
    return LLMProviderError("Model transport failed.", code=code, retryable=True)


TRANSPORT_ERRORS = (OSError, HTTPException)


def complete_with_retry(operation, provider):
    cancel, observer = _context.get()
    max_attempts = 1 + env_int("POROS_LLM_MAX_RETRIES", 2, 0, 2)
    started = time.monotonic()
    deadline = started + env_int("POROS_LLM_RETRY_BUDGET_SECONDS", 180, 5, 600)
    call_id = uuid4().hex
    failures = []
    attempts_started = 0
    token = _deadline.set(deadline)

    def emit(status, attempt, **values):
        event = {"call_id": call_id, "provider": provider, "status": status,
                 "attempt": attempt, "max_attempts": max_attempts,
                 "elapsed_seconds": round(time.monotonic() - started, 3), "failures": list(failures),
                 "attempts_started": attempts_started, **values}
        # Log only fields constructed here, never exception text, credentials, or response bodies.
        log = logger.warning if status in {"retrying", "failed"} else logger.info
        log("LLM call %s", event)
        if observer:
            observer(event)

    def check_cancel(attempt):
        if cancel and cancel.is_set():
            emit("cancelled", attempt)
            raise LLMProviderError("Model call cancelled.", code="cancelled")

    try:
        for attempt in range(1, max_attempts + 1):
            check_cancel(attempt)
            reserve_attempt()
            attempts_started = attempt
            emit("requesting", attempt)
            try:
                result = operation()
            except LLMProviderError as exc:
                exc.attempts = attempt
                failures.append({**exc.diagnostic(), "elapsed_seconds": round(time.monotonic() - started, 3)})
                delay = max(2 ** (attempt - 1) + random.uniform(0, 0.5), exc.retry_after or 0)
                remaining = deadline - time.monotonic()
                if not exc.retryable or attempt == max_attempts or delay + 1 >= remaining:
                    emit("failed", attempt, error=exc.diagnostic())
                    raise
                emit("retrying", attempt, next_attempt=attempt + 1,
                     delay_seconds=round(delay, 2), error=exc.diagnostic())
                if cancel:
                    cancel.wait(delay)
                else:
                    time.sleep(delay)
                check_cancel(attempt)
                if time.monotonic() >= deadline:
                    emit("failed", attempt, error=exc.diagnostic())
                    raise
            else:
                check_cancel(attempt)
                emit("succeeded", attempt)
                return result
    finally:
        _deadline.reset(token)
