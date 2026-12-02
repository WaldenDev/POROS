"""Investigation context recovery, line evidence, and advisory guards without a model API."""

from copy import deepcopy
from threading import Event
import unittest

from poros_api.deep_context import (MAX_CONTEXT_CHARS, build_context, cached_navigation, prepare_context,
                                    recall_context, remember_navigation, remember_reading, serialized)
from poros_api.deep_contracts import DeepAction
from poros_api.deep_evidence import initial_state, record_facts
from poros_api.deep_feedback import action_arguments, record_observation, validation_feedback
from poros_api.deep_sources import DeepSourceError
from test_deep_agent import DeepFixture, finish_all


class InvestigationContextTests(DeepFixture):
    def state(self):
        state = initial_state(self.repos[:2], "Compare memory invalidation", self.store.library, None)
        state["model"] = "offline/test"
        return state

    def test_validation_feedback_explains_limits_without_echoing_input(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError) as raised:
            DeepAction.model_validate({"tool": "repo_map", "query": "sensitive-input" * 30})
        feedback = validation_feedback(raised.exception)
        self.assertEqual(feedback[0]["limits"], {"max_length": 200})
        self.assertNotIn("sensitive-input", serialized(feedback))

    def add_document(self, state, *, repo_id="1", text="def evict():\n    return delete_memory()\n", start=1, end=None):
        repo = next(repo for repo in self.repos if repo["id"] == repo_id)
        revision = self.sources.pin(repo)
        state["revisions"][repo_id] = revision
        doc = self.sources.archive_read(revision, "implementation.py", text, "2026-12-02", start, end)
        doc["repo_id"] = repo_id
        state["documents"].append(doc)
        prepare_context(state)
        return doc

    def line_fact(self, doc, start=None, end=None):
        return {"repo_id": doc["repo_id"], "kind": "mechanism", "claim": "The implementation removes memory records.",
                "citation": {"window_id": doc["window_id"], "start_line": start or doc["start_line"],
                             "end_line": end or doc["end_line"]}}

    def test_line_reference_extracts_exact_text_and_pinned_archive(self):
        state = self.state()
        doc = self.add_document(state)
        result = record_facts(state, [self.line_fact(doc)], self.store)
        self.assertEqual((result["accepted"], result["added"], result["rejected"]), (1, 1, []))
        fact = state["items"]["1"]["facts"][0]
        self.assertEqual(result["fact_ids"], [fact["id"]])
        quote = fact["citation"]
        self.assertEqual(quote["excerpt"], doc["text"])
        self.assertEqual(quote["start_line"], 1)
        self.assertEqual(quote["end_line"], 2)
        self.assertIn(doc["commit"], quote["url"])
        self.assertEqual(self.store.library.read_document(quote["document_version_id"])["text"], doc["text"])
        again = record_facts(state, [self.line_fact(doc)], self.store)
        self.assertEqual((again["accepted"], again["added"]), (1, 0))

    def test_repeated_source_text_grounds_to_selected_lines_not_first_occurrence(self):
        state = self.state()
        doc = self.add_document(state, text="delete_memory()\n" * 8)
        result = record_facts(state, [self.line_fact(doc, 7, 8)], self.store)
        self.assertEqual(result["accepted"], 1)
        quote = state["items"]["1"]["facts"][0]["citation"]
        self.assertEqual((quote["start_line"], quote["end_line"]), (7, 8))

    def test_foreign_unread_and_outside_ranges_never_become_evidence(self):
        state = self.state()
        doc = self.add_document(state)
        other = {**self.line_fact(doc), "repo_id": "2"}
        unread = self.line_fact(doc)
        unread["citation"]["window_id"] = "window:not-read"
        result = record_facts(state, [other, unread, self.line_fact(doc, 2, 4), self.line_fact(doc, 2, 1)], self.store)
        self.assertEqual(result["accepted"], 0)
        self.assertEqual([e["code"] for e in result["rejected"]],
                         ["unread_window", "unread_window", "citation_range", "citation_range"])

    def test_shortened_window_does_not_admit_unreturned_lines(self):
        state = self.state()
        doc = self.add_document(state, text="line\n" * 300, start=100, end=260)
        self.assertEqual((doc["end_line"], doc["next_start_line"]), (259, 260))
        result = record_facts(state, [self.line_fact(doc, 255, 260)], self.store)
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["rejected"][0]["code"], "citation_range")

    def test_long_source_quotes_are_not_hand_copied_or_silently_truncated(self):
        state = self.state()
        doc = self.add_document(state, text=("persist(memory, version, policy)\n" * 35))
        result = record_facts(state, [self.line_fact(doc)], self.store)
        self.assertEqual(result["accepted"], 1)
        self.assertGreater(len(state["items"]["1"]["facts"][0]["citation"]["excerpt"]), 650)
        doc = self.add_document(state, text=("x" * 220 + "\n") * 20)
        result = record_facts(state, [self.line_fact(doc)], self.store)
        self.assertEqual(result["rejected"][0]["code"], "citation_size")

    def test_bounded_view_keeps_archive_and_recovers_old_window_without_network(self):
        state = self.state()
        for i in range(12):
            self.add_document(state, text=(f"window_{i} " + "x" * 90 + "\n") * 100)
        first_id = state["documents"][0]["window_id"]
        before = deepcopy(state["documents"])
        prompt = build_context(state, 20)
        self.assertLessEqual(len(serialized(prompt)), MAX_CONTEXT_CHARS)
        self.assertNotIn(first_id, [d["window_id"] for d in prompt["recent_reading_windows"]])
        self.assertEqual(prompt["context_catalog"]["readings"]["total"], 12)
        self.assertEqual(state["documents"], before)
        calls = deepcopy(self.github.calls)
        recall_context(state, DeepAction(tool="recall_context", references=[first_id]))
        after = build_context(state, 19)
        recovered = next(doc for doc in after["recent_reading_windows"] if doc["window_id"] == first_id)
        self.assertTrue(recovered["numbered_text"].startswith("1: window_0"))
        self.assertNotIn("text", recovered)
        self.assertEqual(self.github.calls, calls)
        self.assertEqual(len(state["context_views"]), 2)

    def test_catalog_paginates_navigation_and_fact_recovery_is_scoped(self):
        state = self.state()
        for i in range(25):
            remember_navigation(state, {"tool": "search_code", "repo_id": "1", "result": {"match": i}})
        prompt = build_context(state, 20)
        self.assertEqual(prompt["context_catalog"]["navigation"]["next_offset"], 20)
        result = recall_context(state, DeepAction(tool="recall_context", section="navigation", offset=20))
        self.assertEqual(len(result["items"]), 5)
        self.assertIsNone(result["next_offset"])
        ref = state["code_navigation"][0]["reference"]
        recall_context(state, DeepAction(tool="recall_context", references=[ref]))
        self.assertIn(ref, [n["reference"] for n in build_context(state, 19)["code_navigation"]])
        with self.assertRaises(DeepSourceError):
            recall_context(state, DeepAction(tool="recall_context", repo_id="2", references=[ref]))
        with self.assertRaises(DeepSourceError):
            recall_context(state, DeepAction(tool="recall_context", references=["window:another-session"]))

    def test_switching_projects_keeps_latest_navigation_for_each(self):
        state = self.state()
        first = remember_navigation(state, {"tool": "repo_map", "repo_id": "1", "result": {"files": ["one.py"]}})
        second = remember_navigation(state, {"tool": "repo_map", "repo_id": "2", "result": {"files": ["deep/nested/Two.java"]}})
        latest = remember_navigation(state, {"tool": "search_code", "repo_id": "1", "result": {"matches": ["dispatch"]}})
        prompt = build_context(state, 15)
        visible = {n["reference"] for n in prompt["code_navigation"]}
        self.assertEqual(visible, {second, latest})
        self.assertNotIn(first, visible)
        self.assertLessEqual(len(serialized(prompt)), MAX_CONTEXT_CHARS)

    def test_exact_navigation_reuse_is_scoped_and_keeps_stable_reference(self):
        state = self.state()
        action = DeepAction(tool="search_code", repo_id="1", query="dispatch", directory="src")
        revision = {"repo_id": "1", "commit": "a" * 40}
        ref = remember_navigation(state, {**revision, "tool": action.tool, "request": action_arguments(action),
                                         "result": {"matches": [{"path": "src/server.py", "line": 10}]}})
        resumed = deepcopy(state)
        reused = cached_navigation(resumed, action, revision)
        self.assertEqual(reused["reference"], ref)
        self.assertEqual(remember_navigation(resumed, reused), ref)
        self.assertEqual(len(resumed["code_navigation"]), 1)
        for changed in ({"query": "register"}, {"directory": "other"}, {"offset": 20}, {"repo_id": "2"}):
            self.assertIsNone(cached_navigation(resumed, action.model_copy(update=changed), revision))
        self.assertIsNone(cached_navigation(resumed, action, {**revision, "commit": "b" * 40}))
        reused["result"]["matches"].clear()
        self.assertTrue(resumed["code_navigation"][0]["result"]["matches"])

    def test_changed_queries_get_actionable_reading_hint_not_forced_stop(self):
        state = self.state()
        for query in ("tools", "dispatch"):
            action = DeepAction(tool="search_code", repo_id="1", query=query)
            ref = remember_navigation(state, {"repo_id": "1", "tool": action.tool,
                "result": {"matches": [{"path": "src/server.py", "line": 10, "symbol": {"id": "symbol:dispatch"}}]}})
            entry = record_observation(state, action, {"tool": action.tool, "repo_id": "1", "reference": ref})
        self.assertEqual(entry["recovery"]["code"], "inspect_located_targets")
        self.assertEqual(entry["recovery"]["targets"],
                         [{"path": "src/server.py", "line": 10, "symbol_id": "symbol:dispatch"}])
        prompt = build_context(state, 18)
        self.assertEqual(prompt["tool_history"][-1]["recovery"], entry["recovery"])
        self.add_document(state)
        after_read = record_observation(state, action, {"tool": action.tool, "repo_id": "1", "reference": ref})
        self.assertNotIn("recovery", after_read)

    def test_empty_search_or_other_repository_does_not_trigger_read_hint(self):
        state = self.state()
        for repo_id in ("1", "2", "2"):
            action = DeepAction(tool="search_code", repo_id=repo_id, query="missing")
            ref = remember_navigation(state, {"repo_id": repo_id, "tool": action.tool,
                "result": {"matches": [{"path": "a.py"}] if repo_id == "1" else []}})
            observed = record_observation(state, action, {"tool": action.tool, "repo_id": repo_id, "reference": ref})
            self.assertNotIn("recovery", observed)

    def test_rereading_old_window_prioritizes_it_without_duplicate_archive_entries(self):
        state = self.state()
        for i in range(8):
            self.add_document(state, text=f"material_{i}()\n")
        first = state["documents"][0]
        remember_reading(state, {**first, "requested_end_line": 9999, "end_clipped_to_eof": True})
        self.assertEqual(len(state["documents"]), 8)
        prompt = build_context(state, 20)
        self.assertIn(first["window_id"], [d["window_id"] for d in prompt["recent_reading_windows"]])

    def test_just_accepted_fact_is_visible_despite_other_relevant_facts(self):
        state = self.state()
        doc = self.add_document(state)
        record_facts(state, [self.line_fact(doc)], self.store)
        template = state["items"]["1"]["facts"][0]
        state["items"]["1"]["facts"] = [{**template, "id": f"fact:{i}", "claim": "Compare memory invalidation"} for i in range(30)]
        state["items"]["1"]["facts"].append({**template, "id": "fact:new", "claim": "A new detail"})
        state["history"].append({"tool": "record_facts", "fact_ids": ["fact:new"]})
        prompt = build_context(state, 19)
        self.assertIn("fact:new", [f["id"] for f in prompt["projects"][0]["facts"]])

    def test_full_fact_pool_survives_bounded_prompt_and_old_fact_is_recallable(self):
        state = self.state()
        doc = self.add_document(state)
        record_facts(state, [self.line_fact(doc)], self.store)
        template = state["items"]["1"]["facts"][0]
        state["items"]["1"]["facts"] = [{**template, "id": f"fact:{i}", "claim": f"Stored claim {i}"} for i in range(100)]
        prompt = build_context(state, 20)
        self.assertLess(len(prompt["projects"][0]["facts"]), 100)
        self.assertEqual(len(state["items"]["1"]["facts"]), 100)
        recall_context(state, DeepAction(tool="recall_context", references=["fact:0"]))
        self.assertIn("fact:0", [f["id"] for f in build_context(state, 19)["projects"][0]["facts"]])

    def test_repeated_call_reminder_survives_resume_and_resets_on_new_material(self):
        state = self.state()
        action = DeepAction(tool="search_code", repo_id="1", query="evict")
        for _ in range(2):
            record_observation(state, action, {"tool": "search_code", "matches": 0})
        resumed = deepcopy(state)
        third = record_observation(resumed, action, {"tool": "search_code", "matches": 0})
        self.assertEqual(third["recovery"]["code"], "repeated_without_progress")
        changed = record_observation(resumed, action, {"tool": "search_code", "matches": 2})
        self.assertNotIn("recovery", changed)
        self.add_document(resumed)
        after_read = record_observation(resumed, action, {"tool": "search_code", "matches": 0})
        self.assertNotIn("recovery", after_read)

    def test_real_agent_recall_and_line_citation_survive_cancel_resume(self):
        cancel = Event()
        def stop(values):
            if values["checkpoint"]["deep"]["documents"]:
                cancel.set()
        first, _, _ = self.execute(self.reading("1")[:2], cancel=cancel, on_publish=stop)
        doc = first["checkpoint"]["deep"]["documents"][0]
        def cite(prompt):
            window = prompt["recent_reading_windows"][0]
            return {"tool": "record_facts", "facts": [self.line_fact(window)]}
        result, model, _ = self.execute([
            {"tool": "recall_context", "references": [doc["window_id"]]}, cite, finish_all], previous=first)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["checkpoint"]["deep"]["items"]["1"]["facts"]), 1)
        self.assertEqual(model.attempts, 3)
        self.assertIn(doc["window_id"], model.prompts[1]["recalled_context"]["references"])

    def test_old_checkpoint_without_context_ids_is_upgraded_without_discarding_text(self):
        state = self.state()
        doc = self.add_document(state)
        del doc["window_id"]
        state["code_navigation"] = [{"tool": "search_code", "repo_id": "1", "result": {"matches": []}}]
        prompt = build_context(state, 20)
        self.assertEqual(len(prompt["recent_reading_windows"]), 1)
        self.assertTrue(state["documents"][0]["window_id"])
        self.assertTrue(state["code_navigation"][0]["reference"])

    def test_previous_graph_facts_are_reused_only_at_baseline_commit_and_valid_ranges(self):
        state = self.state()
        doc = self.add_document(state)
        record_facts(state, [self.line_fact(doc)], self.store)
        item = state["items"]["1"]
        fact = item["facts"][0]
        grounded = {**item, "snapshot_hash": doc["snapshot_hash"]}
        baseline = self.store.library.save_dossier(grounded, kind="baseline", focus="", model="test", prompt_version="test")
        repos = deepcopy(self.repos[:2])
        repos[0]["baseline_dossier_id"] = baseline
        second = {**fact, "id": "fact:focused", "claim": "A previously verified focused claim."}
        invalid = {**fact, "id": "fact:foreign", "citation": {**fact["citation"], "commit": "b" * 40}}
        old = {"understandings": [{**item, "facts": [fact, second, invalid]}]}
        renewed = initial_state(repos, "New question", self.store.library, old)
        self.assertEqual([f["id"] for f in renewed["items"]["1"]["facts"]], [fact["id"], "fact:focused"])
        self.assertEqual(renewed["reused_facts"], 2)


if __name__ == "__main__":
    unittest.main()
