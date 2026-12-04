"""Append-only analysis revisions; a successful revision alone advances the scope head."""

import json
from pathlib import Path

from poros_api.knowledge.atlas_sources import now
from poros_api.config import get_settings
from poros_api.infra.database import connect, migrate
from poros_api.infra.database_migrations import atlas_v1
from poros_api.infra.project_library import ProjectLibrary


class AtlasStore:
    def __init__(self, path=None):
        self.path = Path(path or get_settings().db_path)
        migrate(self.path, "atlas", [atlas_v1])
        self.library = ProjectLibrary(self.path)

    def connect(self):
        return connect(self.path)

    def snapshot(self, snapshot):
        self.library.archive_snapshot(snapshot)
        with self.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO atlas_sources VALUES (?, ?, ?, ?)",
                (
                    snapshot["hash"],
                    snapshot["repo_id"],
                    json.dumps({k: v for k, v in snapshot.items() if k != "full_documents"}, ensure_ascii=False),
                    now(),
                ),
            )

    def record_dossier(self, item, focus, model, prompt_version):
        # Cached facts keep their original source revision, not today's permalink.
        with self.connect() as conn:
            mapped = conn.execute("SELECT 1 FROM reading_sources WHERE snapshot_hash=? LIMIT 1", (item["snapshot_hash"],)).fetchone()
            source = conn.execute("SELECT payload FROM atlas_sources WHERE hash=?", (item["snapshot_hash"],)).fetchone() if not mapped else None
        if source:
            self.library.archive_snapshot(json.loads(source[0]))
        return self.library.save_dossier(item, kind="focused" if focus.strip() else "baseline",
                                         focus=focus, model=model, prompt_version=prompt_version)

    def understanding(self, key):
        with self.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM atlas_understandings WHERE cache_key=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_understanding(self, key, value):
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO atlas_understandings VALUES (?, ?, ?)",
                (key, json.dumps(value, ensure_ascii=False), now()),
            )

    def get_map(self, key):
        with self.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM atlas_maps WHERE id=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def checkpoint(self, key):
        with self.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM atlas_checkpoints WHERE cache_key=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_checkpoint(self, key, value):
        # Stage successes can be reused even when the overall map is incomplete.
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO atlas_checkpoints VALUES (?, ?, ?)",
                (key, json.dumps(value, ensure_ascii=False), now()),
            )

    def discard_checkpoints(self, keys):
        with self.connect() as conn:
            conn.executemany("DELETE FROM atlas_checkpoints WHERE cache_key=?", ((key,) for key in keys))

    def save_map(self, key, scope, value):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT map_id FROM atlas_heads WHERE scope=?", (scope,)
            ).fetchone()
            value = {
                **value,
                "supersedes": previous[0] if previous and previous[0] != key else None,
            }
            conn.execute(
                "INSERT OR IGNORE INTO atlas_maps VALUES (?, ?, ?, ?)",
                (key, scope, json.dumps(value, ensure_ascii=False), now()),
            )
            conn.execute(
                "INSERT OR REPLACE INTO atlas_heads VALUES (?, ?)", (scope, key)
            )
        return value

    def save_partial(self, value):
        """Persist a request's incomplete outcome without advancing any head."""
        with self.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO atlas_maps VALUES (?, ?, ?, ?)",
                (
                    value["id"],
                    value["scope"],
                    json.dumps(value, ensure_ascii=False),
                    now(),
                ),
            )

    def history(self, scope):
        with self.connect() as conn:
            return [
                {"id": row[0], "created_at": row[1]}
                for row in conn.execute(
                    "SELECT id, created_at FROM atlas_maps WHERE scope=? ORDER BY created_at DESC LIMIT 20",
                    (scope,),
                )
            ]
