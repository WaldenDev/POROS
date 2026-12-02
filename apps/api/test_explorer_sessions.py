import json
import sqlite3
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poros_api.explorer_session_store import ExplorerSessionStore, SessionConflict, get_session_store
from poros_api.explorer_sessions import router
from poros_api.agent_jobs import router as agent_router


class SessionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "poros.sqlite"
        self.store = ExplorerSessionStore(self.path)
        self.session = self.store.create()

    def run_record(self, id="one", status="queued"):
        return {"id": id, "session_id": self.session["id"], "status": status, "answer": "", "error": "",
                "graph": {"repos": [{"id": "1", "name": "sample/repo", "topics": ["agent"]}], "edges": []},
                "atlas": {"status": "partial", "understandings": []}, "events": ["搜索项目"],
                "checkpoint": {"version": 1, "search": {"pool": {"observations": ["private candidate"]}},
                               "tool_history": [], "analyzed": False, "messages": [{"role": "user", "content": "研究记忆"}], "filters": None}}

    def begin(self, record):
        self.store.begin(record, {"role": "user", "content": "研究记忆"})

    def test_restart_retains_map_messages_and_private_checkpoint(self):
        record = self.run_record()
        self.begin(record)
        self.store.save_run(record)
        reopened = ExplorerSessionStore(self.path)
        reopened.recover_interrupted()
        recovered = reopened.get(self.session["id"])
        self.assertEqual(recovered["view"]["graph"], record["graph"])
        self.assertEqual(len(recovered["messages"]), 2)
        self.assertEqual(recovered["latest_run"]["status"], "paused")
        self.assertTrue(recovered["latest_run"]["can_continue"])
        self.assertNotIn("checkpoint", recovered["latest_run"])
        self.assertEqual(reopened.run("one")["checkpoint"], record["checkpoint"])
        reopened.recover_interrupted()
        self.assertEqual(len(reopened.get(self.session["id"])["messages"]), 2)

    def test_obtaining_store_does_not_recover_a_live_task(self):
        record = self.run_record(status="running")
        self.begin(record)
        with patch("poros_api.explorer_session_store.ExplorerSessionStore", return_value=self.store):
            observed = get_session_store.__wrapped__().run(record["id"])
        self.assertEqual(observed["status"], "running")
        self.assertEqual(len(self.store.get(self.session["id"])["messages"]), 1)

    def test_separate_process_can_recover_without_calling_models(self):
        record = self.run_record()
        self.begin(record)
        self.store.save_run(record)
        script = "from poros_api.explorer_session_store import ExplorerSessionStore; import sys,json; s=ExplorerSessionStore(sys.argv[1]); s.recover_interrupted(); print(json.dumps(s.get(sys.argv[2])))"
        output = subprocess.run([sys.executable, "-c", script, str(self.path), self.session["id"]], capture_output=True, text=True, check=True)
        value = json.loads(output.stdout)
        self.assertEqual(value["latest_run"]["status"], "paused")
        self.assertEqual(value["view"]["graph"]["repos"][0]["name"], "sample/repo")

    def test_completed_answer_is_idempotent_and_survives_recovery(self):
        record = self.run_record(status="completed")
        record["answer"] = "已有结论"
        self.begin(record)
        self.store.save_run(record)
        self.store.save_run(record)
        self.store.recover_interrupted()
        result = self.store.get(self.session["id"])
        self.assertEqual(len(result["messages"]), 2)
        self.assertEqual(result["latest_run"]["status"], "completed")

    def test_stale_view_cannot_overwrite_run_result(self):
        record = self.run_record(status="completed")
        self.begin(record)
        self.store.save_run(record)
        with self.assertRaises(SessionConflict):
            self.store.save_view(self.session["id"], 0, {"graph": None, "atlas": None, "ui": {}})
        self.assertEqual(self.store.get(self.session["id"])["view"]["graph"], record["graph"])

    def test_active_run_blocks_view_and_second_turn(self):
        record = self.run_record()
        self.begin(record)
        version = self.store.get(self.session["id"])["revision"]
        with self.assertRaises(SessionConflict):
            self.store.save_view(self.session["id"], version, self.session["view"])
        with self.assertRaises(SessionConflict):
            self.begin(self.run_record("two"))

    def test_old_worker_cannot_replace_new_head_view_or_chat(self):
        old = self.run_record(status="completed")
        self.begin(old)
        self.store.save_run(old)
        new = self.run_record("two", "completed")
        new.update(graph={"repos": [], "edges": []}, answer="新答案")
        self.begin(new)
        self.store.save_run(new)
        before = self.store.get(self.session["id"])
        old["answer"] = "过期答案"
        self.store.save_run(old)
        self.assertEqual(self.store.get(self.session["id"]), before)

    def test_continuation_claim_is_durable_and_transactional(self):
        old = self.run_record(status="paused")
        self.begin(old)
        self.store.save_run(old)
        new = self.run_record("two", "completed")
        self.store.begin(new, {"role": "user", "content": "继续"}, resumed_from="one")
        self.assertEqual(ExplorerSessionStore(self.path).run("one")["resumed_by"], "two")
        count = len(self.store.get(self.session["id"])["messages"])
        with self.assertRaises(SessionConflict):
            self.store.begin(self.run_record("three"), {"role": "user", "content": "继续"}, resumed_from="one")
        self.assertIsNone(self.store.run("three"))
        self.assertEqual(len(self.store.get(self.session["id"])["messages"]), count)

    def test_session_views_are_isolated(self):
        second = self.store.create()
        view = {"graph": {"repos": [], "edges": []}, "atlas": None, "ui": {"draft": "草稿", "starChoice": "1000"}}
        self.store.save_view(self.session["id"], 0, view)
        self.assertEqual(self.store.get(self.session["id"])["view"], view)
        self.assertEqual(self.store.get(second["id"])["view"]["ui"], {})

    def test_http_contract_rejects_invalid_snapshot_and_exposes_conflict(self):
        app = FastAPI()
        app.include_router(router)
        with patch("poros_api.explorer_sessions.get_session_store", return_value=self.store), TestClient(app) as client:
            endpoint = f"/api/explore/sessions/{self.session['id']}/view"
            self.assertEqual(client.post(endpoint, json={"revision": 0, "view": {"graph": {"repos": "bad", "edges": []}}}).status_code, 422)
            value = {"revision": 0, "view": {"graph": {"repos": [], "edges": []}, "ui": {"starChoice": "5000"}}}
            self.assertEqual(client.post(endpoint, json=value).status_code, 200)
            self.assertEqual(client.post(endpoint, json=value).status_code, 409)
            saved = client.get(f"/api/explore/sessions/{self.session['id']}").json()
            self.assertEqual(saved["view"]["ui"]["starChoice"], "5000")

    def test_legacy_database_migrates_without_losing_sessions(self):
        legacy = self.path.parent / "legacy.sqlite"
        with sqlite3.connect(legacy) as conn:
            conn.execute("CREATE TABLE explorer_sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, messages TEXT NOT NULL, view TEXT NOT NULL, head_run_id TEXT, revision INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            conn.execute("INSERT INTO explorer_sessions VALUES ('old', '旧会话', '[]', '{}', NULL, 2, '', '')")
        migrated = ExplorerSessionStore(legacy)
        self.assertEqual(migrated.get("old")["title"], "旧会话")
        migrated.manage("old", 2, "rename", "迁移后")
        self.assertEqual(ExplorerSessionStore(legacy).get("old")["title"], "迁移后")

    def test_rename_preserves_draft_and_survives_first_message(self):
        view = {**self.session["view"], "ui": {"draft": "不要丢掉"}}
        self.store.save_view(self.session["id"], 0, view)
        self.store.manage(self.session["id"], 1, "rename", "  自定义名称  ")
        self.assertEqual(self.store.get(self.session["id"])["view"], view)
        self.begin(self.run_record())
        self.assertEqual(self.store.get(self.session["id"])["title"], "自定义名称")

    def test_permanent_delete_removes_all_runs_without_touching_other_sessions(self):
        other = self.store.create()
        first = self.run_record(status="completed")
        self.begin(first)
        self.store.save_run(first)
        record = self.run_record("two", status="paused")
        self.begin(record)
        self.store.save_run(record)
        before = self.store.get(self.session["id"])
        self.store.manage(before["id"], before["revision"], "delete")
        self.assertIsNone(self.store.get(before["id"]))
        self.assertEqual([s["id"] for s in self.store.list()], [other["id"]])
        reopened = ExplorerSessionStore(self.path)
        reopened.save_run(record)
        reopened.recover_interrupted()
        self.assertIsNone(reopened.run("one"))
        self.assertIsNone(reopened.run("two"))
        self.assertIsNone(reopened.get(before["id"]))
        self.assertEqual(reopened.get(other["id"]), other)
        with reopened.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM explorer_sessions WHERE id=?", (before["id"],)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM explorer_agent_runs WHERE session_id=?", (before["id"],)).fetchone()[0], 0)

    def test_deleted_session_rejects_saves_new_runs_and_renames(self):
        self.store.manage(self.session["id"], 0, "delete")
        with self.assertRaises(KeyError):
            self.store.save_view(self.session["id"], 1, self.session["view"])
        with self.assertRaises(KeyError):
            self.begin(self.run_record())
        with self.assertRaises(KeyError):
            self.store.manage(self.session["id"], 1, "rename", "不可修改")

    def test_manage_rejects_active_tasks_and_stale_revisions(self):
        with self.assertRaises(SessionConflict):
            self.store.manage(self.session["id"], 9, "delete")
        self.begin(self.run_record())
        version = self.store.get(self.session["id"])["revision"]
        for action in ("delete", "rename"):
            with self.assertRaises(SessionConflict):
                self.store.manage(self.session["id"], version, action, "名称")
        self.assertIsNotNone(self.store.get(self.session["id"]))

    def test_manage_http_validates_titles_and_has_no_restore_action(self):
        app = FastAPI()
        app.include_router(router)
        with patch("poros_api.explorer_sessions.get_session_store", return_value=self.store), TestClient(app) as client:
            endpoint = f"/api/explore/sessions/{self.session['id']}"
            for title in (None, "   ", "x" * 81):
                self.assertEqual(client.post(endpoint + "/manage", json={"revision": 0, "action": "rename", "title": title}).status_code, 422)
            self.assertEqual(client.post(endpoint + "/manage", json={"revision": 0, "action": "delete"}).status_code, 200)
            self.assertEqual(client.get(endpoint).status_code, 404)
            self.assertEqual(client.get("/api/explore/sessions").json(), {"sessions": []})
            self.assertEqual(client.post(endpoint + "/manage", json={"revision": 1, "action": "restore"}).status_code, 422)
            self.assertEqual(client.get(endpoint).status_code, 404)

    def test_deleted_run_read_returns_not_found(self):
        record = self.run_record(status="completed")
        self.begin(record)
        self.store.save_run(record)
        session = self.store.get(self.session["id"])
        self.store.manage(session["id"], session["revision"], "delete")
        app = FastAPI()
        app.include_router(agent_router)
        with patch("poros_api.agent_jobs.get_session_store", return_value=self.store), TestClient(app) as client:
            self.assertEqual(client.get("/api/explore/agent/runs/one").status_code, 404)
