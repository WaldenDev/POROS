"""Migration, ownership, read isolation and disaster-recovery regression tests."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from poros_api.sessions import explorer_graph_history as history
from poros_api.knowledge.atlas_store import AtlasStore
from poros_api.infra.database import connect, migrate
from poros_api.database_maintenance import backup, inspect_database, prune_cache
from poros_api.sessions.explorer_session_store import ExplorerSessionStore


def first_migration(conn):
    conn.execute("CREATE TABLE first(value TEXT)")
    conn.execute("INSERT INTO first VALUES ('preserve me')")


def broken_migration(conn):
    conn.execute("CREATE TABLE broken(value TEXT)")
    raise RuntimeError("Simulated migration failure")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite"
        self.store = ExplorerSessionStore(self.path)
        self.session = self.store.create()["id"]

    def save(self, n, sid=None):
        sid = sid or self.session
        view = {"graph": {"repos": [{"id": str(i)} for i in range(n)], "edges": []}, "atlas": None, "ui": {"draft": "draft"}}
        self.store.save_view(sid, self.store.get(sid)["revision"], view)
        return self.store.get(sid)

    def test_connection_closes_and_enforces_fk(self):
        with connect(self.path) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_cross_session_heads_and_orphan_tasks_rejected(self):
        other = self.store.create()["id"]
        saved = self.save(3, other)
        self.store.begin({"id": "run", "session_id": other, "status": "completed"}, {"role": "user", "content": "test"})
        for column, value in [("graph_version_id", saved["graph_version_id"]), ("head_run_id", "run")]:
            with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
                conn.execute(f"UPDATE explorer_sessions SET {column}=? WHERE id=?", (value, self.session))
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
            conn.execute("INSERT INTO explorer_agent_runs(id,session_id,payload,updated_at) VALUES('orphan','missing',?,'now')",
                         (json.dumps({"id": "orphan", "session_id": "missing", "status": "running"}),))

    def test_snapshot_immutable_and_cascade_delete(self):
        saved = self.save(3)
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
            conn.execute("UPDATE explorer_graph_versions SET label='modified'")
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
            conn.execute("DELETE FROM explorer_graph_versions")
        self.store.manage(self.session, saved["revision"], "delete")
        self.assertEqual(inspect_database(self.path)["tables"]["explorer_graph_versions"], 0)

    def test_metadata_window_is_readonly_and_does_not_read_payload(self):
        for n in range(1, 8):
            self.save(n)
        versions = self.store.graph_versions(self.session)
        self.store.restore_graph(self.session, 7, versions[3]["id"])

        @contextmanager
        def guarded():
            with connect(self.path, readonly=True) as conn:
                def authorize(action, table, column, db, source):
                    if action == sqlite3.SQLITE_READ and column in {"payload", "view", "messages"}:
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                conn.set_authorizer(authorize)
                yield conn

        with connect(self.path) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE explorer_sessions SET title='pending' WHERE id=?", (self.session,))
            with patch.object(self.store, "connect", guarded):
                result = self.store.graph_navigation(self.session, window=True)
        self.assertEqual([v["projects"] for v in result["versions"]], [3, 4, 5])
        self.assertEqual((result["current_position"], result["total"]), (4, 7))

    def test_compact_view_preserves_history_and_empty_graph(self):
        self.save(3)
        with connect(self.path) as conn:
            raw = json.loads(conn.execute("SELECT view FROM explorer_sessions").fetchone()[0])
        self.assertEqual(raw, {"ui": {"draft": "draft"}})
        self.save(0)
        self.assertEqual(self.store.get(self.session)["view"]["graph"]["repos"], [])
        revision = self.store.get(self.session)["revision"]
        self.store.save_view(self.session, revision, {"graph": None, "atlas": None, "ui": {}})
        self.assertIsNone(self.store.get(self.session)["view"]["graph"])
        self.assertEqual(len(self.store.graph_versions(self.session)), 2)

    def test_reader_uses_one_snapshot_during_concurrent_commit(self):
        before = self.save(2)
        original = history.hydrate
        entered = False

        def concurrent_write(conn, row):
            nonlocal entered
            if not entered:
                entered = True
                self.save(3)
            return original(conn, row)

        with patch.object(history, "hydrate", concurrent_write):
            value = self.store.get(self.session)
        self.assertEqual(value, before)
        self.assertEqual(len(self.store.get(self.session)["view"]["graph"]["repos"]), 3)

    def test_backup_and_restore_include_committed_wal_and_refuse_overwrite(self):
        saved = self.save(4)
        target = self.path.with_name("backup.sqlite")
        restored = self.path.with_name("restored.sqlite")
        with connect(self.path) as keep_wal_open:
            keep_wal_open.execute("PRAGMA wal_autocheckpoint=0")
            self.save(2)
            backup(self.path, target)
        backup(target, restored)
        reopened = ExplorerSessionStore(restored)
        self.assertEqual(reopened.get(self.session), self.store.get(self.session))
        reopened.restore_graph(self.session, 2, saved["graph_version_id"])
        self.assertEqual(len(reopened.get(self.session)["view"]["graph"]["repos"]), 4)
        with self.assertRaises(FileExistsError):
            backup(target, self.path)
        self.assertEqual(inspect_database(restored)["integrity"], ["ok"])

    def test_migrations_atomic_idempotent_and_drift_rejected(self):
        path = self.path.with_name("migrate.sqlite")
        migrate(path, "test", [first_migration])
        migrate(path, "test", [first_migration])
        with self.assertRaisesRegex(RuntimeError, "Simulated"):
            migrate(path, "test", [first_migration, broken_migration])
        with connect(path) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='broken'").fetchone())
            self.assertEqual(conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0], 1)
            conn.execute("UPDATE schema_migrations SET checksum='tampered'")
        with self.assertRaisesRegex(RuntimeError, "modified"):
            migrate(path, "test", [first_migration])
        self.assertTrue(list((path.parent / "backups").glob("migrate-before-*.sqlite")))

    def test_legacy_backfill_and_bad_ownership_rollback(self):
        path = self.path.with_name("legacy.sqlite")
        with connect(path) as conn:
            conn.execute("CREATE TABLE explorer_sessions(id TEXT PRIMARY KEY,title TEXT,messages TEXT,view TEXT,head_run_id TEXT,revision INTEGER,created_at TEXT,updated_at TEXT)")
            conn.execute("CREATE TABLE explorer_agent_runs(id TEXT PRIMARY KEY,session_id TEXT,payload TEXT,updated_at TEXT)")
            conn.execute("INSERT INTO explorer_sessions VALUES('old','title','[]',?,NULL,5,'date','date')", (json.dumps({"graph": {"repos": [{"id": "a"}]}, "ui": {"draft": "old"}}),))
            conn.execute("INSERT INTO explorer_agent_runs VALUES('r','old',?,'date')", (json.dumps({"id": "r", "session_id": "old", "status": "completed", "graph": {"repos": [{"id": "a"}, {"id": "b"}]}}),))
        backup(path, self.path.with_name("invalid.sqlite"))
        store = ExplorerSessionStore(path)
        self.assertEqual([v["projects"] for v in store.graph_versions("old")], [2, 1])
        self.assertEqual(store.get("old")["revision"], 5)
        self.assertEqual(store.get("old")["view"]["ui"]["draft"], "old")
        invalid = self.path.with_name("invalid.sqlite")
        with connect(invalid) as conn:
            conn.execute("UPDATE explorer_agent_runs SET session_id='missing'")
        with self.assertRaises(sqlite3.IntegrityError):
            ExplorerSessionStore(invalid)
        with connect(invalid) as conn:
            self.assertEqual(conn.execute("SELECT session_id FROM explorer_agent_runs").fetchone()[0], "missing")
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='schema_migrations'").fetchone())

    def test_atlas_heads_cannot_reference_other_scope(self):
        store = AtlasStore(self.path)
        store.save_map("m", "scope", {"id": "m"})
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as conn:
            conn.execute("INSERT INTO atlas_heads VALUES('wrong','m')")
        self.assertEqual(store.save_map("next", "scope", {"id": "next"})["supersedes"], "m")

    def test_cache_cleanup_defaults_to_preview_and_preserves_evidence(self):
        store = AtlasStore(self.path)
        store.save_understanding("old", {"facts": []})
        store.save_understanding("fresh", {"facts": []})
        store.snapshot({"hash": "source", "repo_id": "repo", "name": "owner/repo", "documents": [], "fetched_at": "2020-01-01"})
        store.save_map("map", "scope", {"id": "map"})
        store.save_checkpoint("checkpoint", {"stage": "understanding"})
        with connect(self.path) as conn:
            conn.execute("UPDATE atlas_understandings SET created_at='2020-01-01T00:00:00+00:00' WHERE cache_key='old'")
        preview = prune_cache(self.path, "2021-01-01")
        self.assertEqual(preview["rows"], 1)
        self.assertIsNotNone(store.understanding("old"))
        self.assertEqual(prune_cache(self.path, "2021-01-01", apply=True)["rows"], 1)
        self.assertIsNone(store.understanding("old"))
        self.assertIsNotNone(store.understanding("fresh"))
        counts = inspect_database(self.path)["tables"]
        self.assertEqual([counts[t] for t in ["atlas_sources", "atlas_maps", "atlas_checkpoints"]], [1, 1, 1])

    def test_public_app_initializes_storage_before_serving_and_fails_closed(self):
        from poros_api.public_main import app

        with patch("poros_api.public_main.AtlasStore") as atlas, \
                patch("poros_api.public_main.get_session_store") as sessions:
            with TestClient(app):
                atlas.assert_called_once_with()
                sessions.assert_called_once_with()
        with patch("poros_api.public_main.AtlasStore", side_effect=RuntimeError("migration failed")), \
                patch("poros_api.public_main.get_session_store") as sessions:
            with self.assertRaisesRegex(RuntimeError, "migration failed"), TestClient(app):
                self.fail("Server must not accept requests after failed initialization")
            sessions.assert_not_called()


if __name__ == "__main__":
    unittest.main()
