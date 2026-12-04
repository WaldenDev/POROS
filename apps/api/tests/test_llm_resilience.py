import io
import json
from pathlib import Path
import os
import ssl
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

from poros_api import config
from poros_api.exploration import agent_jobs
from poros_api.exploration import explorer_agent
from poros_api.infra import gemini_provider
from poros_api.infra import llm
from poros_api.infra import llm_resilience as resilience
from poros_api.infra import openai_provider
from poros_api.exploration.explorer_search_intent import SearchIntent
from poros_api.sessions.explorer_session_store import ExplorerSessionStore
from poros_api.infra.llm_contracts import LLMProviderError


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        for context in (
            patch.dict(os.environ, {"POROS_LLM_PROVIDER": "openai", "POROS_OPENAI_BASE_URL": "https://example.test/v1",
                                   "POROS_OPENAI_API_KEY": "secret-key", "POROS_OPENAI_MODEL": "test"}, clear=True),
            patch.object(config, "load_env"),
        ):
            context.start()
            self.addCleanup(context.stop)
        sleep = patch.object(resilience.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def response(self, content='{"ok":true}', reason="stop"):
        response = MagicMock()
        response.__enter__.return_value = io.StringIO(json.dumps({"choices": [{
            "message": {"content": content}, "finish_reason": reason}]}))
        return response

    def error(self, status, headers=None):
        return HTTPError("https://example.test?secret-key", status, "secret-body", headers or {}, io.BytesIO(b"secret-body"))

    def test_transient_http_failure_recovers_with_bounded_attempts(self):
        for status in (408, 429, 500, 502, 503, 504):
            with self.subTest(status=status), patch.object(openai_provider, "build_opener") as factory:
                factory.return_value.open.side_effect = [self.error(status), self.response()]
                events = []
                with resilience.call_context(on_event=events.append):
                    self.assertEqual(llm.request_llm_json("private prompt", "private input"), {"ok": True})
                self.assertEqual(factory.return_value.open.call_count, 2)
                self.assertEqual(events[-1]["status"], "succeeded")
                self.assertEqual(events[-1]["failures"][0]["http_status"], status)
                self.assertNotIn("private", json.dumps(events))
                self.assertNotIn("secret", json.dumps(events))

    def test_permanent_http_failures_do_not_retry(self):
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status), patch.object(openai_provider, "build_opener") as factory:
                factory.return_value.open.side_effect = self.error(status)
                with self.assertRaises(LLMProviderError) as caught:
                    llm.request_llm_json("s", "p")
                self.assertEqual(factory.return_value.open.call_count, 1)
                self.assertEqual(caught.exception.status, status)
        self.sleep.assert_not_called()

    def test_timeout_and_disconnect_are_retried(self):
        for failure in (TimeoutError(), ConnectionResetError(), URLError(TimeoutError())):
            with self.subTest(failure=failure), patch.object(openai_provider, "build_opener") as factory:
                factory.return_value.open.side_effect = [failure, self.response()]
                self.assertEqual(llm.request_llm_json("s", "p"), {"ok": True})
                self.assertEqual(factory.return_value.open.call_count, 2)

    def test_invalid_json_recovers_but_truncated_or_blocked_output_does_not_retry(self):
        with patch.object(openai_provider, "build_opener") as factory:
            factory.return_value.open.side_effect = [self.response("not-json"), self.response()]
            self.assertEqual(llm.request_llm_json("s", "p"), {"ok": True})
            self.assertEqual(factory.return_value.open.call_count, 2)
        for reason, code in (("length", "incomplete_response"), ("content_filter", "blocked")):
            with patch.object(openai_provider, "build_opener") as factory:
                factory.return_value.open.return_value = self.response(reason=reason)
                with self.assertRaises(LLMProviderError) as caught:
                    llm.request_llm_json("s", "p")
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(factory.return_value.open.call_count, 1)

    def test_retry_exhaustion_is_classified_and_redacted(self):
        with patch.object(openai_provider, "build_opener") as factory, self.assertLogs(resilience.logger, level="WARNING") as logs:
            factory.return_value.open.side_effect = self.error(503)
            with self.assertRaises(LLMProviderError) as caught:
                llm.request_llm_json("private prompt", "private input")
        self.assertEqual(factory.return_value.open.call_count, 3)
        self.assertEqual(caught.exception.attempts, 3)
        self.assertEqual(caught.exception.code, "upstream")
        self.assertEqual(self.sleep.call_count, 2)
        self.assertNotIn("secret", str(logs.output))
        self.assertNotIn("private", str(logs.output))

    def test_invalid_response_diagnostics_separate_transport_envelope_and_content(self):
        cases = [
            ("secret upstream text", "envelope_json"),
            (json.dumps({"choices": []}), "envelope_shape"),
            (json.dumps({"choices": [{"message": None}]}), "envelope_shape"),
        ]
        for content, issue in [(None, "empty_content"), ("  ", "empty_content"),
                               ([{"text": "secret"}], "content_type"),
                               ("secret non-json content", "content_json"), ("[]", "result_shape")]:
            cases.append((json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}), issue))
        for body, issue in cases:
            with self.subTest(issue=issue), patch.object(openai_provider, "build_opener") as factory:
                response = MagicMock()
                response.__enter__.return_value = io.StringIO(body)
                factory.return_value.open.return_value = response
                with self.assertRaises(LLMProviderError) as caught:
                    openai_provider.request_openai_json("private", "private")
                self.assertEqual(caught.exception.diagnostic()["response_issue"], issue)
                self.assertEqual(caught.exception.code, "invalid_response")
                self.assertNotIn("secret", json.dumps(caught.exception.diagnostic()))
                self.assertNotIn("secret", caught.exception.user_message())

    def test_response_issue_is_preserved_in_retry_events_without_response_body(self):
        with patch.object(openai_provider, "build_opener") as factory:
            factory.return_value.open.side_effect = [self.response("secret invalid content"), self.response()]
            events = []
            with resilience.call_context(on_event=events.append):
                self.assertEqual(llm.request_llm_json("private", "private"), {"ok": True})
        self.assertEqual(events[-1]["failures"][0]["response_issue"], "content_json")
        self.assertNotIn("secret", json.dumps(events))
        self.assertNotIn("response_issue", LLMProviderError("", response_issue="secret").diagnostic())

    def test_retry_after_and_exponential_backoff(self):
        with patch.object(resilience.random, "uniform", return_value=0), patch.object(openai_provider, "build_opener") as factory:
            factory.return_value.open.side_effect = [self.error(429, {"Retry-After": "7"}), self.error(503), self.response()]
            llm.request_llm_json("s", "p")
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [7, 2])
        self.assertIsNone(resilience.retry_after_seconds("garbage"))
        self.assertIsNone(resilience.retry_after_seconds("nan"))
        self.assertIsNone(resilience.retry_after_seconds("inf"))
        self.assertEqual(resilience.retry_after_seconds("Wed, 01 Jan 2020 00:00:00 GMT"), 0)

    def test_long_retry_after_does_not_wait_or_retry_early(self):
        with patch.object(openai_provider, "build_opener") as factory:
            factory.return_value.open.side_effect = self.error(429, {"Retry-After": "3600"})
            with self.assertRaises(LLMProviderError):
                llm.request_llm_json("s", "p")
        self.assertEqual(factory.return_value.open.call_count, 1)
        self.sleep.assert_not_called()

    def test_deadline_limits_next_socket_timeout_and_attempts(self):
        clock = [0.0]
        timeouts = []
        def attempt():
            timeouts.append(resilience.request_timeout(90))
            clock[0] += 6
            raise LLMProviderError("temporary", code="timeout", retryable=True)
        with patch.dict(os.environ, {"POROS_LLM_RETRY_BUDGET_SECONDS": "10"}), \
                patch.object(resilience.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(resilience.random, "uniform", return_value=0), \
                patch.object(resilience.time, "sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)):
            with self.assertRaises(LLMProviderError):
                resilience.complete_with_retry(attempt, "openai")
        self.assertEqual(timeouts, [10, 3])
        self.assertEqual(resilience.request_timeout(90), 90)

    def test_cancel_during_backoff_prevents_next_request(self):
        cancel = Event()
        model = Mock(side_effect=LLMProviderError("temporary", code="network", retryable=True))
        with patch.object(cancel, "wait", side_effect=lambda delay: cancel.set()), \
                resilience.call_context(cancel=cancel):
            with self.assertRaises(LLMProviderError) as caught:
                resilience.complete_with_retry(model, "openai")
        self.assertEqual(caught.exception.code, "cancelled")
        model.assert_called_once()

    def test_already_cancelled_request_never_calls_provider(self):
        cancel = Event()
        cancel.set()
        model = Mock()
        with resilience.call_context(cancel=cancel), self.assertRaises(LLMProviderError):
            resilience.complete_with_retry(model, "openai")
        model.assert_not_called()

    def test_configuration_tls_and_programming_errors_are_not_retried(self):
        for exc in (LLMProviderError("bad config"), ValueError("bug"), resilience.network_failure(URLError(ssl.SSLCertVerificationError()))):
            model = Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                resilience.complete_with_retry(model, "openai")
            model.assert_called_once()
        self.sleep.assert_not_called()

    def test_retry_can_be_disabled(self):
        model = Mock(side_effect=LLMProviderError("temporary", code="network", retryable=True))
        with patch.dict(os.environ, {"POROS_LLM_MAX_RETRIES": "0"}), self.assertRaises(LLMProviderError):
            resilience.complete_with_retry(model, "openai")
        model.assert_called_once()

    def test_gemini_uses_the_same_retry_boundary(self):
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(json.dumps({"candidates": [{"content": {"parts": [{"text": '{"ok":true}'}]}}]}).encode())
        with patch.dict(os.environ, {"POROS_LLM_PROVIDER": "gemini"}), \
                patch.object(gemini_provider, "gemini_key", return_value="secret-key"), \
                patch.object(gemini_provider, "urlopen", side_effect=[self.error(503), response]) as transport:
            self.assertEqual(llm.request_llm_json("s", "p"), {"ok": True})
            self.assertEqual(transport.call_count, 2)

    def test_retry_does_not_reexecute_completed_search(self):
        decisions = [{"tool": "search"}, LLMProviderError("temporary", code="timeout", retryable=True),
                     {"tool": "finish", "message": "found"}]
        graph = {"repos": [{"id": "1", "name": "sample/repo", "stars": 1000}], "edges": []}
        state = {}
        with patch.object(llm, "request_openai_json", side_effect=decisions) as model, \
                patch.object(explorer_agent, "recognize_search_intent", return_value=SearchIntent(
                    objective="memory", deep_read_limit=0, queries=[{"query": "agent memory"}])), \
                patch.object(explorer_agent.explorer, "explore", return_value=graph) as search:
            explorer_agent.run_agent(explorer_agent.AgentRequest(messages=[{"role": "user", "content": "find"}]),
                                     lambda **values: state.update(values), Event())
        self.assertEqual(model.call_count, 3)
        search.assert_called_once()
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["budget"]["used"], 1)

    def test_worker_persists_retry_details_and_preserves_results_on_failure(self):
        with TemporaryDirectory() as directory:
            store = ExplorerSessionStore(Path(directory) / "test.db")
            session = store.create()
            graph = {"repos": [{"id": "1", "name": "sample/repo"}], "edges": []}
            record = {"id": "retry-test", "session_id": session["id"], "status": "queued", "events": [],
                      "graph": graph, "atlas": None, "answer": "", "error": ""}
            store.begin(record, {"role": "user", "content": "find"})
            cancel = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
            def run(*args):
                llm.request_llm_json("s", "p")
            with patch.object(agent_jobs, "get_session_store", return_value=store), \
                    patch.dict(agent_jobs._jobs, {"retry-test": {**record, "active": True, "cancel": cancel}}, clear=True), \
                    patch.object(agent_jobs, "run_agent", side_effect=run), \
                    patch.object(llm, "request_openai_json", side_effect=LLMProviderError("secret body", code="timeout", retryable=True)):
                agent_jobs._work("retry-test", None, None)
            saved = store.run("retry-test")
            self.assertEqual(saved["error_detail"]["attempts"], 3)
            self.assertEqual(saved["error_detail"]["code"], "timeout")
            self.assertTrue(any("重试" in event for event in saved["events"]))
            self.assertEqual(len(saved["model_calls"][0]["failures"]), 3)
            self.assertEqual(store.get(session["id"])["view"]["graph"], graph)
            self.assertNotIn("secret", json.dumps(saved))

    def test_worker_internal_error_is_distinct_and_logs_locations_not_secrets(self):
        store = Mock()
        record = {"cancel": Event(), "events": [], "status": "queued", "active": True}
        with patch.object(agent_jobs, "get_session_store", return_value=store), \
                patch.dict(agent_jobs._jobs, {"bug": record}, clear=True), \
                patch.object(agent_jobs, "run_agent", side_effect=ValueError("secret body")), \
                self.assertLogs(agent_jobs.logger, level="ERROR") as logs:
            agent_jobs._work("bug", None, None)
        self.assertEqual(record["stop_reason"], "internal_error")
        self.assertIn("frames=", str(logs.output))
        self.assertNotIn("secret", str(logs.output))
        self.assertNotIn("secret", record["error"])


if __name__ == "__main__":
    unittest.main()
