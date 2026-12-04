"""Offline-safe inspection, consistent backup and restore-to-new-file commands."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import shutil
from uuid import uuid4

from poros_api.infra.database import connect
from poros_api.infra.document_files import document_root, read_blob, write_blob


def document_inventory(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='document_blobs'").fetchone():
        return []
    return [dict(r) for r in conn.execute("SELECT hash,bytes FROM document_blobs")]


def inspect_database(path):
    path = Path(path)
    with connect(path, readonly=True) as conn:
        conn.execute("BEGIN")
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        counts = {name: conn.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
                  for name in tables}
        result = {"integrity": [r[0] for r in conn.execute("PRAGMA integrity_check")],
                  "foreign_key_errors": [list(r) for r in conn.execute("PRAGMA foreign_key_check")],
                  "tables": counts,
                  "page_bytes": conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0],
                  "free_pages": conn.execute("PRAGMA freelist_count").fetchone()[0]}
        if "schema_migrations" in tables:
            result["migrations"] = [dict(r) for r in conn.execute("SELECT component,version,name,applied_at FROM schema_migrations ORDER BY component,version")]
        result["payload_bytes"] = {}
        for table, column in [("explorer_sessions", "view"), ("explorer_agent_runs", "payload"),
                              ("explorer_graph_versions", "payload"), ("atlas_understandings", "payload")]:
            if table in tables:
                result["payload_bytes"][table] = conn.execute(f"SELECT coalesce(sum(length(cast({column} AS BLOB))),0) FROM {table}").fetchone()[0]
        inventory = document_inventory(conn)
        result["documents"] = {"files": len(inventory), "bytes": sum(r["bytes"] for r in inventory), "errors": []}
        for doc in inventory:
            try:
                content = read_blob(document_root(path), doc["hash"])
                if len(content.encode()) != doc["bytes"]:
                    raise ValueError("Document size mismatch")
            except (OSError, ValueError) as exc:
                result["documents"]["errors"].append({"hash": doc["hash"], "error": type(exc).__name__})
    result["file_bytes"] = path.stat().st_size
    wal = Path(str(path) + "-wal")
    result["wal_bytes"] = wal.stat().st_size if wal.exists() else 0
    return result


def backup(source, destination):
    """Use SQLite backup, not a file copy that could omit committed WAL pages."""
    destination = Path(destination).resolve()
    if destination.exists() or document_root(destination).exists():
        raise FileExistsError(destination)
    temporary = destination.with_name(destination.name + "." + uuid4().hex + ".tmp")
    temporary_documents = document_root(temporary)
    published_documents = False
    published = False
    try:
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with connect(source, readonly=True) as src:
            dst = sqlite3.connect(temporary)
            try:
                src.backup(dst)
            finally:
                dst.close()
        with connect(temporary, readonly=True) as copied:
            inventory = document_inventory(copied)
        for doc in inventory:
            content = read_blob(document_root(source), doc["hash"])
            write_blob(temporary_documents, content)
        result = inspect_database(temporary)
        if result["integrity"] != ["ok"] or result["foreign_key_errors"] or result["documents"]["errors"]:
            raise ValueError("Backup failed integrity/foreign-key verification")
        os.chmod(temporary, 0o600)
        if inventory:
            target = document_root(destination)
            target.mkdir(mode=0o700)
            published_documents = True
            for child in temporary_documents.iterdir():
                child.rename(target / child.name)
        # Exclusive publication: never replace a live database or an earlier backup.
        os.link(temporary, destination)
        published = True
        return result
    finally:
        temporary.unlink(missing_ok=True)
        shutil.rmtree(temporary_documents, ignore_errors=True)
        if published_documents and not published:
            shutil.rmtree(document_root(destination), ignore_errors=True)


def prune_cache(path, before, *, apply=False):
    """Only recomputable understanding cache; never delete evidence or history."""
    cutoff = datetime.fromisoformat(before.replace("Z", "+00:00"))
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    if cutoff > datetime.now(timezone.utc):
        raise ValueError("Cache cutoff must be in the past")
    with connect(path, readonly=not apply) as conn:
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        where = "julianday(created_at)<julianday(?)"
        row = conn.execute(f"SELECT count(*),coalesce(sum(length(cast(payload AS BLOB))),0) FROM atlas_understandings WHERE {where}", (cutoff.isoformat(),)).fetchone()
        if apply:
            conn.execute(f"DELETE FROM atlas_understandings WHERE {where}", (cutoff.isoformat(),))
        return {"applied": apply, "rows": row[0], "payload_bytes": row[1], "before": cutoff.isoformat()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["inspect", "backup", "restore", "prune-cache"])
    parser.add_argument("database", type=Path)
    parser.add_argument("destination", type=Path, nargs="?")
    parser.add_argument("--before", help="Cache age cutoff, ISO date/time; UTC when omitted")
    parser.add_argument("--apply", action="store_true", help="Actually delete eligible cache rows; default is dry run")
    args = parser.parse_args()
    if args.operation in {"backup", "restore"} and args.destination is None:
        parser.error("backup/restore requires a NEW destination path")
    if args.operation == "prune-cache":
        if args.before is None:
            parser.error("prune-cache requires --before")
        result = prune_cache(args.database, args.before, apply=args.apply)
    else:
        result = inspect_database(args.database) if args.operation == "inspect" else backup(args.database, args.destination)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
