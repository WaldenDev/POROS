import base64
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poros_api import explorer, explorer_agent
from poros_api.atlas_store import AtlasStore
from poros_api.explorer_search_intent import SearchIntent
from poros_api.graph_admission import GraphAdmission
from poros_api.readme_baseline import BaselineReader, BaselineUnavailable, ReadingBudget, reading_chunks


def graph(count=2):
    return {"repos": [{"id": str(i), "name": f"sample/repo{i}", "topics": [], "description": "Local memory tool",
                       "stars": 1000, "url": f"https://github.com/sample/repo{i}", "language": "Python", "avatar": ""}
                      for i in range(count)], "edges": [], "warnings": []}


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = AtlasStore(Path(folder.name) / "test.db")
        self.text = "# Local project memory for coding agents\n\n## Persistent storage\nSQLite stores notes for later retrieval.\n"
        self.calls = 0
        self.missing = set()
        self.reader = BaselineReader(self.store, self.fetch, self.complete, model="fake")

    def fetch(self, path, params=None):
        name = "/".join(path.split("/")[2:4])
        if path.endswith("/readme"):
            if name in self.missing:
                raise OSError("missing")
            return {"path": "README.md", "encoding": "base64", "size": len(self.text.encode()),
                    "sha": "blob", "content": base64.b64encode(self.text.encode()).decode()}
        if "/commits/" in path:
            return {"sha": "commit"}
        return {"id": name.removeprefix("sample/repo"), "full_name": name, "default_branch": "main", "description": "Metadata alone is not README analysis."}

    def complete(self, system, prompt):
        self.calls += 1
        request = json.loads(prompt)
        if "questions" in request:
            return {"questions": [{"index": i, "answered": False, "fact_ids": []}
                                  for i, _ in request["questions"]]}
        doc = request["document"]
        quote = next((line for line in doc["text"].splitlines() if len(line) >= 16), None)
        return {"role": "application", "facts": [{"kind": "purpose" if request["part"] == 1 else "mechanism",
            "claim": "A documented local memory feature", "citation": {"document_id": doc["id"], "excerpt": quote}}] if quote else [], "unknowns": []}

    def gate(self, **kwargs):
        return GraphAdmission(reader=self.reader, available=True, **kwargs)

    def test_every_published_new_node_has_readme_dossier_and_pending_is_retained(self):
        self.missing.add("sample/repo1")
        updates = []
        result = self.gate().project(graph(6), progress=lambda g, _: updates.append(deepcopy(g)))
        self.assertEqual([r["id"] for r in result["repos"]], ["0", "2", "3"])
        self.assertEqual(len(result["candidates"]), 6)
        self.assertEqual(result["admission"]["states"][1]["reason"], "readme_unavailable")
        self.assertEqual(result["admission"]["states"][4]["reason"], "deferred")
        for update in updates + [result]:
            for repo in update["repos"]:
                d = self.store.library.dossier(repo["baseline_dossier_id"])
                self.assertTrue(d["reading"]["complete"])
                self.assertEqual(d["kind"], "baseline")
                self.assertEqual(d["understanding"]["repo_id"], repo["id"])

    def test_all_sections_read_and_partial_checkpoint_resumes_without_repeating_calls(self):
        self.text += "\n## Middle mechanism\n" + "SQLite writes a durable transaction.\n" * 850
        self.text += "\n## Final boundary\nOnly local users are supported.\n"
        repo = graph(1)["repos"][0]
        with self.assertRaisesRegex(BaselineUnavailable, "reading_budget"):
            self.reader.read(repo, ReadingBudget(remaining=1))
        first_calls = self.calls
        value = self.reader.read(repo, ReadingBudget())
        ranges = value["reading"]["ranges"]
        self.assertGreater(len(ranges), 1)
        self.assertEqual(self.calls, len(ranges) + 1)
        self.assertEqual(first_calls, 1)
        self.assertEqual(ranges[0][0], 1)
        self.assertEqual(ranges[-1][-1], len(self.text.splitlines()))
        self.assertTrue(all(a[1] + 1 == b[0] for a, b in zip(ranges, ranges[1:])))
        again = BaselineReader(AtlasStore(self.store.path), self.fetch, lambda *_: self.fail("Cached baseline must not call model"), model="fake")
        self.assertEqual(again.read(repo, ReadingBudget())["id"], value["id"])

    def test_oversized_readme_not_silently_truncated(self):
        with self.assertRaisesRegex(BaselineUnavailable, "readme_over_limit"):
            reading_chunks({"text": "x" * 24001})
        with self.assertRaisesRegex(BaselineUnavailable, "readme_over_limit"):
            reading_chunks({"text": "a\n" * 100000})

    def test_consolidation_budget_resumes_from_all_read_chunks(self):
        self.text += "\n## More\n" + "SQLite writes a durable transaction.\n" * 850
        count = len(reading_chunks({"text": self.text}))
        repo = graph(1)["repos"][0]
        with self.assertRaisesRegex(BaselineUnavailable, "reading_budget"):
            self.reader.read(repo, ReadingBudget(remaining=count))
        self.assertEqual(self.calls, count)
        result = self.reader.read(repo, ReadingBudget(remaining=1))
        self.assertEqual(self.calls, count + 1)
        self.assertEqual(result["reading"]["consolidation"]["version"], "dossier.consolidation.1")

    def test_consolidation_keeps_evidence_and_rejects_bad_decisions(self):
        from poros_api.dossier_consolidation import ConsolidationDraft, apply_decisions
        facts = [{"id": key, "kind": "mechanism", "claim": claim, "citation": {"excerpt": claim}}
                 for key, claim in [("a", "SQLite storage"), ("b", "SQLite storage"),
                                    ("c", "Cloud only"), ("d", "Local only")]]
        draft = ConsolidationDraft.model_validate({
            "duplicate_groups": [["a", "b"]], "conflicts": [["c", "d"]],
            "questions": [{"index": 0, "answered": True, "fact_ids": ["a"]},
                          {"index": 1, "answered": False, "fact_ids": []}],
        })
        kept, pending = apply_decisions(facts, ["Storage?", "Encryption?"], draft)
        self.assertEqual([f["id"] for f in kept], ["a", "c", "d"])
        self.assertEqual(kept[0]["citation"], facts[0]["citation"])
        self.assertEqual(len(pending), 2)
        self.assertIn("不能据此认定不支持", pending[0])
        for updates in [
            {"duplicate_groups": [["a", "missing"]]},
            {"duplicate_groups": [["c", "d"]]},
            {"questions": []},
            {"questions": [{"index": 0, "answered": True, "fact_ids": []},
                           {"index": 1, "answered": False, "fact_ids": []}]},
        ]:
            invalid = ConsolidationDraft.model_validate({**draft.model_dump(), **updates})
            with self.assertRaises(ValueError):
                apply_decisions(facts, ["Storage?", "Encryption?"], invalid)

    def test_archive_resume_reuses_fresh_fetch_chunk_checkpoints(self):
        from poros_api.project_backfill import archived_snapshot
        self.text += "\n## Other details\n" + "A persistent store keeps local notes.\n" * 800
        repo = graph(1)["repos"][0]
        with self.assertRaisesRegex(BaselineUnavailable, "reading_budget"):
            self.reader.read(repo, ReadingBudget(remaining=1))
        value = self.reader.read_snapshot(repo, archived_snapshot(self.store.library, repo), ReadingBudget())
        self.assertEqual(self.calls, len(value["reading"]["ranges"]) + 1)

    def test_section_preference_does_not_reject_readme_that_fits_line_packing(self):
        text = ("## Chapter\n" + "Details about the implementation.\n" * 400) * 10
        chunks = reading_chunks({"text": text, "start_line": 1})
        self.assertLessEqual(len(chunks), 8)
        self.assertEqual("".join(c["text"] for c in chunks), text)

    def test_bad_citation_and_missing_purpose_never_pass(self):
        def invalid(*_):
            return {"role": "application", "facts": [{"kind": "purpose", "claim": "fabricated claim",
                "citation": {"document_id": "0:readme:full", "excerpt": "This quotation does not exist in README"}}]}
        self.reader.complete = invalid
        result = self.gate().project(graph(1))
        self.assertFalse(result["repos"])
        self.assertEqual(result["admission"]["states"][0]["reason"], "invalid_citation")
        self.reader.complete = lambda *_: {"role": "application", "facts": []}
        result = self.gate().project(graph(1))
        self.assertFalse(result["repos"])
        self.assertEqual(result["admission"]["states"][0]["reason"], "insufficient_readme_evidence")
        self.reader.complete = self.complete
        self.assertEqual(len(self.gate().project(graph(1))["repos"]), 1)

    def test_cached_quotes_recompute_line_ranges_without_paid_rereading(self):
        repo = graph(1)["repos"][0]
        def complete(_, prompt):
            self.calls += 1
            doc = json.loads(prompt)["document"]
            return {"role": "library", "facts": [{"kind": "purpose", "claim": "Local memory tool",
                "citation": {"document_id": doc["id"], "excerpt": doc["text"]}}]}
        self.reader.complete = complete
        with patch.object(self.store.library, "save_dossier", side_effect=OSError("interrupted save")):
            with self.assertRaises(OSError):
                self.reader.read(repo, ReadingBudget())
        with self.store.connect() as conn:
            key, payload = conn.execute("SELECT cache_key,payload FROM atlas_checkpoints").fetchone()
        cached = json.loads(payload)
        cached["facts"][0]["citation"]["end_line"] += 1
        self.store.save_checkpoint(key, cached)
        value = self.reader.read(repo, ReadingBudget())
        citation = value["understanding"]["facts"][0]["citation"]
        self.assertEqual(citation["end_line"], len(self.text.splitlines()))
        self.assertEqual(citation["excerpt"], self.text)
        self.assertEqual(self.calls, 1)

    def test_cached_pinned_nodes_work_without_model_but_fake_or_foreign_pin_does_not(self):
        result = self.gate().project(graph(1))
        cached = GraphAdmission(reader=self.reader, available=False).project(result)
        self.assertEqual(cached["repos"], result["repos"])
        foreign = graph(2)
        foreign["repos"][1]["baseline_dossier_id"] = result["repos"][0]["baseline_dossier_id"]
        denied = GraphAdmission(reader=self.reader, available=False).project(foreign)
        self.assertFalse(denied["repos"])
        self.assertEqual(self.calls, 1)

    def test_cancellation_prevents_further_calls_and_never_admits_unread_nodes(self):
        cancel = Event()
        def progress(value, message):
            if value["admission"]["accepted"] == 1:
                cancel.set()
        result = self.gate().project(graph(3), cancel=cancel, progress=progress)
        self.assertEqual(len(result["repos"]), 1)
        self.assertEqual(self.calls, 1)

    def test_failure_retains_previous_graph_explicitly_without_claiming_new_readiness(self):
        self.missing.add("sample/repo0")
        previous = graph(2)
        result = self.gate().project(graph(1), previous=previous)
        self.assertEqual(result["repos"], previous["repos"])
        self.assertTrue(result["admission"]["retained_previous"])
        self.assertEqual(result["admission"]["accepted"], 0)

    def test_same_turn_does_not_repeat_failed_paid_attempt(self):
        self.reader.complete = lambda *_: {"wrong": "format"}
        gate = self.gate()
        first = gate.project(graph(1))
        count = gate.budget.used
        second = gate.project(graph(1))
        self.assertEqual(gate.budget.used, count)
        self.assertFalse(first["repos"] or second["repos"])

    def test_restored_pool_preserves_pins_and_deferred_edges(self):
        from poros_api.explorer_candidates import CandidatePool
        raw = graph(6)
        raw["edges"] = [{"source": "0", "target": "5", "kind": "references"}]
        ready = self.gate().project(raw)
        pool = CandidatePool(ready)
        selected = pool.select(["sample/repo0"])
        self.assertEqual(len(GraphAdmission(reader=self.reader, available=False).project(selected)["repos"]), 1)
        self.assertEqual(pool.select(["sample/repo0", "sample/repo5"])["edges"], raw["edges"])

    def test_expansion_requires_baseline_for_anchor_and_new_nodes(self):
        source = {"id": 0, "full_name": "sample/repo0", "html_url": "https://github.com/sample/repo0"}
        app = FastAPI()
        app.include_router(explorer.router)
        self.missing.add("sample/repo1")
        with patch("poros_api.graph_admission.GraphAdmission", side_effect=self.gate), \
                patch.object(explorer, "cached", return_value=source), \
                patch.object(explorer, "expand_repository", return_value=graph(2)), TestClient(app) as client:
            value = client.post("/api/explore/repos/sample/repo0/expand", json={}).json()
        self.assertEqual([r["id"] for r in value["repos"]], ["0"])
        self.assertTrue(value["repos"][0]["baseline_dossier_id"])
        self.assertEqual(len(value["candidates"]), 2)

    def test_retry_rejects_malformed_candidates_before_tools(self):
        app = FastAPI()
        app.include_router(explorer.router)
        with TestClient(app) as client, patch.object(explorer, "cached", side_effect=AssertionError("No tools")):
            for field, value in [("candidate_edges", [{}]), ("candidates", [{"id": "0", "name": None}]),
                                 ("admission", {"states": [None]}), ("edges", [42])]:
                response = client.post("/api/explore/admission", json={"graph": {**graph(1), field: value}})
                self.assertEqual(response.status_code, 422)

    def test_http_stream_publishes_only_admitted_repos_and_retry_does_not_search(self):
        from poros_api import admission_stream
        app = FastAPI()
        app.include_router(explorer.router)
        raw = graph(6)
        raw["edges"] = [{"source": "0", "target": "5", "kind": "references"}]
        with patch("poros_api.graph_admission.GraphAdmission", side_effect=self.gate), \
                patch.object(admission_stream, "GraphAdmission", side_effect=self.gate), \
                patch.object(explorer, "explore", return_value=raw) as search, TestClient(app) as client:
            response = client.post("/api/explore/search", json={"query": "memory", "stream": True})
            self.assertEqual(response.status_code, 200)
            events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
            self.assertEqual(events[-1]["kind"], "result")
            result = events[-1]["result"]
            self.assertEqual(len(result["repos"]), 4)
            self.assertFalse(result["edges"])
            for event in events:
                self.assertTrue(all(r.get("baseline_dossier_id") for r in event["result"]["repos"]))
            retry = client.post("/api/explore/admission", json={"graph": result}).json()
            self.assertEqual(len(retry["repos"]), 6)
            self.assertEqual(retry["edges"], raw["edges"])
            self.assertEqual(search.call_count, 1)

    def test_agent_search_and_followup_selection_use_gate_and_keep_full_pool(self):
        updates, state = [], {}
        def publish(**values):
            state.update(deepcopy(values))
            if values.get("graph") is not None:
                updates.append(values["graph"])
        payload = explorer_agent.AgentRequest(messages=[{"role": "user", "content": "Find project memory tools"}])
        with patch.object(explorer_agent, "GraphAdmission", side_effect=self.gate), \
                patch.object(explorer_agent, "recognize_search_intent", return_value=SearchIntent(objective="memory", queries=[{"query": "memory"}])), \
                patch.object(explorer, "explore", return_value=graph(6)), \
                patch.object(explorer_agent, "request_llm_json", side_effect=[{"tool": "search"}, {"tool": "finish", "message": "Done"}]):
            explorer_agent.run_agent(payload, publish, Event())
        self.assertEqual(len(state["graph"]["repos"]), 4)
        self.assertTrue(all(r.get("baseline_dossier_id") for value in updates for r in value["repos"]))
        previous = {"graph": state["graph"], "candidate_state": state["checkpoint"]["candidate_pool"]}
        with patch.object(explorer_agent, "GraphAdmission", side_effect=self.gate), \
                patch.object(explorer, "explore", side_effect=AssertionError("No repeat search")), \
                patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish", "selection": ["sample/repo5"], "message": "Selected"}):
            explorer_agent.run_agent(payload, publish, Event(), previous)
        self.assertEqual([r["name"] for r in state["graph"]["repos"]], ["sample/repo5"])
        self.assertTrue(state["graph"]["repos"][0]["baseline_dossier_id"])
        self.missing.add("sample/repo4")
        with patch.object(explorer_agent, "GraphAdmission", side_effect=self.gate), \
                patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish", "selection": ["sample/repo4"], "message": "All selected projects are ready"}):
            explorer_agent.run_agent(payload, publish, Event(), previous)
        self.assertEqual(state["stop_reason"], "awaiting_user")
        self.assertNotIn("All selected projects are ready", state["answer"])
        self.assertIn("未作为新节点入图", state["answer"])


if __name__ == "__main__":
    unittest.main()
