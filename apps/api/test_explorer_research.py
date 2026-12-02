"""Product-level research isolation and read-only historical preview."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import json
from threading import Event
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poros_api.explorer_session_store import ExplorerSessionStore, SessionConflict
from poros_api.explorer_sessions import router
from poros_api.database import connect, migrate
from poros_api.database_migrations import explorer_v1
from poros_api.explorer_branch_migration import explorer_v2
from poros_api.explorer_agent import AgentRequest, run_agent


class ResearchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "research.sqlite"
        self.store = ExplorerSessionStore(self.path)
        self.sid = self.store.create()["id"]

    def current(self):
        return self.store.get(self.sid)

    def turn(self, id, names=("a", "b", "c"), mode="chat"):
        graph = {"repos": [{"id": n, "name": "owner/" + n, "topics": []} for n in names], "edges": []}
        record = {"id": id, "session_id": self.sid, "status": "completed", "mode": mode,
                  "graph": graph, "answer": id, "checkpoint": {"version": 1, "kind": mode,
                  "repositories": [r["name"] for r in graph["repos"]], "candidate_pool": {"marker": id}}}
        self.store.begin(record, {"role": "user", "content": id}, self.current()["revision"])
        self.store.save_run(record)
        return self.current()

    def test_preview_is_read_only_and_ownership_checked(self):
        a = self.turn("A")
        b = self.turn("B", ("a", "b"))
        app = FastAPI()
        app.include_router(router)
        with patch("poros_api.explorer_sessions.get_session_store", return_value=self.store), TestClient(app) as client:
            path = f"/api/explore/sessions/{self.sid}/states/{a['exploration']['state_id']}"
            preview = client.get(path)
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(len(preview.json()["view"]["graph"]["repos"]), 3)
            self.assertEqual(self.current(), b)
            other = self.store.create()["id"]
            self.assertEqual(client.get(path.replace(self.sid, other)).status_code, 404)

    def test_old_state_research_preserves_future_and_has_no_parent_pool(self):
        a = self.turn("A")
        b = self.turn("B")
        research = self.store.navigate(self.sid, b["revision"], "research", state_id=a["exploration"]["state_id"],
                                       repositories=["owner/a", "owner/b"])
        self.assertEqual(research["messages"], a["messages"])
        self.assertEqual(research["exploration"]["kind"], "research")
        self.assertEqual(len(research["view"]["graph"]["repos"]), 2)
        self.assertIsNone(research["latest_run"])
        self.assertIsNone(self.store.execution_context(self.sid, research["revision"])["candidate_state"])
        main = self.store.navigate(self.sid, research["revision"], "open", branch_id=b["exploration"]["branch_id"])
        self.assertEqual(main["messages"], b["messages"])
        self.assertEqual(main["view"], b["view"])

    def test_repeat_deep_dive_and_followup_do_not_make_nested_research(self):
        self.turn("main")
        first = self.turn("deep1", ("a", "b"), "deep_dive")
        followup = self.turn("followup", ("a", "b"))
        second = self.turn("deep2", ("a", "b"), "deep_dive")
        self.assertEqual(first["exploration"]["branch_id"], followup["exploration"]["branch_id"])
        self.assertEqual(first["exploration"]["branch_id"], second["exploration"]["branch_id"])
        self.assertEqual(len(self.store.exploration_tree(self.sid)["branches"]), 2)
        self.assertEqual([m["content"] for m in second["messages"] if m["role"] == "user"], ["main", "deep1", "followup", "deep2"])

    def test_scope_cannot_be_changed_and_invalid_actions_roll_back(self):
        self.turn("main")
        current = self.turn("research", ("a", "b"), "deep_dive")
        invalid = deepcopy(current["view"])
        invalid["graph"]["repos"].pop()
        with self.assertRaises(SessionConflict):
            self.store.save_view(self.sid, current["revision"], invalid)
        with self.assertRaises(ValueError):
            self.turn("wrong", ("a", "c"), "deep_dive")
        self.assertEqual(self.current(), current)
        with self.store.connect() as conn, self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE explorer_branches SET research_scope=NULL WHERE id=?", (current["exploration"]["branch_id"],))

    def test_research_from_two_past_states_is_independent(self):
        a = self.turn("A")
        b = self.turn("B")
        c = self.turn("C")
        outputs = []
        for label, base, names in [("C1", c, ("a", "b")), ("C2", c, ("b", "c")), ("B1", b, ("a", "c"))]:
            self.store.navigate(self.sid, self.current()["revision"], "research", state_id=base["exploration"]["state_id"],
                                repositories=["owner/" + n for n in names])
            outputs.append(self.turn(label, names))
        for expected in outputs:
            reopened = self.store.navigate(self.sid, self.current()["revision"], "open", branch_id=expected["exploration"]["branch_id"])
            self.assertEqual(reopened["messages"], expected["messages"])
            self.assertEqual(reopened["view"], expected["view"])
        self.assertEqual(self.store.preview(self.sid, a["exploration"]["state_id"])["messages"], a["messages"])

    def test_v2_migration_is_additive_and_idempotent(self):
        legacy = self.path.with_name("legacy.sqlite")
        migrate(legacy, "explorer", [explorer_v1, explorer_v2])
        with connect(legacy) as conn:
            before = conn.execute("SELECT count(*) FROM explorer_states").fetchone()[0]
        for _ in range(2):
            migrated = ExplorerSessionStore(legacy)
            with migrated.connect() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM explorer_states").fetchone()[0], before)
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_tool_permissions_enforce_stage_without_model_cooperation(self):
        graph = {"repos": [{"id": n, "name": "owner/" + n, "topics": []} for n in ("a", "b")], "edges": []}
        for kind, scope, rejected in [("research", ["owner/a", "owner/b"], "search"), ("explore", [], "deep_dive")]:
            result = {}
            with self.subTest(kind=kind), patch("poros_api.explorer_agent.request_llm_json", side_effect=[
                {"tool": rejected}, {"tool": "finish", "message": "Existing evidence answer"}
            ]) as model, patch("poros_api.explorer_agent.explorer.explore") as search, \
                    patch("poros_api.deep_agent.run_deep_dive") as deep:
                run_agent(AgentRequest(messages=[{"role": "user", "content": "继续看看"}]),
                          lambda **v: result.update(v), Event(),
                          {"graph": graph, "workspace": {"kind": kind, "scope": scope}})
                self.assertNotIn(rejected, json.loads(model.call_args_list[0].args[1])["tools"])
                search.assert_not_called()
                deep.assert_not_called()
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["graph"]["repos"], graph["repos"])

    def test_research_finish_cannot_prune_fixed_scope(self):
        graph = {"repos": [{"id": n, "name": "owner/" + n, "topics": []} for n in ("a", "b")], "edges": []}
        result = {}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "finish", "selection": ["owner/a"]}, {"tool": "finish", "message": "Both retained"}
        ]):
            run_agent(AgentRequest(messages=[{"role": "user", "content": "只谈其中一个"}]),
                      lambda **v: result.update(v), Event(),
                      {"graph": graph, "workspace": {"kind": "research", "scope": ["owner/a", "owner/b"]}})
        self.assertEqual(len(result["graph"]["repos"]), 2)
        self.assertEqual(result["checkpoint"]["tool_history"][0]["tool"], "selection")
