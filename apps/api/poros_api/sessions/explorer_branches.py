"""Branch lineage, immutable state commits and branch-scoped task publication.

All writes use the caller's SQLite transaction. Source documents remain shared;
each state freezes references to its graph, messages and candidate snapshot.
"""

import hashlib
import json
from uuid import uuid4

from poros_api.knowledge.atlas_sources import now
from poros_api.sessions import explorer_graph_history as graphs


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def node(conn, sid, id):
    row = conn.execute("SELECT * FROM explorer_states WHERE id=? AND session_id=?", (id, sid)).fetchone()
    if row is None:
        raise KeyError("Exploration state not found")
    return dict(row)


def cursor(conn, sid):
    row = conn.execute("SELECT * FROM explorer_cursors WHERE session_id=?", (sid,)).fetchone()
    if row is None:
        raise KeyError("Exploration not found")
    return dict(row)


def branch(conn, sid, id):
    row = conn.execute("SELECT * FROM explorer_branches WHERE id=? AND session_id=?", (id, sid)).fetchone()
    if row is None:
        raise KeyError("Branch not found")
    return dict(row)


def messages(conn, sid, tip):
    rows = conn.execute("""WITH RECURSIVE chain(id,parent_id,payload,depth) AS (
        SELECT id,parent_id,payload,0 FROM explorer_messages WHERE session_id=? AND id=?
        UNION ALL SELECT m.id,m.parent_id,m.payload,c.depth+1 FROM explorer_messages m
        JOIN chain c ON m.id=c.parent_id WHERE m.session_id=?)
        SELECT payload FROM chain ORDER BY depth DESC""", (sid, tip, sid))
    return [json.loads(r[0]) for r in rows]


def add_message(conn, sid, parent, value):
    id = uuid4().hex
    conn.execute("INSERT INTO explorer_messages VALUES(?,?,?,?)", (id, sid, parent, dump(value)))
    return id


def candidate_version(conn, sid, pool):
    if pool is None:
        return None
    payload = dump(pool)
    id = hashlib.sha256((sid + payload).encode()).hexdigest()
    conn.execute("INSERT OR IGNORE INTO explorer_candidate_versions VALUES(?,?,?)", (id, sid, payload))
    return id


def candidates(conn, sid, state):
    row = conn.execute("SELECT payload FROM explorer_candidate_versions WHERE session_id=? AND id=?",
                       (sid, state["candidate_version_id"])).fetchone()
    return json.loads(row[0]) if row else None


def add_state(conn, sid, bid, parent, *, tip=None, graph=None, pool=None, run=None, ui=None, label="探索更新", origin="native"):
    id = uuid4().hex
    conn.execute("INSERT INTO explorer_states VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (id, sid, bid, parent, tip, graph, pool, run, dump(ui or {}), label[:80], origin, now()))
    conn.execute("UPDATE explorer_branches SET head_state_id=? WHERE id=? AND session_id=?", (id, bid, sid))
    return id


def initialize(conn, sid):
    bid = uuid4().hex
    conn.execute("INSERT INTO explorer_branches(id,session_id,title,source_state_id,head_state_id,ui,origin,created_at) VALUES(?,?,?,NULL,NULL,'{}',?,?)", (bid, sid, "主线", "native", now()))
    root = add_state(conn, sid, bid, None, label="探索起点")
    conn.execute("INSERT INTO explorer_cursors VALUES(?,?,?)", (sid, bid, root))


def lineage(conn, sid, tip):
    return [r[0] for r in conn.execute("""WITH RECURSIVE chain(id,parent_id,depth) AS (
        SELECT id,parent_id,0 FROM explorer_states WHERE session_id=? AND id=?
        UNION ALL SELECT s.id,s.parent_id,c.depth+1 FROM explorer_states s JOIN chain c ON s.id=c.parent_id
        WHERE s.session_id=?) SELECT id FROM chain ORDER BY depth DESC""", (sid, tip, sid))]


def activate(conn, sid, bid, state_id, *, ui=None):
    state = node(conn, sid, state_id)
    target = branch(conn, sid, bid)
    if state_id not in lineage(conn, sid, target["head_state_id"]) and not (
            target["origin"] == "legacy_archive" and state["branch_id"] == bid):
        raise ValueError("Node does not belong to this branch lineage")
    preferences = ui if ui is not None else json.loads(target["ui"] if state_id == target["head_state_id"] else state["ui"])
    conn.execute("UPDATE explorer_cursors SET branch_id=?,state_id=? WHERE session_id=?", (bid, state_id, sid))
    view = {"ui": preferences} if state["graph_version_id"] is not None else {"graph": None, "atlas": None, "ui": preferences}
    conn.execute("UPDATE explorer_sessions SET messages=?,view=?,graph_version_id=?,head_run_id=? WHERE id=?",
                 (dump(messages(conn, sid, state["message_tip_id"])), dump(view),
                  state["graph_version_id"], state["run_id"], sid))


def fork(conn, sid, base, title, *, ui=None):
    state = node(conn, sid, base)
    bid = uuid4().hex
    preferences = json.loads(state["ui"]) if ui is None else ui
    conn.execute("INSERT INTO explorer_branches(id,session_id,title,source_state_id,head_state_id,ui,origin,created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (bid, sid, title.strip()[:80] or "新分支", base, base, dump(preferences), "native", now()))
    activate(conn, sid, bid, base, ui=preferences)
    return bid


def writable_branch(conn, sid, title, ui):
    position = cursor(conn, sid)
    target = branch(conn, sid, position["branch_id"])
    if target["head_state_id"] != position["state_id"] or target["origin"] == "legacy_archive":
        position["branch_id"] = fork(conn, sid, position["state_id"], title, ui=ui)
    return position


def bind_run(conn, record, message, ui, *, resumed=False):
    sid = record["session_id"]
    if record.get("mode") == "deep_dive" and not resumed:
        from poros_api.sessions import explorer_research as research
        position = cursor(conn, sid)
        names = (record.get("checkpoint") or {}).get("repositories", [])
        scope = research.profile(conn, sid, branch(conn, sid, position["branch_id"]))["scope"]
        if scope:
            if {n.casefold() for n in scope} != {n.casefold() for n in names}:
                raise ValueError("研究项目已固定，请另建研究。")
        else:
            research.create(conn, sid, position["state_id"], names, ui=ui)
    position = writable_branch(conn, sid, message["content"][:40], ui)
    base = node(conn, sid, position["state_id"])
    tip = add_message(conn, sid, base["message_tip_id"], message)
    record.update(branch_id=position["branch_id"], base_state_id=base["id"])
    conn.execute("INSERT INTO explorer_run_contexts VALUES(?,?,?,?,?,?,NULL)",
                 (record["id"], sid, position["branch_id"], base["id"], tip, dump(ui)))
    conn.execute("UPDATE explorer_agent_runs SET payload=? WHERE id=?", (dump(record), record["id"]))


def resumable_here(conn, sid, run_id):
    position = cursor(conn, sid)
    binding = conn.execute("SELECT * FROM explorer_run_contexts WHERE run_id=? AND session_id=?", (run_id, sid)).fetchone()
    return bool(binding and binding["branch_id"] == position["branch_id"]
                and binding["result_state_id"] == position["state_id"]
                and branch(conn, sid, position["branch_id"])["head_state_id"] == position["state_id"])


def publish_run(conn, record):
    if record["status"] not in {"completed", "paused", "failed", "cancelled"}:
        return
    sid = record["session_id"]
    binding = conn.execute("SELECT * FROM explorer_run_contexts WHERE run_id=? AND session_id=?", (record["id"], sid)).fetchone()
    if binding is None:
        return
    base = node(conn, sid, binding["base_state_id"])
    previous = node(conn, sid, binding["result_state_id"]) if binding["result_state_id"] else None
    target = branch(conn, sid, binding["branch_id"])
    if target["head_state_id"] not in {base["id"], (previous or base)["id"]}:
        return
    graph = (previous or base)["graph_version_id"]
    if record.get("graph") is not None:
        graph, _ = graphs.store(conn, sid, record, "探索更新", graph)
    checkpoint = record.get("checkpoint") or {}
    pool = checkpoint.get("candidate_pool")
    if pool is None:
        pool = (checkpoint.get("search") or {}).get("pool")
    candidate_id = candidate_version(conn, sid, pool) if pool is not None else base["candidate_version_id"]
    answer = {"id": record["id"] + ":assistant", "run_id": record["id"], "role": "assistant",
              "content": record.get("answer") or record.get("error") or "本轮已停止，已有成果已保存。"}
    if previous and previous["graph_version_id"] == graph and previous["candidate_version_id"] == candidate_id:
        old = conn.execute("SELECT payload FROM explorer_messages WHERE id=?", (previous["message_tip_id"],)).fetchone()
        if old and json.loads(old[0]) == answer:
            return
    tip = add_message(conn, sid, binding["user_message_id"], answer)
    user = conn.execute("SELECT payload FROM explorer_messages WHERE id=?", (binding["user_message_id"],)).fetchone()
    label = json.loads(user[0])["content"][:80] if user else "探索结果"
    state_id = add_state(conn, sid, target["id"], (previous or base)["id"], tip=tip, graph=graph, pool=candidate_id,
                         run=record["id"], ui=json.loads(binding["input_ui"]), label=label)
    # Completion belongs to this branch even when another branch is displayed.
    conn.execute("UPDATE explorer_run_contexts SET result_state_id=? WHERE run_id=?", (state_id, record["id"]))
    position = cursor(conn, sid)
    if position["branch_id"] == target["id"] and position["state_id"] in {base["id"], (previous or base)["id"]}:
        ui = json.loads(conn.execute("SELECT view FROM explorer_sessions WHERE id=?", (sid,)).fetchone()[0]).get("ui", {})
        conn.execute("UPDATE explorer_branches SET ui=? WHERE id=?", (dump(ui), target["id"]))
        activate(conn, sid, target["id"], state_id, ui=ui)
    conn.execute("UPDATE explorer_sessions SET revision=revision+1,updated_at=? WHERE id=?", (now(), sid))


def save_view(conn, sid, view, label, *, replace_candidates=False):
    position = cursor(conn, sid)
    base = node(conn, sid, position["state_id"])
    graph, changed = graphs.store(conn, sid, view, label, base["graph_version_id"])
    ui = view.get("ui", {})
    if changed or (replace_candidates and base["candidate_version_id"] is not None):
        position = writable_branch(conn, sid, label, ui)
        pool_id = None if replace_candidates else base["candidate_version_id"]
        state_id = add_state(conn, sid, position["branch_id"], base["id"], tip=base["message_tip_id"], graph=graph,
                             pool=pool_id, run=base["run_id"], ui=ui, label=label)
        activate(conn, sid, position["branch_id"], state_id, ui=ui)
    else:
        conn.execute("UPDATE explorer_sessions SET view=? WHERE id=?", (dump({"ui": ui} if graph is not None else view), sid))
    position = cursor(conn, sid)
    if position["state_id"] == branch(conn, sid, position["branch_id"])["head_state_id"]:
        conn.execute("UPDATE explorer_branches SET ui=? WHERE id=?", (dump(ui), position["branch_id"]))


def metadata(conn, sid):
    from poros_api.sessions.explorer_research import profile
    position = cursor(conn, sid)
    target = branch(conn, sid, position["branch_id"])
    state = node(conn, sid, position["state_id"])
    info = profile(conn, sid, target)
    prefix = node(conn, sid, target["source_state_id"])["message_tip_id"] if info["scope"] else None
    return {"branch_id": target["id"], "branch_title": target["title"], "state_id": state["id"],
            "head_state_id": target["head_state_id"], "origin": state["origin"],
            "at_head": state["id"] == target["head_state_id"], **info,
            "background_messages": len(messages(conn, sid, prefix)) if prefix else 0}


def tree(conn, sid):
    from poros_api.sessions.explorer_research import profile
    position = metadata(conn, sid)
    branches = [dict(r) for r in conn.execute(
        "SELECT * FROM explorer_branches WHERE session_id=? ORDER BY created_at,rowid", (sid,))]
    branches = [{**{k: v for k, v in b.items() if k not in {"ui", "research_scope", "session_id"}},
                 **profile(conn, sid, b)} for b in branches]
    states = [dict(r) for r in conn.execute("""SELECT s.id,s.branch_id,s.parent_id,s.label,s.origin,s.created_at,s.run_id,
        s.graph_version_id,coalesce(g.project_count,0) AS projects
        FROM explorer_states s LEFT JOIN explorer_graph_versions g ON g.id=s.graph_version_id
        WHERE s.session_id=? ORDER BY s.created_at,s.rowid""", (sid,))]
    return {**position, "branches": branches, "states": states,
            "path": lineage(conn, sid, position["head_state_id"])}
