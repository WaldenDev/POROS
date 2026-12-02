"""Released migrations are immutable. Add a new function for subsequent changes."""


def explorer_v1(conn):
    import hashlib
    import json

    conn.execute("""CREATE TABLE IF NOT EXISTS explorer_sessions (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, messages TEXT NOT NULL,
        view TEXT NOT NULL, head_run_id TEXT, revision INTEGER NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(explorer_sessions)")}
    for name, definition in [("deleted_at", "TEXT"), ("title_custom", "INTEGER NOT NULL DEFAULT 0"), ("graph_version_id", "INTEGER")]:
        if name not in columns:
            conn.execute(f"ALTER TABLE explorer_sessions ADD COLUMN {name} {definition}")
    conn.execute("""CREATE TABLE IF NOT EXISTS explorer_agent_runs (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS explorer_graph_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
        payload TEXT NOT NULL, label TEXT NOT NULL, created_at TEXT NOT NULL)""")
    previous_sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='explorer_graph_versions'").fetchone()

    # One-time recovery of pre-history installations, independent of future runtime helpers.
    for session in conn.execute("SELECT * FROM explorer_sessions").fetchall():
        sid = session["id"]
        last = conn.execute("SELECT max(id) FROM explorer_graph_versions WHERE session_id=?", (sid,)).fetchone()[0]
        if last:
            if session["graph_version_id"] is None:
                conn.execute("UPDATE explorer_sessions SET graph_version_id=? WHERE id=?", (last, sid))
            continue
        previous = None
        views = [(json.loads(r[0]), r[1], "历史任务结果") for r in conn.execute(
            "SELECT payload,updated_at FROM explorer_agent_runs WHERE session_id=? ORDER BY updated_at,rowid", (sid,))]
        views.append((json.loads(session["view"]), session["updated_at"], "当前图谱"))
        for view, stamp, label in views:
            graph = view.get("graph")
            if graph is None or (previous is None and not graph.get("repos")):
                continue
            snapshot = {"graph": graph, "atlas": view.get("atlas")}
            identity = {"repos": [{k: v for k, v in r.items() if k != "understanding"} for r in graph.get("repos", [])],
                        "edges": graph.get("edges", []), "query": graph.get("query") or "", "atlas": snapshot["atlas"]}
            fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if fingerprint == previous:
                continue
            cursor = conn.execute("INSERT INTO explorer_graph_versions(session_id,fingerprint,payload,label,created_at) VALUES(?,?,?,?,?)",
                                  (sid, fingerprint, json.dumps(snapshot, ensure_ascii=False), label, stamp))
            conn.execute("UPDATE explorer_sessions SET graph_version_id=? WHERE id=?", (cursor.lastrowid, sid))
            previous = fingerprint

    conn.execute("""CREATE TABLE sessions_new (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, messages TEXT NOT NULL CHECK(json_valid(messages)),
        view TEXT NOT NULL CHECK(json_valid(view)), head_run_id TEXT, revision INTEGER NOT NULL CHECK(revision>=0),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT,
        title_custom INTEGER NOT NULL DEFAULT 0, graph_version_id INTEGER,
        FOREIGN KEY(id,head_run_id) REFERENCES runs_new(session_id,id) DEFERRABLE INITIALLY DEFERRED,
        FOREIGN KEY(id,graph_version_id) REFERENCES versions_new(session_id,id) DEFERRABLE INITIALLY DEFERRED)""")
    conn.execute("""CREATE TABLE runs_new (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions_new(id) ON DELETE CASCADE,
        payload TEXT NOT NULL CHECK(json_valid(payload)), updated_at TEXT NOT NULL,
        status TEXT GENERATED ALWAYS AS (json_extract(payload,'$.status')) VIRTUAL,
        CHECK(json_extract(payload,'$.id') IS id), CHECK(json_extract(payload,'$.session_id') IS session_id),
        UNIQUE(session_id,id))""")
    conn.execute("""CREATE TABLE versions_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions_new(id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)),
        label TEXT NOT NULL, created_at TEXT NOT NULL,
        project_count INTEGER NOT NULL CHECK(project_count=coalesce(json_array_length(payload,'$.graph.repos'),0)),
        payload_bytes INTEGER NOT NULL CHECK(payload_bytes=length(cast(payload AS BLOB))),
        UNIQUE(session_id,id))""")
    conn.execute("INSERT INTO sessions_new SELECT id,title,messages,view,head_run_id,revision,created_at,updated_at,deleted_at,title_custom,graph_version_id FROM explorer_sessions")
    conn.execute("INSERT INTO runs_new(id,session_id,payload,updated_at) SELECT id,session_id,payload,updated_at FROM explorer_agent_runs")
    conn.execute("""INSERT INTO versions_new SELECT id,session_id,fingerprint,payload,label,created_at,
        coalesce(json_array_length(payload,'$.graph.repos'),0),length(cast(payload AS BLOB)) FROM explorer_graph_versions""")
    for table in ["explorer_graph_versions", "explorer_agent_runs", "explorer_sessions"]:
        conn.execute(f"DROP TABLE {table}")
    for old, new in [("sessions_new", "explorer_sessions"), ("runs_new", "explorer_agent_runs"), ("versions_new", "explorer_graph_versions")]:
        conn.execute(f"ALTER TABLE {old} RENAME TO {new}")
    if previous_sequence:
        conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='explorer_graph_versions'", (previous_sequence[0],))
    conn.execute("CREATE INDEX explorer_sessions_recent ON explorer_sessions(updated_at DESC) WHERE deleted_at IS NULL")
    conn.execute("CREATE INDEX explorer_runs_active ON explorer_agent_runs(status) WHERE status IN ('queued','running')")
    conn.execute("CREATE INDEX explorer_graph_summaries ON explorer_graph_versions(session_id,id,project_count,label,created_at)")
    conn.execute("""CREATE TRIGGER explorer_versions_immutable BEFORE UPDATE ON explorer_graph_versions
        BEGIN SELECT RAISE(ABORT,'Graph versions are immutable'); END""")
    conn.execute("""UPDATE explorer_sessions SET view=json_remove(view,'$.graph','$.atlas')
        WHERE graph_version_id IS NOT NULL""")


def atlas_v1(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS atlas_sources (
        hash TEXT PRIMARY KEY, repo_id TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS atlas_understandings (
        cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS atlas_maps (
        id TEXT PRIMARY KEY, scope TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS atlas_heads (scope TEXT PRIMARY KEY, map_id TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS atlas_checkpoints (
        cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS atlas_maps_owner ON atlas_maps(scope,id)")
    conn.execute("""CREATE TABLE atlas_heads_new (scope TEXT PRIMARY KEY, map_id TEXT NOT NULL,
        FOREIGN KEY(scope,map_id) REFERENCES atlas_maps(scope,id))""")
    conn.execute("INSERT INTO atlas_heads_new SELECT * FROM atlas_heads")
    conn.execute("DROP TABLE atlas_heads")
    conn.execute("ALTER TABLE atlas_heads_new RENAME TO atlas_heads")
    conn.execute("CREATE INDEX IF NOT EXISTS atlas_maps_scope ON atlas_maps(scope,created_at)")
    conn.execute("CREATE INDEX atlas_understandings_age ON atlas_understandings(created_at)")
