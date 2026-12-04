"""Connection ownership and atomic, component-scoped SQLite migrations."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import inspect
from pathlib import Path
import sqlite3
from uuid import uuid4


@contextmanager
def connect(path, *, readonly=False):
    path = Path(path).resolve()
    target = path.as_uri() + "?mode=ro" if readonly else str(path)
    conn = sqlite3.connect(target, uri=readonly, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def migrate(path, component, migrations):
    """Back up existing data, then commit all pending schema changes together."""
    from poros_api.database_maintenance import backup

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    expected = {i: (fn.__name__, hashlib.sha256(inspect.getsource(fn).encode()).hexdigest())
                for i, fn in enumerate(migrations, 1)}

    def pending(conn):
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
        rows = conn.execute("SELECT version, checksum FROM schema_migrations WHERE component=?", (component,)) if exists else []
        applied = {r[0]: r[1] for r in rows}
        if set(applied) != set(range(1, len(applied) + 1)):
            raise RuntimeError(f"Non-contiguous {component} migrations")
        for version, checksum in applied.items():
            if version not in expected or expected[version][1] != checksum:
                raise RuntimeError(f"Unsupported or modified {component} migration {version}")
        return [v for v in expected if v not in applied]

    with connect(path) as conn:
        todo = pending(conn)
        if not todo:
            return
        populated = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()
    if populated:
        folder = path.parent / "backups"
        folder.mkdir(mode=0o700, exist_ok=True)
        backup(path, folder / f"{path.stem}-before-{component}-{uuid4().hex[:12]}.sqlite")
    with connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        todo = pending(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            component TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL,
            checksum TEXT NOT NULL, applied_at TEXT NOT NULL, PRIMARY KEY(component,version))""")
        for version in todo:
            migrations[version - 1](conn)
            conn.execute("INSERT INTO schema_migrations VALUES (?,?,?,?,?)",
                         (component, version, *expected[version], datetime.now(timezone.utc).isoformat()))
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Foreign key violations; migration rolled back")
