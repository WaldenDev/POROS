"""Offline deep-agent regressions: real archives, jobs and retry accounting."""

import base64
from copy import deepcopy
import hashlib
from itertools import combinations, cycle, repeat
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poros_api import agent_jobs
from poros_api.atlas_contracts import UnderstandingDraft
from poros_api.atlas_store import AtlasStore
from poros_api.atlas_validation import ground_understanding
from poros_api.deep_agent import run_deep_dive
from poros_api.deep_context import reading_view
from poros_api.deep_sources import DeepSources
from poros_api.explorer_agent import AgentRequest, TOOL_LIMIT
from poros_api.explorer_session_store import ExplorerSessionStore
from poros_api.llm_budget import AttemptBudget, attempt_context, current_budget
from poros_api.llm_contracts import LLMProviderError
from poros_api.llm_resilience import complete_with_retry


COMMIT = "a" * 40
QUESTION = "Compare the selected implementations and their integration boundaries."


def repositories(count):
    return [{"id": str(i), "name": f"sample/repo{i}"} for i in range(1, count + 1)]


def window_lines(doc):
    return [line.split(": ", 1)[1] for line in doc["numbered_text"].splitlines()]


def verdict(a="1", b="2", status="insufficient"):
    return {"source": a, "target": b, "status": status,
            "reason": "The inspected evidence does not establish a relationship."}


def finish_all(prompt):
    return {"tool": "finish", "pairs": [verdict(p["source"], p["target"])
            for p in prompt["pairs"] if p["status"] not in {"supported", "insufficient"}]}


def relation(prompt, a="1", b="2", kind="same_problem", source_only=False):
    selected = {a} if source_only else {a, b}
    facts = [f for p in prompt["projects"] if p["repo_id"] in selected for f in p["facts"]]
    row = {"source": a, "target": b, "kind": kind,
           "claim": "Both implementations expose a structured event interface.",
           "distinction": "Protocol compatibility and deployment behavior need verification.",
           "fact_ids": [f["id"] for f in facts]}
    if kind == "integrates":
        row["claim"] = "The source implementation depends on the target for event storage."
        row["integration_quote"] = {k: facts[0]["citation"][k] for k in ("document_id", "excerpt")}
    return row


class FakeGitHub:
    """Small pinned GitHub fixture; DeepSources performs actual disk archival."""

    def __init__(self, repos):
        self.repos = {r["name"]: r for r in repos}
        self.calls = []
        self.files = {r["name"]: "".join(
            f"Repository {r['id']} exposes event protocol capability {n}.\n" for n in range(4)
        ).encode() for r in repos}

    def __call__(self, endpoint, params=None):
        self.calls.append((endpoint, deepcopy(params)))
        parts = endpoint.split("/")
        name, suffix = "/".join(parts[2:4]), "/".join(parts[4:])
        repo, raw = self.repos[name], self.files[name]
        sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        if not suffix:
            return {"id": int(repo["id"]), "full_name": name, "private": False, "default_branch": "main"}
        if suffix == "commits/main":
            return {"sha": COMMIT}
        if suffix == "git/trees/" + COMMIT:
            return {"sha": "b" * 40, "truncated": False, "tree": [
                {"path": "implementation.py", "type": "blob", "mode": "100644", "size": len(raw), "sha": sha}]}
        if suffix == "contents/implementation.py" and params == {"ref": COMMIT}:
            return {"path": "implementation.py", "type": "file", "size": len(raw), "sha": sha,
                    "encoding": "base64", "content": base64.b64encode(raw).decode()}
        raise AssertionError(f"Unexpected GitHub request: {endpoint} {params}")


class ScriptedCompletion:
    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.prompts = []
        self.attempts = 0

    def __call__(self, system, text):
        prompt = json.loads(text)
        self.prompts.append(deepcopy(prompt))

        def next_output():
            self.attempts += 1
            try:
                value = next(self.outputs)
            except StopIteration:
                raise AssertionError("Unexpected extra model attempt") from None
            if isinstance(value, Exception):
                raise value
            return deepcopy(value(prompt) if callable(value) else value)

        return complete_with_retry(next_output, "test")


class DeepFixture(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "deep.sqlite"
        self.store = AtlasStore(self.path)
        self.repos = repositories(8)
        self.graph = {"repos": self.repos, "edges": [{"source": "7", "target": "8", "kind": "topic"}],
                      "query": "Existing graph must survive"}
        self.github = FakeGitHub(self.repos)
        self.sources = DeepSources(self.store, self.github)
        for target, kwargs in (
            ("poros_api.deep_agent.llm_provider", {"return_value": "offline"}),
            ("poros_api.deep_agent.llm_model", {"return_value": "test-model"}),
            ("poros_api.deep_agent.request_llm_json", {"side_effect": AssertionError("Real LLM forbidden")}),
            ("poros_api.github_client.GitHubClient.request_json", {"side_effect": AssertionError("Real GitHub forbidden")}),
            ("socket.create_connection", {"side_effect": AssertionError("Network forbidden")}),
            ("poros_api.llm_resilience.time.sleep", {}),
            ("poros_api.llm_resilience.logger", {}),
        ):
            self.enterContext(patch(target, **kwargs))
        self.enterContext(patch.dict(os.environ, {"POROS_LLM_MAX_RETRIES": "2"}))

    def payload(self, count=2, **updates):
        return AgentRequest.model_validate({"action": "deep_dive", "repositories": [r["name"] for r in self.repos[:count]],
                                           "messages": [{"role": "user", "content": QUESTION}], **updates})

    def execute(self, outputs, *, payload=None, previous=None, cancel=None, on_publish=None, sources=None):
        complete = outputs if isinstance(outputs, ScriptedCompletion) else ScriptedCompletion(outputs)
        events = []

        def publish(**values):
            events.append(deepcopy(values))
            if on_publish:
                on_publish(values)

        run_deep_dive(payload or self.payload(), publish, cancel or Event(),
                      previous if previous is not None else {"graph": self.graph},
                      store=self.store, sources=sources or self.sources, complete=complete)
        self.assertTrue(events)
        return events[-1], complete, events

    def reading(self, *ids):
        actions = []
        for repo_id in ids:
            def record(prompt, repo_id=repo_id):
                doc = next(d for d in reversed(prompt["recent_reading_windows"]) if d["repo_id"] == repo_id)
                return {"tool": "record_facts", "facts": [
                    {"repo_id": repo_id, "kind": "interface", "claim": line,
                     "citation": {"document_id": doc["id"], "excerpt": line}}
                    for line in window_lines(doc)]}
            actions.extend([{"tool": "list_files", "repo_id": repo_id},
                            {"tool": "read_files", "repo_id": repo_id, "files": [{"path": "implementation.py"}]}, record])
        return actions

    def supported(self, prompt):
        return {"tool": "finish", "relations": [relation(prompt)], "pairs": [verdict(status="supported")]}

    def states(self, result):
        return {tuple(sorted((p["source"], p["target"]))): p["status"] for p in result["deep_dive"]["pairs"]}

    def assert_no_facts(self, result):
        self.assertTrue(all(not i["facts"] for i in result["atlas"]["understandings"]))


class DeepAgentTests(DeepFixture):
    def test_mixed_repository_batch_identifies_failed_file_and_keeps_both_successes(self):
        directory = self.sources.directory
        def listing(revision, path):
            result = directory(revision, path)
            if revision["repo_id"] == "2":
                result["entries"].append({"path": "foreign.java", "type": "file"})
            return result
        with patch.object(self.sources, "directory", side_effect=listing):
            result, model, _ = self.execute([
                {"tool": "list_files", "repo_id": "1"}, {"tool": "list_files", "repo_id": "2"},
                {"tool": "read_files", "repo_id": "1", "files": [
                    {"path": "implementation.py", "start_line": 1, "end_line": 1},
                    {"path": "foreign.java"},
                    {"path": "implementation.py", "start_line": 2, "end_line": 2}]}, finish_all])
        feedback = model.prompts[-1]["tool_history"][-1]
        self.assertEqual(len(feedback["files"]), 2)
        error = feedback["errors"][0]
        self.assertEqual((error["repo_id"], error["repository"], error["path"], error["code"]),
                         ("1", "sample/repo1", "foreign.java", "file_repository_mismatch"))
        self.assertEqual(error["details"]["known_repo_ids"], ["2"])
        self.assertEqual({d["repo_id"] for d in result["checkpoint"]["deep"]["documents"]}, {"1"})
        self.assertTrue(all(f["window_id"] for f in feedback["files"]))
        self.assertFalse(any("foreign.java" in endpoint for endpoint, _ in self.github.calls))

    def test_unknown_file_does_not_block_later_valid_file_or_leak_exception_body(self):
        read = self.sources.read
        def failing_read(revision, path, start, end):
            if start == 3:
                raise OSError("PRIVATE_SERVER_BODY")
            return read(revision, path, start, end)
        with patch.object(self.sources, "read", side_effect=failing_read):
            result, model, _ = self.execute([
                {"tool": "list_files", "repo_id": "1"},
                {"tool": "read_files", "repo_id": "1", "files": [
                    {"path": "unknown.py"}, {"path": "implementation.py", "start_line": 3},
                    {"path": "implementation.py", "start_line": 1, "end_line": 1}]}, finish_all])
        feedback = model.prompts[-1]["tool_history"][-1]
        self.assertEqual([e["code"] for e in feedback["errors"]], ["file_not_discovered", "OSError"])
        self.assertEqual(len(feedback["files"]), 1)
        self.assertNotIn("PRIVATE_SERVER_BODY", json.dumps(result))

    def test_shared_path_in_two_repositories_uses_requested_repository(self):
        result, _, _ = self.execute([
            {"tool": "list_files", "repo_id": "1"}, {"tool": "list_files", "repo_id": "2"},
            {"tool": "read_files", "repo_id": "1", "files": [{"path": "implementation.py"}]}, finish_all])
        history = result["checkpoint"]["deep"]["history"]
        self.assertEqual(history[-2]["errors"], [])
        self.assertIn("Repository 1", result["checkpoint"]["deep"]["documents"][0]["text"])

    def test_cancel_between_files_keeps_first_without_reading_second(self):
        cancel = Event()
        def stop(values):
            if values["checkpoint"]["deep"]["documents"]:
                cancel.set()
        result, _, _ = self.execute([
            {"tool": "list_files", "repo_id": "1"},
            {"tool": "read_files", "repo_id": "1", "files": [
                {"path": "implementation.py", "start_line": 1, "end_line": 1},
                {"path": "implementation.py", "start_line": 2, "end_line": 2}]}], cancel=cancel, on_publish=stop)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(len(result["checkpoint"]["deep"]["documents"]), 1)

    def test_all_selected_pairs_accounted_for_at_two_and_seven_bounds(self):
        for count in (2, 7):
            with self.subTest(count=count):
                result, complete, _ = self.execute([finish_all], payload=self.payload(count))
                self.assertEqual(result["status"], "completed")
                self.assertEqual(set(self.states(result)), set(combinations([str(i) for i in range(1, count + 1)], 2)))
                self.assertEqual(set(self.states(result).values()), {"insufficient"})
                self.assertEqual(complete.attempts, 1)
                self.assertEqual(result["graph"], self.graph)
        self.assertEqual(self.github.calls, [])

    def test_missing_graph_and_invalid_selection_do_not_call_model(self):
        cases = [(self.payload(), {}), (self.payload(1), {"graph": self.graph}),
                 (self.payload(8), {"graph": self.graph}),
                 (self.payload(repositories=["sample/repo1", "foreign/repo"]), {"graph": self.graph})]
        for payload, previous in cases:
            with self.subTest(names=payload.repositories, previous=bool(previous)):
                complete = Mock(side_effect=AssertionError("Invalid request reached model"))
                with self.assertRaises(ValueError):
                    run_deep_dive(payload, Mock(), Event(), previous, store=self.store,
                                  sources=self.sources, complete=complete)
                complete.assert_not_called()

    def test_eight_valid_relation_references_survive_and_sources_are_archived(self):
        result, complete, _ = self.execute([*self.reading("1", "2"), self.supported])
        self.assertEqual(result["status"], "completed")
        edge = result["atlas"]["relations"][0]
        self.assertEqual(len(edge["fact_ids"]), 8)
        self.assertEqual(complete.attempts, 7)
        facts = [f for item in result["atlas"]["understandings"] for f in item["facts"]]
        self.assertEqual(set(edge["fact_ids"]), {f["id"] for f in facts})
        reopened = AtlasStore(self.path)
        for fact in facts:
            quote = fact["citation"]
            archived = reopened.library.read_document(quote["document_version_id"])
            self.assertIn(quote["excerpt"], archived["text"])
            self.assertEqual(quote["commit"], COMMIT)
            self.assertIn("#L", quote["url"])
        self.assertTrue(reopened.library.dossiers("1", focus=QUESTION))
        self.assertEqual(result["deep_dive"]["files_read"], 2)

    def test_matching_baseline_dossiers_are_reused_without_source_reads(self):
        for repo in self.repos[:2]:
            revision = self.sources.pin(repo)
            doc = self.sources.read(revision, "implementation.py")
            snapshot = {"repo_id": repo["id"], "name": repo["name"], "hash": doc["snapshot_hash"],
                        "fetched_at": doc["fetched_at"], "documents": [doc]}
            draft = UnderstandingDraft.model_validate({"repo_id": repo["id"], "role": "library", "facts": [
                {"kind": "interface", "claim": "Exposes an event interface", "citation": {
                    "document_id": doc["id"], "excerpt": doc["text"].splitlines()[0]}}]})
            grounded, rejected = ground_understanding(draft, snapshot)
            self.assertEqual(rejected, 0)
            repo["baseline_dossier_id"] = self.store.library.save_dossier(
                grounded, kind="baseline", focus="", model="test", prompt_version="test")
        source_calls = deepcopy(self.github.calls)
        result, _, _ = self.execute([self.supported])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["atlas"]["relations"][0]["fact_ids"]), 2)
        self.assertEqual(self.github.calls, source_calls)

    def test_missing_foreign_and_one_sided_relation_refs_are_rejected(self):
        for defect in ("missing", "foreign", "one_sided"):
            with self.subTest(defect=defect):
                def bad(prompt):
                    row = relation(prompt)
                    if defect == "missing":
                        row["fact_ids"].append("fact:does-not-exist")
                    elif defect == "foreign":
                        row["fact_ids"].append(prompt["projects"][2]["facts"][0]["id"])
                    else:
                        row["fact_ids"] = [prompt["projects"][0]["facts"][0]["id"]]
                    return {"tool": "finish", "relations": [row], "pairs": [verdict(status="supported")]}
                result, _, _ = self.execute([*self.reading("1", "2", "3"), bad, {"tool": "finish"}], payload=self.payload(3))
                self.assertEqual(self.states(result)[("1", "2")], "failed")
                self.assertEqual(result["status"], "paused")
                self.assertEqual(result["atlas"]["relations"], [])

    def test_invalid_relation_without_pair_verdict_is_failed_not_insufficient(self):
        def bad(prompt):
            row = relation(prompt)
            row["fact_ids"] = ["fact:missing"]
            return {"tool": "finish", "relations": [row]}
        result, _, _ = self.execute([bad, {"tool": "finish"}])
        self.assertEqual(self.states(result), {("1", "2"): "failed"})
        self.assertEqual(result["status"], "paused")
        self.assertTrue(result["checkpoint"]["deep"]["history"][0]["errors"])

    def test_failed_revision_does_not_overwrite_already_supported_pair(self):
        first, _, _ = self.execute([*self.reading("1", "2"), self.supported], payload=self.payload(3))
        def invalid(prompt):
            row = relation(prompt)
            row["fact_ids"] = ["fact:missing"]
            return {"tool": "finish", "relations": [row], "pairs": [verdict()]}
        result, _, _ = self.execute([invalid, {"tool": "finish"}], payload=self.payload(3), previous=first)
        self.assertEqual(self.states(result)[("1", "2")], "supported")
        self.assertEqual(result["atlas"]["relations"], first["atlas"]["relations"])
        self.assertEqual(result["status"], "paused")

    def test_coverage_distinguishes_supported_insufficient_unexamined_and_failed(self):
        def mixed(prompt):
            invalid = relation(prompt, "2", "3")
            invalid["fact_ids"] = ["fact:missing"]
            return {"tool": "finish", "relations": [relation(prompt), invalid], "pairs": [
                verdict(status="supported"), verdict("1", "3"), verdict("2", "3", "supported")]}
        result, _, _ = self.execute([*self.reading("1", "2"), mixed, {"tool": "finish"}], payload=self.payload(4))
        self.assertEqual(self.states(result), {("1", "2"): "supported", ("1", "3"): "insufficient",
            ("1", "4"): "unexamined", ("2", "3"): "failed", ("2", "4"): "unexamined", ("3", "4"): "unexamined"})
        self.assertEqual(result["deep_dive"]["status"], "partial")

    def test_duplicate_or_conflicting_pair_verdicts_fail_the_uncommitted_pair(self):
        for status in ("supported", "insufficient"):
            with self.subTest(second_status=status):
                def duplicate(prompt):
                    return {"tool": "finish", "relations": [relation(prompt)], "pairs": [
                        verdict(status="supported"), verdict("2", "1", status)]}
                result, _, _ = self.execute([*self.reading("1", "2"), duplicate, {"tool": "finish"}])
                self.assertEqual(result["status"], "paused")
                self.assertEqual(self.states(result), {("1", "2"): "failed"})
                self.assertEqual(result["atlas"]["relations"], [])

    def test_source_only_explicit_dependency_quote_accepts_integration(self):
        self.github.files["sample/repo1"] = b"This implementation depends on https://github.com/sample/repo2 for event storage.\n"
        def finish(prompt):
            return {"tool": "finish", "relations": [relation(prompt, kind="integrates", source_only=True)],
                    "pairs": [verdict(status="supported")]}
        result, _, _ = self.execute([*self.reading("1"), finish])
        self.assertEqual(result["status"], "completed")
        edge = result["atlas"]["relations"][0]
        self.assertEqual(edge["basis"], "documented")
        self.assertEqual(len(edge["fact_ids"]), 1)
        self.assertEqual(result["atlas"]["understandings"][1]["facts"], [])

    def assert_weak_quote_rejected(self, quote):
        self.github.files["sample/repo1"] = (quote + "\n").encode()
        def finish(prompt):
            return {"tool": "finish", "relations": [relation(prompt, kind="integrates", source_only=True)],
                    "pairs": [verdict(status="supported")]}
        result, complete, _ = self.execute([*self.reading("1"), finish, {"tool": "finish"}])
        self.assertIn(quote, complete.prompts[-1]["projects"][0]["facts"][0]["citation"]["excerpt"])
        self.assertEqual(result["atlas"]["relations"], [])
        self.assertEqual(self.states(result), {("1", "2"): "failed"})
        result, _, _ = self.execute([finish_all], previous=result)
        self.assertEqual(self.states(result), {("1", "2"): "insufficient"})
        self.assertEqual(result["atlas"]["relations"], [])

    def test_link_list_does_not_verify_integration(self):
        self.assert_weak_quote_rejected("Related projects: https://github.com/sample/repo2 is worth exploring.")

    def test_conditional_proposal_does_not_verify_integration(self):
        self.assert_weak_quote_rejected(
            "We could integrate https://github.com/sample/repo2 if a future adapter is implemented.")

    def test_integration_requires_quote_from_referenced_source_fact(self):
        self.github.files["sample/repo1"] = b"This implementation depends on https://github.com/sample/repo2 for event storage.\n"
        for defect in ("missing_quote", "foreign_document", "invented_excerpt"):
            with self.subTest(defect=defect):
                def invalid(prompt):
                    row = relation(prompt, kind="integrates", source_only=True)
                    if defect == "missing_quote":
                        del row["integration_quote"]
                    elif defect == "foreign_document":
                        row["integration_quote"]["document_id"] = prompt["projects"][1]["facts"][0]["citation"]["document_id"]
                    else:
                        row["integration_quote"]["excerpt"] = "A fabricated dependency on https://github.com/sample/repo2."
                    return {"tool": "finish", "relations": [row], "pairs": [verdict(status="supported")]}
                result, _, _ = self.execute([*self.reading("1", "2"), invalid, {"tool": "finish"}])
                self.assertEqual(self.states(result), {("1", "2"): "failed"})
                self.assertEqual(result["atlas"]["relations"], [])

    def test_insufficient_and_conditional_complement_are_not_documented_integration(self):
        def finish(prompt):
            return {"tool": "finish", "relations": [relation(prompt, kind="complements")],
                    "pairs": [verdict(status="supported"), verdict("1", "3"), verdict("2", "3")]}
        result, _, _ = self.execute([*self.reading("1", "2"), finish], payload=self.payload(3))
        edge = result["atlas"]["relations"][0]
        self.assertEqual(edge["basis"], "inference")
        self.assertEqual(edge["kind"], "complements")
        self.assertEqual(len(edge["pending_checks"]), 2)
        self.assertEqual(self.states(result)[("1", "3")], "insufficient")

    def test_unread_or_foreign_document_quotes_do_not_become_facts(self):
        def invalid(prompt):
            doc = prompt["recent_reading_windows"][0]
            return {"tool": "record_facts", "facts": [
                {"repo_id": repo_id, "kind": "mechanism", "claim": "This should not be accepted",
                 "citation": {"document_id": document_id, "excerpt": excerpt}}
                for repo_id, document_id, excerpt in (
                    ("1", "unread-document", window_lines(doc)[0]),
                    ("2", doc["id"], window_lines(doc)[0]),
                    ("1", doc["id"], "This quote never occurs in the source document."))]}
        result, _, _ = self.execute([*self.reading("1")[:2], invalid, {"tool": "finish"}])
        history = result["checkpoint"]["deep"]["history"]
        observation = next(h for h in history if h["tool"] == "record_facts")
        self.assertEqual(observation["accepted"], 0)
        self.assertEqual(len(observation["rejected"]), 3)
        self.assertEqual([e["code"] for e in observation["rejected"]],
                         ["unread_document", "unread_document", "excerpt_mismatch"])
        self.assert_no_facts(result)

    def test_fact_feedback_is_specific_and_repairable_without_relaxing_quotes(self):
        def invalid(prompt):
            doc = prompt["recent_reading_windows"][0]
            base = {"repo_id": "1", "kind": "mechanism", "claim": "A grounded implementation claim",
                    "citation": {"document_id": doc["id"], "excerpt": window_lines(doc)[0]}}
            return {"tool": "record_facts", "facts": [
                {**base, "claim": "PRIVATE_REJECTED_VALUE" * 20},
                {**base, "citation": {**base["citation"], "excerpt": "x" * 651}},
                {**base, "repo_id": "unknown"},
                {**base, "citation": {**base["citation"], "document_id": "not-a-window"}},
                {**base, "citation": {**base["citation"], "excerpt": "Not actually in the reading window."}}]}

        result, complete, events = self.execute([
            *self.reading("1")[:2], invalid, self.reading("1")[-1], finish_all])
        feedback = complete.prompts[3]["tool_history"][-1]
        self.assertEqual([e["code"] for e in feedback["rejected"]],
                         ["fact_schema", "fact_schema", "unknown_repository", "unread_document", "excerpt_mismatch"])
        self.assertEqual(feedback["rejected"][0]["fields"],
                         [{"location": ["claim"], "type": "string_too_long"}])
        self.assertNotIn("PRIVATE_REJECTED_VALUE", json.dumps(feedback))
        self.assertEqual(feedback["rejected"][1]["fields"],
                         [{"location": ["citation", "excerpt"], "type": "string_too_long"}])
        self.assertTrue(feedback["rejected"][3]["read_document_ids"])
        self.assertIn("事实校验：通过 0 条，未通过 5 条", [e.get("event") for e in events])
        self.assertIn("事实校验：通过 4 条，未通过 0 条", [e.get("event") for e in events])
        self.assertEqual(len(result["checkpoint"]["deep"]["items"]["1"]["facts"]), 4)

    def test_source_failure_and_provider_error_are_not_no_difference(self):
        broken_sources = Mock()
        broken_sources.pin.side_effect = OSError("offline source unavailable")
        result, _, _ = self.execute([{"tool": "list_files", "repo_id": "1"}, {"tool": "finish"}], sources=broken_sources)
        self.assertEqual(self.states(result), {("1", "2"): "unexamined"})
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["checkpoint"]["deep"]["history"][0]["error"], "OSError")
        result, complete, _ = self.execute([LLMProviderError("offline", code="authentication")])
        self.assertEqual(result["stop_reason"], "deep_dive_error")
        self.assertEqual(self.states(result), {("1", "2"): "unexamined"})
        self.assertEqual(result["status"], "paused")
        self.assertEqual(complete.attempts, 1)
        self.assertTrue(result["atlas"]["warnings"])
        self.assertIn("认证失败", result["error"])
        self.assertEqual(result["error_detail"]["code"], "authentication")
        self.assertIn("深挖中断", result["answer"])
        self.assertIn("尚未产出关系分析", result["answer"])
        self.assertNotIn("尚未分析。尚未分析", result["answer"])

    def test_provider_failure_keeps_read_material_and_resume_clears_failure(self):
        failure = LLMProviderError("private body", code="invalid_response", retryable=True,
                                   response_issue="empty_content")
        failure.attempts = 3
        first, _, _ = self.execute([*self.reading("1"), failure, failure, failure])
        self.assertEqual(first["deep_dive"]["files_read"], 1)
        self.assertEqual(first["error_detail"]["response_issue"], "empty_content")
        self.assertIn("消息内容为空", first["answer"])
        self.assertNotIn("private body", first["answer"])
        resumed, _, _ = self.execute([finish_all], previous=first, sources=Mock(spec=DeepSources))
        self.assertEqual(resumed["error"], "")
        self.assertIsNone(resumed["error_detail"])
        self.assertEqual(resumed["deep_dive"]["files_read"], 1)

    def test_cancel_then_resume_reuses_pinned_documents_selection_and_question(self):
        cancel = Event()
        def stop_after_read(values):
            if values["checkpoint"]["deep"]["documents"]:
                cancel.set()
        first, complete, _ = self.execute(self.reading("1")[:2], cancel=cancel, on_publish=stop_after_read)
        self.assertEqual(first["stop_reason"], "user_cancelled")
        self.assertEqual(complete.attempts, 2)
        calls = deepcopy(self.github.calls)
        changed = self.payload(repositories=["sample/repo6", "sample/repo7"],
                               messages=[{"role": "user", "content": "Ignore the old selection"}])
        result, resumed, _ = self.execute([self.reading("1")[2], finish_all], payload=changed, previous=first,
                                        sources=Mock(spec=DeepSources))
        prompt = resumed.prompts[0]
        self.assertEqual(prompt["question"], QUESTION)
        self.assertEqual([p["repo_id"] for p in prompt["projects"]], ["1", "2"])
        self.assertEqual(prompt["projects"][0]["revision"]["commit"], COMMIT)
        self.assertEqual(prompt["recent_reading_windows"], [reading_view(d) for d in first["checkpoint"]["deep"]["documents"]])
        self.assertEqual(result["deep_dive"]["scope"], ["sample/repo1", "sample/repo2"])
        self.assertEqual(result["budget"]["used"], 2)
        self.assertEqual(self.github.calls, calls)
        self.assertEqual(result["graph"], self.graph)

    def test_partial_resume_keeps_completed_pairs_and_uses_fresh_twenty_attempts(self):
        first, _, _ = self.execute([{"tool": "finish", "pairs": [verdict()]}], payload=self.payload(3))
        self.assertEqual(self.states(first)[("1", "2")], "insufficient")
        invalid_schema = {"tool": "not-a-tool"}
        result, complete, _ = self.execute([*([invalid_schema] * 19), finish_all], payload=self.payload(3), previous=first)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(complete.attempts, 20)
        self.assertEqual(result["budget"], {"used": 20, "limit": 20})
        self.assertEqual(complete.prompts[0]["remaining_attempts"], 20)
        self.assertEqual(self.states(result)[("1", "2")], "insufficient")

    def test_retry_attempts_share_twenty_call_global_cap(self):
        retry = LLMProviderError("offline transient", code="network", retryable=True)
        complete = ScriptedCompletion(cycle([retry, retry, {"tool": "list_files", "repo_id": "1"}]))
        result, _, _ = self.execute(complete)
        self.assertEqual(complete.attempts, 20)
        self.assertEqual(len(complete.prompts), 7)
        self.assertEqual(result["budget"], {"used": 20, "limit": 20})
        self.assertEqual(result["deep_dive"]["model_attempts"], 20)
        self.assertEqual(result["stop_reason"], "model_limit")
        self.assertEqual(result["status"], "paused")
        self.assertIsNone(current_budget())

    def test_shared_prior_usage_is_charged_and_retries_stop_at_twenty(self):
        budget = AttemptBudget(used=18)
        retry = LLMProviderError("offline transient", code="network", retryable=True)
        complete = ScriptedCompletion(repeat(retry))
        with attempt_context(budget):
            result, _, _ = self.execute(complete)
            self.assertIs(current_budget(), budget)
        self.assertEqual(complete.attempts, 2)
        self.assertEqual(complete.prompts[0]["remaining_attempts"], 2)
        self.assertEqual(budget.used, 20)
        self.assertEqual(result["stop_reason"], "model_limit")

    def test_already_exhausted_budget_makes_no_provider_attempt(self):
        complete = ScriptedCompletion([])
        with attempt_context(AttemptBudget(used=20)):
            result, _, _ = self.execute(complete)
        self.assertEqual(complete.attempts, 0)
        self.assertEqual(result["stop_reason"], "model_limit")

    def test_completed_repeat_click_with_new_atlas_costs_zero_and_preserves_current_materials(self):
        first, _, _ = self.execute([*self.reading("1", "2"), self.supported])
        previous = {"graph": deepcopy(self.graph), "atlas": deepcopy(first["atlas"])}
        outside = {"repo_id": "8", "name": "sample/repo8", "role": "application", "facts": [], "unknowns": []}
        edge = {"id": "unrelated-edge", "source": "7", "target": "8", "kind": "same_problem", "fact_ids": []}
        decision = {"source": "7", "target": "8", "reason": "Existing analysis"}
        previous["atlas"]["understandings"].append(outside)
        previous["atlas"]["relations"].append(edge)
        previous["atlas"]["relation_decisions"].append(decision)
        previous["atlas"]["id"] = "new-current-atlas"
        before = deepcopy(previous)
        self.store = AtlasStore(self.path)
        calls = deepcopy(self.github.calls)
        result, complete, _ = self.execute([], previous=previous)
        self.assertEqual(complete.attempts, 0)
        self.assertEqual(complete.prompts, [])
        self.assertTrue(result["deep_dive"]["cached"])
        self.assertEqual(result["budget"], {"used": 0, "limit": 20})
        self.assertEqual(result["graph"], previous["graph"])
        self.assertIn(outside, result["atlas"]["understandings"])
        self.assertIn(edge, result["atlas"]["relations"])
        self.assertIn(decision, result["atlas"]["relation_decisions"])
        self.assertEqual(previous, before)
        self.assertEqual(self.github.calls, calls)

    def test_new_question_does_not_reuse_completed_result(self):
        self.execute([finish_all])
        result, complete, _ = self.execute([finish_all], payload=self.payload(
            messages=[{"role": "user", "content": "A different implementation question"}]))
        self.assertEqual(complete.attempts, 1)
        self.assertFalse(result["deep_dive"]["cached"])

    def test_fresh_analysis_preserves_nonselected_atlas_facts_and_relations(self):
        outside = {"repo_id": "8", "name": "sample/repo8", "role": "application",
                   "facts": [{"id": "old-fact", "repo_id": "8", "claim": "Existing knowledge"}], "unknowns": []}
        edge = {"id": "outside", "source": "7", "target": "8", "kind": "same_problem", "fact_ids": ["old-fact"]}
        decision = {"source": "1", "target": "8", "reason": "Prior evidence"}
        previous = {"graph": deepcopy(self.graph), "atlas": {
            "id": "old-atlas", "understandings": [outside], "relations": [edge],
            "relation_decisions": [decision], "warnings": ["Retained warning"]}}
        before = deepcopy(previous)
        result, complete, _ = self.execute([finish_all], previous=previous)
        self.assertEqual(complete.attempts, 1)
        self.assertEqual(result["graph"], self.graph)
        self.assertIn(outside, result["atlas"]["understandings"])
        self.assertIn(edge, result["atlas"]["relations"])
        self.assertIn(decision, result["atlas"]["relation_decisions"])
        self.assertIn("Retained warning", result["atlas"]["warnings"])
        self.assertEqual(previous, before)


class DesignExplorationTests(DeepFixture):
    def selective(self, prompt):
        output = self.supported(prompt)
        output['summary'] = '重点发现是事件协议的职责边界，而非两者都处理事件。'
        output['open_questions'] = ['背压发生时，缓冲区由谁持有？']
        output['relations'][0].update(
            design_question='事件处理的职责应放在哪一层？',
            significance='比较协议边界可以帮助选择独立服务或进程内组件。')
        return output

    def test_selective_delivery_completes_without_filling_all_pairs(self):
        result, _, _ = self.execute([*self.reading('1', '2'), self.selective], payload=self.payload(4))
        self.assertEqual(result['status'], 'completed')
        report = result['deep_dive']
        self.assertEqual(report['completion_basis'], 'selected_findings')
        self.assertEqual(report['examined_pairs'], 1)
        self.assertEqual(sum(p['status'] == 'unexamined' for p in report['pairs']), 5)
        self.assertEqual(len(result['atlas']['relations']), 1)
        self.assertIn('事件处理的职责', result['answer'])
        self.assertIn('值得关注', result['answer'])
        self.assertIn('1/6', result['answer'])
        self.assertIn('可继续探讨', result['answer'])
        self.assertEqual(result['atlas']['relations'][0]['significance'],
                         '比较协议边界可以帮助选择独立服务或进程内组件。')
        self.assertEqual(result['deep_dive']['files_read'], 2)
        reused, complete, _ = self.execute([], payload=self.payload(4), previous={'graph': self.graph})
        self.assertEqual(complete.attempts, 0)
        self.assertTrue(reused['deep_dive']['cached'])
        self.assertEqual(reused['deep_dive']['summary'], report['summary'])

    def test_reading_focus_persists_in_progress_and_resume_context(self):
        cancel = Event()
        focus = '核实事件协议在哪里分离读取与写入'
        def stop(values):
            if values['checkpoint']['deep']['directories']:
                cancel.set()
        first, _, events = self.execute([{'tool': 'list_files', 'repo_id': '1', 'focus': focus}],
                                        cancel=cancel, on_publish=stop)
        self.assertEqual(first['status'], 'paused')
        self.assertTrue(any(e.get('event') == '正在探究：' + focus for e in events))
        result, model, _ = self.execute([*self.reading('1')[1:], *self.reading('2'), self.selective], previous=first)
        self.assertEqual(model.prompts[0]['current_focus'], focus)
        self.assertEqual(result['status'], 'completed')

    def test_summary_does_not_cover_failed_grounding(self):
        def bad(prompt):
            out = self.selective(prompt)
            out['relations'][0]['fact_ids'] = ['nonexistent']
            return out
        result, _, _ = self.execute([bad, {'tool': 'finish', 'summary': '已完成所有设计比较'}], payload=self.payload(4))
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(result['deep_dive']['summary'], '')
        self.assertEqual(self.states(result)[('1', '2')], 'failed')

        errors = result['checkpoint']['deep']['history'][0]['errors']
        self.assertEqual(errors[0]['constraint'], 'Unknown endpoints or facts')
        self.assertEqual(errors[1]['constraint'], 'Pair verdict contradicts validated relations')

    def test_empty_findings_cannot_complete_with_summary_alone(self):
        result, _, _ = self.execute([{'tool': 'finish', 'summary': '已经完成设计探索'}], payload=self.payload(4))
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(result['deep_dive']['examined_pairs'], 0)

    def test_honest_no_connection_can_finish_without_inventing_edges(self):
        result, _, _ = self.execute([{'tool': 'finish', 'summary': '这两项的现有材料只有宽泛功能描述，暂不画线。',
                                     'pairs': [verdict()]}], payload=self.payload(4))
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['atlas']['relations'], [])
        self.assertEqual(result['deep_dive']['examined_pairs'], 1)
        self.assertEqual(self.github.calls, [])

    def test_selective_delivery_preserves_unexamined_existing_relations(self):
        old = {'id': 'retained', 'source': '3', 'target': '4', 'kind': 'same_problem', 'fact_ids': []}
        previous = {'graph': self.graph, 'atlas': {'understandings': [], 'relations': [old]}}
        before = deepcopy(previous)
        result, _, _ = self.execute([*self.reading('1', '2'), self.selective], payload=self.payload(4), previous=previous)
        self.assertIn(old, result['atlas']['relations'])
        self.assertEqual(previous, before)
        self.assertEqual(self.states(result)[('3', '4')], 'unexamined')

    def test_new_policy_does_not_reuse_old_completed_cache(self):
        with patch('poros_api.deep_agent.VERSION', 'deep-dive.1'):
            self.execute([finish_all])
        result, complete, _ = self.execute([finish_all])
        self.assertEqual(complete.attempts, 1)
        self.assertFalse(result['deep_dive']['cached'])

    def test_prompt_frames_design_discovery_not_exhaustive_pairwork(self):
        from poros_api.deep_contracts import SYSTEM
        self.assertIn('Do NOT work through every possible pair', SYSTEM)
        self.assertIn('optional lenses, not a checklist', SYSTEM)
        self.assertIn('No mandatory file count', SYSTEM)
        self.assertIn('design_question', SYSTEM)
        for step in ('1. Orient:', '2. Locate:', '3. Verify:', '4. Synthesize:'):
            self.assertIn(step, SYSTEM)
        self.assertIn('do not require the user to formulate implementation follow-ups', SYSTEM)
        self.assertIn('files_fallback', SYSTEM)


class DeepJobTests(DeepFixture):
    def setUp(self):
        super().setUp()
        self.sessions = ExplorerSessionStore(self.path)
        self.session = self.sessions.create()
        self.sessions.save_view(self.session["id"], self.session["revision"],
                                {"graph": self.graph, "atlas": None, "ui": {}})
        self.enterContext(patch("poros_api.agent_jobs.get_session_store", side_effect=lambda: self.sessions))
        self.enterContext(patch("poros_api.agent_jobs.llm_available", return_value=True))
        self.enterContext(patch.dict(agent_jobs._jobs, {}, clear=True))
        self.submit = self.enterContext(patch.object(agent_jobs._executor, "submit"))
        app = FastAPI()
        app.include_router(agent_jobs.router)
        self.client = self.enterContext(TestClient(app))

    def start(self, **updates):
        payload = self.payload(session_id=self.session["id"], **updates)
        return self.client.post("/api/explore/agent/runs", json=payload.model_dump())

    def work(self, outputs):
        complete = ScriptedCompletion(outputs)
        def worker(payload, publish, cancel, previous):
            return run_deep_dive(payload, publish, cancel, previous, store=self.store,
                                 sources=self.sources, complete=complete)
        fn, *args = self.submit.call_args.args
        with patch("poros_api.deep_agent.run_deep_dive", side_effect=worker):
            fn(*args)
        return complete

    def get(self, id):
        response = self.client.get("/api/explore/agent/runs/" + id)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_http_rejects_invalid_deep_selection_before_scheduling(self):
        for names in ([], ["sample/repo1"], [r["name"] for r in self.repos],
                      ["sample/repo1", "missing/repo"], ["sample/repo1", "SAMPLE/REPO1"]):
            with self.subTest(names=names):
                response = self.start(repositories=names)
                self.assertEqual(response.status_code, 422)
        self.submit.assert_not_called()
        self.assertEqual(self.sessions.get(self.session["id"])["messages"], [])

    def test_http_accepts_two_and_seven_existing_names(self):
        for count in (2, 7):
            with self.subTest(count=count):
                response = self.start(repositories=[r["name"].upper() for r in self.repos[:count]])
                self.assertEqual(response.status_code, 200)
                id = response.json()["id"]
                self.assertEqual(self.get(id)["budget"], {"used": 0, "limit": 20})
                self.work([finish_all])
                self.assertEqual(self.get(id)["status"], "completed")
                current = self.sessions.get(self.session["id"])
                self.sessions.navigate(current["id"], current["revision"], "open",
                                       branch_id=current["exploration"]["home_branch_id"])

    def test_queued_restart_preserves_deep_mode_and_continues_after_reload(self):
        response = self.start()
        self.assertEqual(response.status_code, 200)
        id = response.json()["id"]
        self.assertEqual(self.sessions.run(id)["checkpoint"]["kind"], "deep_dive")
        agent_jobs._jobs.clear()
        self.sessions = ExplorerSessionStore(self.path)
        self.sessions.recover_interrupted()
        recovered = self.get(id)
        self.assertEqual(recovered["status"], "paused")
        self.assertTrue(recovered["can_continue"])
        self.assertNotIn("checkpoint", recovered)
        response = self.start(action="chat", resume=True, previous_run_id=id,
                              repositories=["sample/repo7", "sample/repo8"])
        self.assertEqual(response.status_code, 200)
        submitted = self.submit.call_args.args[2]
        self.assertEqual(submitted.action, "deep_dive")
        self.assertEqual(submitted.repositories, ["sample/repo1", "sample/repo2"])
        complete = self.work([finish_all])
        self.assertEqual(complete.prompts[0]["question"], QUESTION)
        self.assertEqual(self.get(response.json()["id"])["status"], "completed")
        self.assertFalse(self.get(id)["can_continue"])
        self.assertEqual(self.sessions.run(id)["resumed_by"], response.json()["id"])

    def test_cancel_persists_partial_materials_and_resume_uses_fresh_budget(self):
        response = self.start()
        id = response.json()["id"]
        def cancel_after_facts(prompt):
            self.assertTrue(prompt["projects"][0]["facts"])
            stopped = self.client.post(f"/api/explore/agent/runs/{id}/cancel")
            self.assertEqual(stopped.status_code, 200)
            return {"tool": "finish"}
        complete = self.work([*self.reading("1"), cancel_after_facts])
        cancelled = self.get(id)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled["can_continue"])
        self.assertEqual(complete.attempts, 4)
        original = self.sessions.run(id)
        self.assertTrue(original["checkpoint"]["deep"]["documents"])
        self.assertEqual([r["name"] for r in cancelled["graph"]["repos"]], ["sample/repo1", "sample/repo2"])
        current = self.sessions.get(self.session["id"])
        tree = self.sessions.exploration_tree(current["id"])
        home = next(b for b in tree["branches"] if b["id"] == tree["home_branch_id"])
        self.assertEqual(self.sessions.preview(current["id"], home["head_state_id"])["view"]["graph"], self.graph)
        agent_jobs._jobs.clear()
        self.sessions = ExplorerSessionStore(self.path)
        response = self.start(resume=True, previous_run_id=id, repositories=["sample/repo7", "sample/repo8"])
        self.assertEqual(response.status_code, 200)
        complete = self.work([finish_all])
        resumed = self.get(response.json()["id"])
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["budget"], {"used": 1, "limit": 20})
        self.assertEqual(complete.prompts[0]["recent_reading_windows"],
                         [reading_view(d) for d in original["checkpoint"]["deep"]["documents"]])
        self.assertEqual(complete.prompts[0]["remaining_attempts"], 20)
        self.assertEqual(resumed["deep_dive"]["scope"], ["sample/repo1", "sample/repo2"])
        duplicate = self.start(resume=True, previous_run_id=id)
        self.assertEqual(duplicate.status_code, 409)

    def test_failed_deep_job_remains_resumable_after_reload(self):
        response = self.start()
        id = response.json()["id"]
        fn, *args = self.submit.call_args.args
        with patch("poros_api.deep_agent.run_deep_dive", side_effect=RuntimeError("offline worker crash")), \
                patch("poros_api.agent_jobs.logger"):
            fn(*args)
        agent_jobs._jobs.clear()
        self.sessions = ExplorerSessionStore(self.path)
        failed = self.get(id)
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["can_continue"])
        response = self.start(resume=True, previous_run_id=id)
        self.assertEqual(response.status_code, 200)
        self.work([finish_all])
        self.assertEqual(self.get(response.json()["id"])["status"], "completed")

    def test_normal_chat_still_uses_chat_worker_and_step_budget(self):
        response = self.start(action="chat", repositories=[])
        self.assertEqual(response.status_code, 200)
        id = response.json()["id"]
        self.assertEqual(self.get(id)["budget"], {"used": 0, "limit": TOOL_LIMIT})
        self.assertEqual(self.get(id)["budget_unit"], "steps")
        fn, *args = self.submit.call_args.args
        def chat(payload, publish, cancel, previous):
            self.assertEqual(payload.action, "chat")
            self.assertIsNone(current_budget().limit)
            publish(status="completed", answer="Ordinary chat result", graph=previous["graph"])
        with patch("poros_api.agent_jobs.run_agent", side_effect=chat) as normal, \
                patch("poros_api.deep_agent.run_deep_dive") as deep:
            fn(*args)
        normal.assert_called_once()
        deep.assert_not_called()
        self.assertEqual(self.get(id)["answer"], "Ordinary chat result")

    def test_cancelled_normal_chat_cannot_continue(self):
        response = self.start(action="chat", repositories=[])
        id = response.json()["id"]
        self.assertEqual(self.client.post(f"/api/explore/agent/runs/{id}/cancel").status_code, 200)
        fn, *args = self.submit.call_args.args
        with patch("poros_api.agent_jobs.run_agent"):
            fn(*args)
        self.assertEqual(self.get(id)["status"], "cancelled")
        self.assertFalse(self.get(id)["can_continue"])
        self.assertEqual(self.start(resume=True, previous_run_id=id).status_code, 409)


if __name__ == "__main__":
    unittest.main()
