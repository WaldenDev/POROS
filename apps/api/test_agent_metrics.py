import unittest
from threading import Event
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from poros_api.agent_metrics import call_counts, run_metrics
from poros_api.explorer_session_store import ExplorerSessionStore
from poros_api.llm_resilience import call_context, complete_with_retry
from poros_api.llm_contracts import LLMProviderError
from poros_api import agent_jobs, atlas_jobs
from poros_api.atlas_contracts import AtlasRequest


class MetricsTests(unittest.TestCase):
    def test_calls_deduplicate_and_count_actual_started_retries(self):
        calls = [{"call_id": "a", "attempts_started": 3}, {"call_id": "b", "attempts_started": 1}]
        self.assertEqual(call_counts(calls + calls), {"requests": 2, "attempts": 4, "retries": 2})
        self.assertEqual(call_counts([{"call_id": "cancelled", "attempts_started": 0}])["attempts"], 0)

    def test_cancelled_before_request_does_not_count_attempt(self):
        cancel = Event()
        cancel.set()
        events = []
        with call_context(cancel=cancel, on_event=events.append), self.assertRaises(LLMProviderError):
            complete_with_retry(lambda: self.fail("Must not call provider"), "test")
        self.assertEqual(call_counts(events)["attempts"], 0)

    def test_waiting_retry_is_not_yet_an_extra_attempt(self):
        cancel = Event()
        events = []
        def observe(event):
            events.append(event)
            if event["status"] == "retrying":
                cancel.set()
        def fail():
            raise LLMProviderError("test", code="timeout", retryable=True)
        with call_context(cancel=cancel, on_event=observe), self.assertRaises(LLMProviderError):
            complete_with_retry(fail, "test")
        self.assertEqual(call_counts(events), {"requests": 1, "attempts": 1, "retries": 0})

    def test_pool_display_and_materials_are_independent_and_legacy_is_unknown(self):
        self.assertIsNone(run_metrics({"model_calls": []}))
        state = {"metrics_version": 1, "checkpoint": {"candidate_pool": {"observations": [
            {"items": [{"name": "a/one"}, {"name": "A/One"}, {"name": "a/two"}]}]}},
            "graph": {"repos": [{"name": "a/one"}]}, "atlas": {"understandings": [{"name": "a/two"}]}}
        self.assertEqual(run_metrics(state)["projects"], {"candidates": 2, "displayed": 1, "with_materials": 1})
        self.assertEqual(run_metrics(state)["model"]["attempts"], 0)

    def test_worker_merges_analysis_calls_and_persists_without_inheriting_old_calls(self):
        with TemporaryDirectory() as directory:
            store = ExplorerSessionStore(Path(directory) / "test.db")
            session = store.create()
            record = {"id": "metrics", "session_id": session["id"], "status": "queued", "metrics_version": 1,
                      "events": [], "answer": "", "error": "", "graph": None, "atlas": None}
            store.begin(record, {"role": "user", "content": "test"})
            def fake_run(payload, publish, cancel, previous):
                complete_with_retry(lambda: {}, "test")
                value = {"status": "completed", "model_calls": [{"call_id": "atlas", "attempts_started": 2}]}
                publish(analysis_runs={"job": value})
                publish(analysis_runs={"job": value})
                publish(status="completed", answer="done")
            with patch.dict(agent_jobs._jobs, {"metrics": {**record, "active": True, "cancel": Event()}}, clear=True), \
                 patch.object(agent_jobs, "get_session_store", return_value=store), \
                 patch.object(agent_jobs, "run_agent", side_effect=fake_run):
                agent_jobs._work("metrics", None, {"model_calls": [{"call_id": "old", "attempts_started": 10}]})
            saved = ExplorerSessionStore(store.path).get(session["id"])["latest_run"]["metrics"]
            self.assertEqual(saved["model"], {"requests": 2, "attempts": 3, "retries": 1})
            self.assertFalse(saved["partial"])

    def test_atlas_keeps_all_calls_not_only_last(self):
        def build(*args, **kwargs):
            complete_with_retry(lambda: {}, "test")
            complete_with_retry(lambda: {}, "test")
            return {"status": "complete", "warnings": [], "understandings": []}
        with patch.dict(atlas_jobs._jobs, {"metrics": {}}, clear=True), \
             patch.object(atlas_jobs, "collect_snapshot", return_value={"repo_id": "1"}), \
             patch.object(atlas_jobs, "AtlasStore"), patch.object(atlas_jobs, "build_map", side_effect=build):
            atlas_jobs._work("metrics", AtlasRequest(repositories=["a/one"]))
            self.assertEqual(call_counts(atlas_jobs._jobs["metrics"]["model_calls"])["attempts"], 2)

    def test_inflight_analysis_is_explicitly_partial(self):
        self.assertTrue(run_metrics({"metrics_version": 1, "analysis_runs": {"a": {"status": "running"}}})["partial"])
