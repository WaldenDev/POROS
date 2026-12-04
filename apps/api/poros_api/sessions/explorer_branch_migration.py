"""Explorer v2: immutable exploration states with explicit branch ownership.

This released migration is self-contained; do not change it after deployment.
"""


def explorer_v2(conn):
    import hashlib
    import json
    from uuid import uuid4

    statements = [
        """CREATE TABLE explorer_messages (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES explorer_sessions(id) ON DELETE CASCADE,
            parent_id TEXT, payload TEXT NOT NULL CHECK(json_valid(payload)), UNIQUE(session_id,id),
            CHECK(id IS NOT parent_id),
            FOREIGN KEY(session_id,parent_id) REFERENCES explorer_messages(session_id,id))""",
        """CREATE TABLE explorer_candidate_versions (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES explorer_sessions(id) ON DELETE CASCADE,
            payload TEXT NOT NULL CHECK(json_valid(payload)), UNIQUE(session_id,id))""",
        """CREATE TABLE explorer_branches (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES explorer_sessions(id) ON DELETE CASCADE,
            title TEXT NOT NULL, source_state_id TEXT, head_state_id TEXT, ui TEXT NOT NULL CHECK(json_valid(ui)),
            origin TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(session_id,id),
            FOREIGN KEY(session_id,source_state_id) REFERENCES explorer_states(session_id,id),
            FOREIGN KEY(session_id,head_state_id) REFERENCES explorer_states(session_id,id))""",
        """CREATE TABLE explorer_states (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES explorer_sessions(id) ON DELETE CASCADE,
            branch_id TEXT NOT NULL, parent_id TEXT, message_tip_id TEXT, graph_version_id INTEGER,
            candidate_version_id TEXT, run_id TEXT, ui TEXT NOT NULL CHECK(json_valid(ui)),
            label TEXT NOT NULL, origin TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(session_id,id),
            CHECK(id IS NOT parent_id),
            FOREIGN KEY(session_id,branch_id) REFERENCES explorer_branches(session_id,id),
            FOREIGN KEY(session_id,parent_id) REFERENCES explorer_states(session_id,id),
            FOREIGN KEY(session_id,message_tip_id) REFERENCES explorer_messages(session_id,id),
            FOREIGN KEY(session_id,graph_version_id) REFERENCES explorer_graph_versions(session_id,id),
            FOREIGN KEY(session_id,candidate_version_id) REFERENCES explorer_candidate_versions(session_id,id),
            FOREIGN KEY(session_id,run_id) REFERENCES explorer_agent_runs(session_id,id))""",
        """CREATE TABLE explorer_cursors (
            session_id TEXT PRIMARY KEY REFERENCES explorer_sessions(id) ON DELETE CASCADE,
            branch_id TEXT NOT NULL, state_id TEXT NOT NULL,
            FOREIGN KEY(session_id,branch_id) REFERENCES explorer_branches(session_id,id),
            FOREIGN KEY(session_id,state_id) REFERENCES explorer_states(session_id,id))""",
        """CREATE TABLE explorer_run_contexts (
            run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
            base_state_id TEXT NOT NULL, user_message_id TEXT, input_ui TEXT NOT NULL CHECK(json_valid(input_ui)),
            result_state_id TEXT,
            FOREIGN KEY(session_id,run_id) REFERENCES explorer_agent_runs(session_id,id) ON DELETE CASCADE,
            FOREIGN KEY(session_id,branch_id) REFERENCES explorer_branches(session_id,id),
            FOREIGN KEY(session_id,base_state_id) REFERENCES explorer_states(session_id,id),
            FOREIGN KEY(session_id,user_message_id) REFERENCES explorer_messages(session_id,id),
            FOREIGN KEY(session_id,result_state_id) REFERENCES explorer_states(session_id,id))""",
        "CREATE INDEX explorer_states_tree ON explorer_states(session_id,parent_id)",
        "CREATE INDEX explorer_states_branch ON explorer_states(branch_id,created_at)",
        "CREATE INDEX explorer_run_branch ON explorer_run_contexts(branch_id,run_id)",
    ]
    for sql in statements:
        conn.execute(sql)
    for table in ("explorer_messages", "explorer_states", "explorer_candidate_versions"):
        conn.execute(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE ON {table} "
                     "BEGIN SELECT RAISE(ABORT,'Exploration records are immutable'); END")

    def dump(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    def candidate(sid, run):
        checkpoint = run.get("checkpoint") or {}
        pool = checkpoint.get("candidate_pool") or (checkpoint.get("search") or {}).get("pool")
        if not pool:
            return None
        payload = dump(pool)
        id = hashlib.sha256((sid + payload).encode()).hexdigest()
        conn.execute("INSERT OR IGNORE INTO explorer_candidate_versions VALUES(?,?,?)", (id, sid, payload))
        return id

    def snapshot(value):
        if not value.get("graph"):
            return None
        graph = {**value["graph"], "repos": [{k: v for k, v in r.items() if k != "understanding"}
                                              for r in value["graph"].get("repos", [])]}
        return dump({"graph": graph, "atlas": value.get("atlas")})

    for session in conn.execute("SELECT * FROM explorer_sessions").fetchall():
        sid, stamp = session["id"], session["created_at"]
        ui = json.loads(session["view"]).get("ui", {})
        branch = uuid4().hex
        conn.execute("INSERT INTO explorer_branches VALUES(?,?,?,NULL,NULL,?,?,?)",
                     (branch, sid, "原对话", dump(ui), "legacy_order", stamp))
        root = uuid4().hex
        conn.execute("INSERT INTO explorer_states VALUES(?,?,?,NULL,NULL,NULL,NULL,NULL,?,?,?,?)",
                     (root, sid, branch, "{}", "探索起点", "legacy_order", stamp))
        previous, tip = root, None
        versions = conn.execute("SELECT * FROM explorer_graph_versions WHERE session_id=? ORDER BY id", (sid,)).fetchall()
        by_snapshot = {}
        for version in versions:
            by_snapshot.setdefault(snapshot(json.loads(version["payload"])), version["id"])
        used_versions, run_states, users = set(), {}, {}
        runs = {r["id"]: (json.loads(r["payload"]), r["updated_at"]) for r in conn.execute(
            "SELECT * FROM explorer_agent_runs WHERE session_id=?", (sid,))}
        for message in json.loads(session["messages"]):
            message_id = uuid4().hex
            conn.execute("INSERT INTO explorer_messages VALUES(?,?,?,?)", (message_id, sid, tip, dump(message)))
            tip = message_id
            rid = message.get("run_id")
            if message.get("role") == "user":
                users[rid] = (tip, previous, message.get("content", ""))
                continue
            if rid not in runs:
                continue
            run, updated = runs[rid]
            graph_id = by_snapshot.get(snapshot(run))
            if graph_id is None and run.get("graph"):
                value = dump({"graph": run["graph"], "atlas": run.get("atlas")})
                cur = conn.execute("INSERT INTO explorer_graph_versions(session_id,fingerprint,payload,label,created_at,project_count,payload_bytes) VALUES(?,?,?,?,?,?,?)",
                    (sid, hashlib.sha256(value.encode()).hexdigest(), value, "旧任务产物", updated,
                     len(run["graph"].get("repos", [])), len(value.encode())))
                graph_id = cur.lastrowid
            if graph_id:
                used_versions.add(graph_id)
            node = uuid4().hex
            user_tip, base, title = users.get(rid, (None, previous, "旧任务"))
            state_ui = {"selected_ids": [r["id"] for r in (run.get("checkpoint") or {}).get("deep", {}).get("repositories", [])]}
            conn.execute("INSERT INTO explorer_states VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (node, sid, branch, previous, tip, graph_id, candidate(sid, run), rid, dump(state_ui),
                 title[:80] or "旧任务", "legacy_order", updated))
            conn.execute("INSERT OR IGNORE INTO explorer_run_contexts VALUES(?,?,?,?,?,?,?)",
                         (rid, sid, branch, base, user_tip, dump(state_ui), node))
            previous = node
            run_states[rid] = node
        # Preserve the exact pre-migration display, even when its graph and chat had diverged.
        head = conn.execute("SELECT * FROM explorer_states WHERE id=?", (previous,)).fetchone()
        graph_id = session["graph_version_id"]
        if head["graph_version_id"] != graph_id or head["message_tip_id"] != tip or head["run_id"] != session["head_run_id"]:
            node = uuid4().hex
            run = runs.get(session["head_run_id"], ({}, ""))[0]
            matched = snapshot(run) == snapshot(json.loads(next((v["payload"] for v in versions if v["id"] == graph_id), "{}")))
            conn.execute("INSERT INTO explorer_states VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (node, sid, branch, previous, tip, graph_id, candidate(sid, run) if matched else None,
                          session["head_run_id"], dump(ui), "迁移前当前视图", "legacy_mixed", session["updated_at"]))
            previous = node
        conn.execute("UPDATE explorer_branches SET head_state_id=? WHERE id=?", (previous, branch))
        conn.execute("INSERT INTO explorer_cursors VALUES(?,?,?)", (sid, branch, previous))
        if graph_id:
            used_versions.add(graph_id)
        unmatched = [v for v in versions if v["id"] not in used_versions]
        if unmatched:
            archive = uuid4().hex
            conn.execute("INSERT INTO explorer_branches VALUES(?,?,?,NULL,NULL,'{}',?,?)",
                         (archive, sid, "旧图谱档案", "legacy_archive", stamp))
            for version in unmatched:
                node = uuid4().hex
                conn.execute("INSERT INTO explorer_states VALUES(?,?,?,NULL,NULL,?,NULL,NULL,'{}',?,?,?)",
                             (node, sid, archive, version["id"], version["label"], "legacy_graph_only", version["created_at"]))
            conn.execute("UPDATE explorer_branches SET head_state_id=? WHERE id=?", (node, archive))
