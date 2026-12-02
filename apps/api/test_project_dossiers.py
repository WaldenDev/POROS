import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poros_api.atlas_store import AtlasStore
from poros_api.explorer_session_store import ExplorerSessionStore, SessionConflict
from poros_api.project_backfill import archived_snapshot, backfill
from poros_api.project_dossiers import dossier_view, document_view, router
from poros_api.readme_baseline import BaselineReader, ReadingBudget
from test_project_library import snapshot


class DossierTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = AtlasStore(Path(folder.name) / "test.db")
        self.sessions = ExplorerSessionStore(self.store.path)
        self.repo = {"id": "1", "name": "owner/tool", "topics": []}
        self.snap = snapshot("# A local project memory tool\n\n## Storage\nSQLite saves local notes.\n" + "Additional documentation.\n" * 90)
        self.store.snapshot(self.snap)
        self.calls = 0
        def complete(system, prompt):
            self.calls += 1
            doc = json.loads(prompt)["document"]
            return {"role": "library", "facts": [{"kind": "purpose", "claim": "A local project memory tool",
                "citation": {"document_id": doc["id"], "excerpt": "# A local project memory tool"}}], "unknowns": []}
        self.reader = BaselineReader(self.store, lambda *_: self.fail("Must use local material"), complete, "test")

    def dossier(self):
        return self.reader.read_snapshot(self.repo, self.snap, ReadingBudget())

    def session(self):
        value = self.sessions.create()
        self.sessions.save_view(value["id"], value["revision"], {
            "graph": {"repos": [deepcopy(self.repo)], "edges": [], "warnings": []}, "atlas": None, "ui": {"draft": "keep me"}})
        return self.sessions.get(value["id"])

    def test_pinned_card_and_local_paginated_source_without_network(self):
        value = self.dossier()
        view = dossier_view(self.store.library, "owner/tool", value["id"])
        self.assertEqual(view["status"], "ready")
        self.assertTrue(view["dossier"]["reading"]["complete"])
        document = view["documents"][0]
        page = document_view(self.store.library, value["id"], document["id"], 1)
        self.assertEqual(len(page["lines"]), 80)
        self.assertEqual(page["lines"][0]["text"], "# A local project memory tool")
        self.assertEqual(document_view(self.store.library, value["id"], document["id"], 81)["range"][0], 81)
        self.assertNotIn(str(self.store.library.root), json.dumps(view))

    def test_unpinned_history_never_uses_latest_dossier(self):
        self.dossier()
        self.assertEqual(dossier_view(self.store.library, "owner/tool", None)["status"], "legacy")
        with self.assertRaises(KeyError):
            dossier_view(self.store.library, "other/repo", self.dossier()["id"])

    def test_document_binding_and_range_validation(self):
        value = self.dossier()
        doc = value["reading_sources"][0]["document_version_id"]
        with self.assertRaises(KeyError):
            document_view(self.store.library, "unknown", doc, 1)
        with self.assertRaises(ValueError):
            document_view(self.store.library, value["id"], doc, 10000)

    def test_http_endpoints_keep_missing_versions_explicit(self):
        value = self.dossier()
        app = FastAPI()
        app.include_router(router)
        with patch("poros_api.project_dossiers.ProjectLibrary", return_value=self.store.library), TestClient(app) as client:
            self.assertEqual(client.get(f"/api/explore/repos/owner/tool/dossier?version={value['id']}").status_code, 200)
            self.assertEqual(client.get(f"/api/explore/repos/other/repo/dossier?version={value['id']}").status_code, 404)
            self.assertEqual(client.get("/api/explore/repos/owner/tool/dossier?version=bad").status_code, 422)

    def test_backfill_appends_once_reuses_analysis_and_preserves_old_history(self):
        original = self.session()
        first = self.sessions.graph_navigation(original["id"])["current_version_id"]
        result = backfill(original["id"], self.sessions, self.reader, lambda _: None)
        current = self.sessions.get(original["id"])
        self.assertEqual(result["projects"][0]["status"], "ready")
        self.assertEqual(current["messages"], original["messages"])
        self.assertEqual(current["view"]["ui"], original["view"]["ui"])
        self.assertEqual(len(current["view"]["graph"]["repos"]), 1)
        self.assertEqual(self.sessions.graph_navigation(original["id"])["total"], 2)
        backfill(original["id"], self.sessions, self.reader, lambda _: None)
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.sessions.graph_navigation(original["id"])["total"], 2)
        current = self.sessions.get(original["id"])
        restored = self.sessions.restore_graph(original["id"], current["revision"], first)
        self.assertNotIn("baseline_dossier_id", restored["view"]["graph"]["repos"][0])

    def test_archived_analysis_is_reusable_by_normal_network_reader(self):
        self.reader.read_snapshot(self.repo, archived_snapshot(self.store.library, self.repo), ReadingBudget())
        self.reader.read_snapshot(self.repo, self.snap, ReadingBudget())
        self.assertEqual(self.calls, 1)

    def test_backfill_failure_keeps_node_and_concurrent_changes_are_not_overwritten(self):
        original = self.session()
        self.reader.complete = lambda *_: {"bad": "schema"}
        result = backfill(original["id"], self.sessions, self.reader, lambda _: None)
        self.assertEqual(result["projects"][0]["status"], "pending")
        self.assertEqual(len(self.sessions.get(original["id"])["view"]["graph"]["repos"]), 1)
        def concurrent(_):
            current = self.sessions.get(original["id"])
            self.sessions.save_view(original["id"], current["revision"], current["view"])
        with self.assertRaises(SessionConflict):
            backfill(original["id"], self.sessions, self.reader, concurrent)

    def test_backfill_reports_corrupt_local_material_without_removing_node(self):
        from poros_api.document_files import blob_path
        original = self.session()
        doc = self.store.library.documents(self.repo["id"])[0]
        blob_path(self.store.library.root, doc["content_hash"]).write_text("corrupted test fixture")
        result = backfill(original["id"], self.sessions, self.reader, lambda _: None)
        self.assertEqual(result["projects"][0]["reason"], "source_error")
        self.assertEqual(result["projects"][0]["logical_calls"], 0)
        self.assertEqual(len(self.sessions.get(original["id"])["view"]["graph"]["repos"]), 1)


if __name__ == "__main__":
    unittest.main()
