from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poros_api.explorer_session_store import ExplorerSessionStore, SessionConflict
from poros_api.explorer_sessions import router


class GraphHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "history.sqlite"
        self.store = ExplorerSessionStore(self.path)
        self.id = self.store.create()["id"]

    def view(self, count):
        return {"graph": {"repos": [{"id": str(i), "name": f"owner/repo{i}", "topics": []} for i in range(count)],
                          "edges": [], "query": "coding"},
                "atlas": {"id": str(count), "understandings": []},
                "ui": {"draft": "保留草稿", "showTopics": True, "showLinks": False, "selected_ids": ["0", "2"]}}

    def save(self, count):
        self.store.save_view(self.id, self.store.get(self.id)["revision"], self.view(count))

    def test_restore_survives_restart_and_preserves_later_versions_and_preferences(self):
        self.save(3)
        self.save(1)
        versions = self.store.graph_versions(self.id)
        restored = self.store.restore_graph(self.id, 2, versions[0]["id"])
        self.assertEqual(len(restored["view"]["graph"]["repos"]), 3)
        self.assertEqual(restored["view"]["atlas"]["id"], "3")
        self.assertEqual(restored["view"]["ui"]["draft"], "保留草稿")
        self.assertFalse(restored["view"]["ui"]["showLinks"])
        reopened = ExplorerSessionStore(self.path)
        self.assertEqual([v["projects"] for v in reopened.graph_versions(self.id)], [3, 1])
        self.assertEqual(len(reopened.get(self.id)["view"]["graph"]["repos"]), 3)
        self.assertEqual(reopened.graph_navigation(self.id)["current_version_id"], versions[0]["id"])
        view = reopened.get(self.id)["view"]
        view["ui"]["draft"] = "历史状态下继续编辑"
        revision = reopened.save_view(self.id, restored["revision"], view)
        self.assertEqual(len(reopened.graph_versions(self.id)), 2)
        forward = reopened.restore_graph(self.id, revision, versions[1]["id"])
        self.assertEqual(len(forward["view"]["graph"]["repos"]), 1)
        self.assertEqual(len(reopened.graph_versions(self.id)), 2)

    def test_new_content_after_back_keeps_previous_future(self):
        self.save(3)
        self.save(1)
        versions = self.store.graph_versions(self.id)
        self.store.restore_graph(self.id, 2, versions[0]["id"])
        self.save(2)
        self.assertEqual([v["projects"] for v in self.store.graph_versions(self.id)], [3, 1, 2])
        self.assertEqual(self.store.graph_navigation(self.id)["current_version_id"], self.store.graph_versions(self.id)[-1]["id"])

    def test_ui_only_changes_do_not_create_versions(self):
        self.save(3)
        value = deepcopy(self.store.get(self.id)["view"])
        value["ui"].update(showTopics=False, draft="草稿变化")
        value["graph"]["repos"][0]["understanding"] = {"facts": []}
        self.store.save_view(self.id, 1, value)
        self.assertEqual(len(self.store.graph_versions(self.id)), 1)

    def test_restore_moves_chat_and_head_with_the_graph_without_deleting_future(self):
        for i, count in enumerate([3, 1]):
            record = {"id": str(i), "session_id": self.id, "status": "completed", "answer": "回答",
                      **{k: v for k, v in self.view(count).items() if k != "ui"}}
            self.store.begin(record, {"role": "user", "content": "找项目"})
            self.store.save_run(record)
        before = self.store.get(self.id)
        versions = self.store.graph_versions(self.id)
        self.assertEqual([v["projects"] for v in versions], [3, 1])
        restored = self.store.restore_graph(self.id, before["revision"], versions[0]["id"])
        self.assertEqual(restored["messages"], before["messages"][:2])
        self.assertEqual(restored["head_run_id"], "0")
        self.assertEqual(self.store.run("1")["graph"], before["view"]["graph"])

    def test_conflict_busy_and_cross_session_guards(self):
        self.save(3)
        version = self.store.graph_versions(self.id)[0]["id"]
        with self.assertRaises(SessionConflict):
            self.store.restore_graph(self.id, 0, version)
        other = self.store.create()
        with self.assertRaises(KeyError):
            self.store.restore_graph(other["id"], 0, version)
        record = {"id": "active", "session_id": self.id, "status": "running"}
        self.store.begin(record, {"role": "user", "content": "继续"})
        with self.assertRaises(SessionConflict):
            self.store.restore_graph(self.id, self.store.get(self.id)["revision"], version)

    def test_api_and_permanent_deletion(self):
        self.save(3)
        self.save(1)
        app = FastAPI()
        app.include_router(router)
        with patch("poros_api.explorer_sessions.get_session_store", return_value=self.store), TestClient(app) as client:
            versions = client.get(f"/api/explore/sessions/{self.id}/graph-history").json()["versions"]
            response = client.post(f"/api/explore/sessions/{self.id}/graph-history/restore",
                                   json={"revision": 2, "version_id": versions[0]["id"]})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()["view"]["graph"]["repos"]), 3)
            self.store.manage(self.id, response.json()["revision"], "delete")
            self.assertEqual(client.get(f"/api/explore/sessions/{self.id}/graph-history").status_code, 404)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM explorer_graph_versions").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
