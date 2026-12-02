"""Exploration branching regressions without GitHub or model calls."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from poros_api.database import connect, migrate
from poros_api.database_migrations import explorer_v1
from poros_api.explorer_session_store import ExplorerSessionStore, SessionConflict


class BranchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "branches.sqlite"
        self.store = ExplorerSessionStore(self.path)
        self.sid = self.store.create()["id"]

    def current(self):
        return self.store.get(self.sid)

    def turn(self, label, *, status="completed"):
        record = {"id": label, "session_id": self.sid, "status": status, "answer": f"answer {label}",
                  "graph": {"repos": [{"id": label, "name": "owner/" + label}], "edges": [], "query": label},
                  "atlas": {"id": label, "understandings": [], "relations": []},
                  "checkpoint": {"version": 1, "candidate_pool": {"marker": label}}}
        self.store.begin(record, {"role": "user", "content": label}, self.current()["revision"])
        self.store.save_run(record)
        return self.current(), record

    def checkout(self, value):
        ex = value["exploration"]
        return self.store.navigate(self.sid, self.current()["revision"], "checkout",
                                   branch_id=ex["branch_id"], state_id=ex["state_id"])

    def test_abc_c1_c2_b1_restore_isolated_messages_graph_and_candidates(self):
        a, _ = self.turn("A")
        b, _ = self.turn("B")
        c, _ = self.turn("C")
        self.store.navigate(self.sid, c["revision"], "fork", title="C1")
        self.turn("C1-first")
        c1, _ = self.turn("C1-second")
        self.checkout(c)
        self.store.navigate(self.sid, self.current()["revision"], "fork", title="C2")
        c2, _ = self.turn("C2-only")
        self.checkout(b)
        b1, _ = self.turn("B1-only")  # Historical writes fork automatically.
        self.assertNotEqual(b1["exploration"]["branch_id"], b["exploration"]["branch_id"])
        expected = [(c1, ["A", "B", "C", "C1-first", "C1-second"]),
                    (c2, ["A", "B", "C", "C2-only"]), (b1, ["A", "B", "B1-only"]), (c, ["A", "B", "C"])]
        self.store = ExplorerSessionStore(self.path)
        for value, labels in expected:
            restored = self.checkout(value)
            self.assertEqual([m["content"] for m in restored["messages"] if m["role"] == "user"], labels)
            self.assertEqual(restored["view"]["graph"]["query"], labels[-1])
            context = self.store.execution_context(self.sid, restored["revision"])
            self.assertEqual(context["candidate_state"], {"marker": labels[-1]})
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM explorer_messages").fetchone()[0], 14)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(len(self.store.exploration_tree(self.sid)["branches"]), 4)

    def test_ui_edits_and_checkouts_do_not_create_nodes(self):
        a, _ = self.turn("A")
        b, _ = self.turn("B")
        total = len(self.store.exploration_tree(self.sid)["states"])
        restored = self.checkout(a)
        view = deepcopy(restored["view"])
        view["ui"] = {"draft": "typing", "selected_ids": ["A"]}
        self.store.save_view(self.sid, restored["revision"], view)
        self.checkout(b)
        self.assertEqual(len(self.store.exploration_tree(self.sid)["states"]), total)

    def test_legacy_filter_defaults_do_not_create_phantom_forks(self):
        a, _ = self.turn("A")
        self.turn("B")
        restored = self.checkout(a)
        view = deepcopy(restored["view"])
        view["graph"]["filters"] = {"min_stars": None, "language": None, "pushed_days": None}
        self.store.save_view(self.sid, restored["revision"], view)
        self.assertEqual(self.current()["exploration"], restored["exploration"])
        self.assertEqual(len(self.store.exploration_tree(self.sid)["branches"]), 1)

    def test_manual_graph_edit_keeps_full_candidate_pool(self):
        a, _ = self.turn("A")
        view = deepcopy(a["view"])
        view["graph"]["repos"] = []
        self.store.save_view(self.sid, a["revision"], view)
        result = self.current()
        self.assertEqual(result["view"]["graph"]["repos"], [])
        self.assertEqual(self.store.execution_context(self.sid, result["revision"])["candidate_state"], {"marker": "A"})

    def test_fresh_search_explicitly_drops_old_candidates(self):
        a, _ = self.turn("A")
        view = deepcopy(a["view"])
        view["graph"]["query"] = "unrelated"
        self.store.save_view(self.sid, a["revision"], view, replace_candidates=True)
        result = self.current()
        self.assertIsNone(self.store.execution_context(self.sid, result["revision"])["candidate_state"])

    def test_continue_is_bound_to_original_branch_and_result_node(self):
        paused, record = self.turn("A", status="paused")
        self.assertTrue(paused["latest_run"]["can_continue"])
        self.store.navigate(self.sid, paused["revision"], "fork", title="other")
        self.assertFalse(self.current()["latest_run"]["can_continue"])
        with self.assertRaises(SessionConflict):
            self.store.begin({**record, "id": "resume"}, {"role": "user", "content": "continue"}, resumed_from="A")
        self.assertTrue(self.checkout(paused)["latest_run"]["can_continue"])

    def test_same_graph_new_search_does_not_reuse_old_pool(self):
        a, _ = self.turn("A")
        self.store.save_view(self.sid, a["revision"], a["view"], replace_candidates=True)
        current = self.current()
        self.assertIsNone(self.store.execution_context(self.sid, current["revision"])["candidate_state"])
        self.assertEqual(current["graph_version_id"], a["graph_version_id"])
        self.assertEqual(self.checkout(a)["view"], a["view"])
        self.assertEqual(self.store.execution_context(self.sid, self.current()["revision"])["candidate_state"], {"marker": "A"})

    def test_empty_candidate_pool_is_not_replaced_by_earlier_pool(self):
        self.turn("A")
        record = {"id": "empty", "session_id": self.sid, "status": "completed", "answer": "empty pool",
                  "checkpoint": {"candidate_pool": {}}}
        self.store.begin(record, {"role": "user", "content": "new empty pool"})
        self.store.save_run(record)
        self.assertEqual(self.store.execution_context(self.sid, self.current()["revision"])["candidate_state"], {})

    def test_deep_dive_forks_and_resume_stays_in_the_branch(self):
        a, _ = self.turn("A")
        view = deepcopy(a["view"])
        view["graph"]["repos"] = [{"id": n, "name": "owner/" + n} for n in ("one", "two")]
        self.store.save_view(self.sid, a["revision"], view)
        a = self.current()
        record = {"id": "deep", "session_id": self.sid, "mode": "deep_dive", "status": "paused", "answer": "partial",
                  "graph": a["view"]["graph"], "atlas": {"id": "new-evidence"},
                  "checkpoint": {"version": 1, "kind": "deep_dive", "repositories": ["owner/one", "owner/two"]}}
        self.store.begin(record, {"role": "user", "content": "dig"}, a["revision"])
        self.store.save_run(record)
        deep = self.current()
        self.assertNotEqual(deep["exploration"]["branch_id"], a["exploration"]["branch_id"])
        self.assertEqual(deep["exploration"]["branch_title"], "研究 · one + two")
        self.assertEqual(self.checkout(a)["view"]["atlas"], a["view"]["atlas"])
        self.checkout(deep)
        resumed = {**record, "id": "continued", "answer": "done", "status": "completed", "base_state_id": deep["exploration"]["state_id"]}
        self.store.begin(resumed, {"role": "user", "content": "continue"}, self.current()["revision"], resumed_from="deep")
        self.store.save_run(resumed)
        self.assertEqual(self.current()["exploration"]["branch_id"], deep["exploration"]["branch_id"])
        self.assertEqual(len(self.store.exploration_tree(self.sid)["branches"]), 2)

    def test_branch_api_ownership_conflicts_and_delete_cascade(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from unittest.mock import patch
        from poros_api.explorer_sessions import router
        app = FastAPI()
        app.include_router(router)
        a, _ = self.turn("A")
        with patch("poros_api.explorer_sessions.get_session_store", return_value=self.store), TestClient(app) as client:
            path = f"/api/explore/sessions/{self.sid}/exploration"
            self.assertEqual(client.get(path).status_code, 200)
            self.assertEqual(client.post(path, json={"revision": 0, "action": "fork"}).status_code, 409)
            self.assertEqual(client.post(path, json={"revision": a["revision"], "action": "rename", "title": "  "}).status_code, 422)
            forked = client.post(path, json={"revision": a["revision"], "action": "fork", "title": "C1"})
            self.assertEqual(forked.status_code, 200)
            self.assertEqual(forked.json()["messages"], a["messages"])
            self.assertNotIn("candidate_state", forked.json())
            other = self.store.create()
            self.assertEqual(client.post(path, json={"revision": self.current()["revision"], "action": "checkout",
                             "branch_id": other["exploration"]["branch_id"]}).status_code, 404)
        self.store.manage(self.sid, self.current()["revision"], "delete")
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            for table in ("explorer_messages", "explorer_states", "explorer_candidate_versions", "explorer_branches", "explorer_cursors", "explorer_run_contexts"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table} WHERE session_id=?", (self.sid,)).fetchone()[0], 0)

    def test_constraints_cas_immutability_and_same_session_ownership(self):
        a, _ = self.turn("A")
        other = self.store.create()
        with self.assertRaises(KeyError):
            self.store.navigate(other["id"], other["revision"], "fork", state_id=a["exploration"]["state_id"])
        with self.assertRaises(SessionConflict):
            self.store.navigate(self.sid, 0, "fork")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as conn:
            conn.execute("UPDATE explorer_states SET label='changed' WHERE id=?", (a["exploration"]["state_id"],))
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as conn:
            conn.execute("UPDATE explorer_cursors SET state_id=? WHERE session_id=?", (a["exploration"]["state_id"], other["id"]))

    def test_late_completion_updates_own_branch_not_displayed_branch(self):
        from poros_api import explorer_branches as branches
        a, _ = self.turn("A")
        record = {"id": "working", "session_id": self.sid, "status": "running", "graph": a["view"]["graph"], "atlas": None}
        self.store.begin(record, {"role": "user", "content": "working"})
        # Exercise the storage invariant directly; v1 UI blocks switching during a run.
        with self.store.connect() as conn:
            branches.fork(conn, self.sid, a["exploration"]["state_id"], "other")
        other = self.current()
        record.update(status="completed", answer="late answer")
        self.store.save_run(record)
        after = self.current()
        self.assertEqual(after["view"], other["view"])
        self.assertEqual(after["messages"], other["messages"])
        self.assertEqual(after["exploration"], other["exploration"])
        original = self.store.navigate(self.sid, after["revision"], "checkout", branch_id=a["exploration"]["branch_id"])
        self.assertEqual(original["messages"][-1]["content"], "late answer")

    def test_migration_keeps_old_messages_and_marks_unlinked_graphs(self):
        old_path = self.path.with_name("legacy.sqlite")
        migrate(old_path, "explorer", [explorer_v1])
        sid = "legacy"
        msgs = [{"id": "r:user", "run_id": "r", "role": "user", "content": "old question"},
                {"id": "r:assistant", "run_id": "r", "role": "assistant", "content": "old answer"}]
        graph = {"repos": [{"id": "a", "name": "o/a"}], "edges": []}
        run = {"id": "r", "session_id": sid, "status": "completed", "graph": graph, "atlas": None, "answer": "old answer"}
        from poros_api import explorer_graph_history as history
        with connect(old_path) as conn:
            conn.execute("INSERT INTO explorer_sessions(id,title,messages,view,revision,created_at,updated_at) VALUES(?,?,?,?,0,'t','t')",
                         (sid, "legacy", json.dumps(msgs), '{"ui":{"draft":"kept"}}'))
            conn.execute("INSERT INTO explorer_agent_runs(id,session_id,payload,updated_at) VALUES(?,?,?,'t')", ("r", sid, json.dumps(run)))
            history.append(conn, sid, {"graph": {**graph, "query": "unknown history"}, "atlas": None}, "old")
            history.append(conn, sid, run, "current")
            conn.execute("UPDATE explorer_sessions SET head_run_id='r' WHERE id=?", (sid,))
        migrated = ExplorerSessionStore(old_path)
        current = migrated.get(sid)
        self.assertEqual(current["messages"], msgs)
        self.assertEqual(current["view"]["graph"], graph)
        self.assertEqual(current["view"]["ui"]["draft"], "kept")
        tree = migrated.exploration_tree(sid)
        archived = [s for s in tree["states"] if s["origin"] == "legacy_graph_only"]
        self.assertEqual(len(archived), 1)
        self.assertIsNone(archived[0]["parent_id"])
        self.assertEqual(ExplorerSessionStore(old_path).exploration_tree(sid), tree)


if __name__ == "__main__":
    unittest.main()
