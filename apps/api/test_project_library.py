import base64
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from poros_api.atlas_contracts import UnderstandingDraft
from poros_api.atlas_service import analyze_snapshots
from poros_api.atlas_sources import collect_snapshot, digest
from poros_api.atlas_store import AtlasStore
from poros_api.atlas_validation import ground_understanding
from poros_api.database import connect
from poros_api.database_maintenance import backup, inspect_database, prune_cache
from poros_api.document_files import blob_path, document_root, sections
from poros_api.project_library import ProjectLibrary


def snapshot(text, commit="abc", repo_id="1"):
    def fetch(path, params=None):
        if path.endswith("/readme"):
            return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64",
                    "size": len(text.encode()), "path": "README.md", "sha": digest(text)}
        if "/commits/" in path:
            return {"sha": commit}
        return {"id": repo_id, "full_name": "owner/tool", "default_branch": "main"}
    return collect_snapshot("owner/tool", fetch)


def understanding(snap):
    doc = snap["documents"][0]
    text = doc["text"].splitlines()[0]
    draft = UnderstandingDraft.model_validate({"repo_id": snap["repo_id"], "role": "application",
        "facts": [{"kind": "purpose", "claim": "A documented capability", "citation": {
            "document_id": doc["id"], "excerpt": text}}], "unknowns": ["Not verified in code"]})
    return ground_understanding(draft, snap)[0]


class ProjectLibraryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.store = AtlasStore(self.path)
        self.library = self.store.library
        self.text = "# A local project memory tool\n\n## Storage\nSQLite stores memory.\n\n## Recall\nSearch stored notes.\n"
        self.snap = snapshot(self.text)

    def save(self, snap=None, kind="focused", focus="memory"):
        snap = snap or self.snap
        self.store.snapshot(snap)
        return self.library.save_dossier(understanding(snap), kind=kind, focus=focus, model="test", prompt_version="test.1")

    def test_complete_archive_keeps_middle_outside_model_window(self):
        text = self.text + ("padding line " * 50 + "\n") * 40 + "## Important middle\nUNIQUE_MIDDLE\n" + ("tail line " * 50 + "\n") * 30
        snap = snapshot(text)
        self.assertNotIn("UNIQUE_MIDDLE", "".join(d["text"] for d in snap["documents"]))
        self.store.snapshot(snap)
        doc = self.library.documents("1")[0]
        self.assertEqual(doc["completeness"], "complete")
        self.assertEqual(self.library.read_document(doc["id"])["text"], text)
        with connect(self.path) as conn:
            stored = json.loads(conn.execute("SELECT payload FROM atlas_sources").fetchone()[0])
        self.assertNotIn("full_documents", stored)
        self.assertNotIn("UNIQUE_MIDDLE", json.dumps(stored))

    def test_reopen_deduplicates_files_and_versions(self):
        self.store.snapshot(self.snap)
        self.store.snapshot(self.snap)
        reopened = ProjectLibrary(self.path)
        self.assertEqual(len(reopened.documents("1")), 1)
        self.assertEqual(len(list(self.library.root.rglob("*.md"))), 1)
        self.assertEqual(reopened.read_document(reopened.documents("1")[0]["id"])["text"], self.text)

    def test_changed_commit_reuses_body_but_keeps_original_revision(self):
        first = self.save()
        second = self.save(snapshot(self.text, commit="new"))
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.library.documents("1")), 2)
        self.assertEqual(len(list(self.library.root.rglob("*.md"))), 1)
        self.assertIn("/abc/", self.library.dossier(first)["understanding"]["facts"][0]["citation"]["url"])

    def test_section_index_uses_markdown_not_code_fence_headings(self):
        text = "Title\n=====\n\n```md\n# Not a heading\n```\n\n## Real heading\nbody\n"
        indexed = sections(text)
        self.assertEqual([x["title"] for x in indexed], ["Title", "Real heading"])
        self.assertEqual(indexed[1]["start_line"], 8)
        self.store.snapshot(snapshot(text))
        doc = self.library.documents("1")[0]
        self.assertEqual(self.library.read_document(doc["id"], 8, 9)["text"], "## Real heading\nbody\n")

    def test_legacy_material_is_fragment_not_full_document(self):
        legacy = deepcopy(self.snap)
        del legacy["full_documents"]
        legacy["documents"][0]["start_line"] = 50
        self.store.snapshot(legacy)
        doc = self.library.documents("1")[0]
        self.assertEqual(doc["completeness"], "fragment")
        self.assertEqual(doc["start_line"], 50)
        with self.assertRaises(ValueError):
            self.library.read_document(doc["id"], 1, 3)

    def test_baseline_focus_and_versions_do_not_replace_each_other(self):
        baseline = self.save(kind="baseline", focus="")
        memory = self.save()
        deploy = self.save(focus="deployment")
        self.assertEqual(self.library.dossiers("1", kind="baseline")[0]["id"], baseline)
        self.assertEqual(self.library.dossiers("1", focus="memory")[0]["id"], memory)
        self.assertEqual(self.library.dossiers("1", focus="deployment")[0]["id"], deploy)
        self.assertEqual(self.save(), memory)
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
            conn.execute("UPDATE project_dossiers SET focus='changed'")

    def test_evidence_can_be_read_offline_and_cross_repo_or_fake_quote_rejected(self):
        key = self.save()
        dossier = self.library.dossier(key)
        citation = dossier["understanding"]["facts"][0]["citation"]
        text = self.library.read_document(citation["document_version_id"], citation["start_line"], citation["end_line"])["text"]
        self.assertIn(citation["excerpt"], text)
        other = snapshot(self.text, repo_id="2")
        self.store.snapshot(other)
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
            conn.execute("INSERT INTO dossier_documents VALUES (?,?,?)", (key, self.library.documents("2")[0]["id"], "1"))
        for field, value in [("repo_id", "other"), ("excerpt", "invented words")]:
            item = understanding(self.snap)
            if field == "repo_id":
                item["facts"][0][field] = value
            else:
                item["facts"][0]["citation"][field] = value
            with self.assertRaises(ValueError):
                self.library.save_dossier(item, kind="focused", focus="memory", model="test", prompt_version="test")

    def test_model_integration_and_cache_hit_register_same_dossier(self):
        def complete(*_):
            doc = self.snap["documents"][0]
            return {"repositories": [{"repo_id": "1", "role": "application", "facts": [{"kind": "purpose",
                "claim": "Local memory", "citation": {"document_id": doc["id"], "excerpt": self.text.splitlines()[0]}}], "unknowns": []}]}
        first = analyze_snapshots([self.snap], "memory", self.store, complete, model="fake")
        second = analyze_snapshots([self.snap], "memory", self.store, lambda *_: self.fail("No model on cache hit"), model="fake")
        self.assertEqual(first["understandings"], second["understandings"])
        self.assertEqual(len(self.library.dossiers("1", focus="memory")), 1)
        with connect(self.path) as conn:
            conn.execute("UPDATE atlas_understandings SET created_at='2020-01-01'")
        self.assertEqual(prune_cache(self.path, "2026-01-01", apply=True)["rows"], 1)
        self.assertIsNotNone(self.library.dossier(self.library.dossiers("1", focus="memory")[0]["id"]))

    def test_backup_restore_includes_documents_and_pinned_dossier(self):
        key = self.save()
        copy = self.path.with_name("backup.sqlite")
        restored = self.path.with_name("restored.sqlite")
        result = backup(self.path, copy)
        self.assertEqual(result["documents"]["errors"], [])
        backup(copy, restored)
        reopened = ProjectLibrary(restored)
        self.assertEqual(reopened.dossier(key), self.library.dossier(key))
        self.assertEqual(reopened.read_document(reopened.documents("1")[0]["id"])["text"], self.text)
        self.assertTrue(document_root(restored).exists())

    def test_missing_or_corrupted_documents_block_backup(self):
        self.save()
        doc = self.library.documents("1")[0]
        body = blob_path(self.library.root, doc["content_hash"])
        body.write_text("corrupted")
        self.assertEqual(len(inspect_database(self.path)["documents"]["errors"]), 1)
        destination = self.path.with_name("broken-backup.sqlite")
        with self.assertRaises(ValueError):
            backup(self.path, destination)
        self.assertFalse(destination.exists())
        self.assertFalse(document_root(destination).exists())

    def test_invalid_acquisition_is_not_archived_as_complete(self):
        snap = collect_snapshot("owner/tool", lambda path, *_: {"id": 1, "full_name": "owner/tool", "sha": "abc", "encoding": "base64", "size": 1_000_001})
        self.assertFalse(snap["full_documents"])
        self.assertTrue(snap["warnings"])

    def test_empty_document_and_hash_path_validation(self):
        self.store.snapshot(snapshot(""))
        doc = self.library.documents("1")[0]
        self.assertEqual(self.library.read_document(doc["id"])["text"], "")
        with self.assertRaises(ValueError):
            blob_path(self.library.root, "../../secret")


if __name__ == "__main__":
    unittest.main()
