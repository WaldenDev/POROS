"""Append-only graph versions, sharing the session transaction but not agent state."""

import hashlib
import json

from poros_api.knowledge.atlas_sources import now


def append(conn, session_id, view, label):
    current = conn.execute("SELECT graph_version_id FROM explorer_sessions WHERE id=?", (session_id,)).fetchone()[0]
    version, changed = store(conn, session_id, view, label, current)
    conn.execute("UPDATE explorer_sessions SET graph_version_id=? WHERE id=?", (version, session_id))
    return changed


def store(conn, session_id, view, label, current=None):
    """Store content without moving any session or branch cursor."""
    graph = view.get("graph")
    if graph is None:
        return None, current is not None
    snapshot = {"graph": graph, "atlas": view.get("atlas")}
    # Presentation enrichment and transport metadata must not create duplicate versions.
    identity = {"repos": [{k: v for k, v in repo.items() if k != "understanding"}
                          for repo in graph.get("repos", [])],
                "edges": graph.get("edges", []), "query": graph.get("query") or "",
                "atlas": snapshot["atlas"], "filters": {k: v for k, v in (graph.get("filters") or {}).items() if v is not None}}
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    last = conn.execute("SELECT fingerprint,payload FROM explorer_graph_versions WHERE id=? AND session_id=?", (current, session_id)).fetchone()
    if last and last[0] == fingerprint:
        return current, False
    if last:
        old = json.loads(last[1])
        old_graph = old.get("graph") or {}
        old_identity = {"repos": [{k: v for k, v in r.items() if k != "understanding"} for r in old_graph.get("repos", [])],
                        "edges": old_graph.get("edges", []), "query": old_graph.get("query") or "",
                        "atlas": old.get("atlas"), "filters": {k: v for k, v in (old_graph.get("filters") or {}).items() if v is not None}}
        if old_identity == identity:
            return current, False
    if not last and not graph.get("repos"):
        return current, False
    payload = json.dumps(snapshot, ensure_ascii=False)
    result = conn.execute("INSERT INTO explorer_graph_versions (session_id, fingerprint, payload, label, created_at, project_count, payload_bytes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (session_id, fingerprint, payload, label, now(), len(graph.get("repos", [])), len(payload.encode())))
    return result.lastrowid, True


def hydrate(conn, session):
    view = json.loads(session["view"])
    if session["graph_version_id"] is not None:
        row = conn.execute("SELECT payload FROM explorer_graph_versions WHERE id=? AND session_id=?",
                           (session["graph_version_id"], session["id"])).fetchone()
        if row is None:
            raise RuntimeError("Missing current graph version")
        view.update(json.loads(row[0]))
    return view


def compact(conn, session_id, view):
    pointer = conn.execute("SELECT graph_version_id FROM explorer_sessions WHERE id=?", (session_id,)).fetchone()[0]
    return {k: v for k, v in view.items() if k not in {"graph", "atlas"}} if pointer is not None else view


def summaries(conn, id, current=None, window=False):
    columns = "id,label,created_at,project_count AS projects"
    if not window:
        return [dict(r) for r in conn.execute(f"SELECT {columns} FROM explorer_graph_versions WHERE session_id=? ORDER BY id", (id,))]
    if current is None:
        return [dict(r) for r in conn.execute(f"SELECT {columns} FROM explorer_graph_versions WHERE session_id=? ORDER BY id DESC LIMIT 1", (id,))]
    before = conn.execute(f"SELECT {columns} FROM explorer_graph_versions WHERE session_id=? AND id<? ORDER BY id DESC LIMIT 1", (id, current)).fetchall()
    after = conn.execute(f"SELECT {columns} FROM explorer_graph_versions WHERE session_id=? AND id>=? ORDER BY id LIMIT 2", (id, current)).fetchall()
    return [dict(r) for r in before + after]
