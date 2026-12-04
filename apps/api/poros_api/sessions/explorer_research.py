"""Two-level product policy over the immutable exploration history."""

from copy import deepcopy
import json

from poros_api.sessions import explorer_branches as branches
from poros_api.sessions import explorer_graph_history as graphs


def explorer_v3(conn):
    conn.execute("""ALTER TABLE explorer_branches ADD COLUMN research_scope TEXT
        CHECK(research_scope IS NULL OR (json_valid(research_scope)
        AND json_type(research_scope)='array' AND json_array_length(research_scope) BETWEEN 2 AND 7))""")
    conn.execute("""CREATE TRIGGER explorer_research_scope_immutable
        BEFORE UPDATE OF research_scope ON explorer_branches
        WHEN OLD.research_scope IS NOT NULL AND NEW.research_scope IS NOT OLD.research_scope
        BEGIN SELECT RAISE(ABORT, 'research scope is immutable'); END""")


def profile(conn, sid, target):
    home = conn.execute("""SELECT id FROM explorer_branches WHERE session_id=?
        AND source_state_id IS NULL AND origin!='legacy_archive' ORDER BY rowid LIMIT 1""", (sid,)).fetchone()
    scope = json.loads(target.get("research_scope") or "[]")
    kind = "research" if scope else "archive" if target["origin"] == "legacy_archive" else "explore"
    return {"kind": kind, "scope": scope, "home_branch_id": home[0] if home else target["id"]}


def snapshot(conn, sid, state_id):
    state = branches.node(conn, sid, state_id)
    view = graphs.hydrate(conn, {"id": sid, "graph_version_id": state["graph_version_id"],
                                "view": branches.dump({"graph": None, "atlas": None, "ui": json.loads(state["ui"])})})
    return {"state_id": state_id, "label": state["label"], "branch_id": state["branch_id"],
            "view": view, "messages": branches.messages(conn, sid, state["message_tip_id"])}


def project(view, names):
    result = deepcopy(view)
    graph = result.get("graph") or {}
    by_name = {r["name"].casefold(): r for r in graph.get("repos", [])}
    keys = {n.casefold() for n in names}
    if not 2 <= len(keys) <= 7 or len(keys) != len(names) or not keys <= by_name.keys():
        raise ValueError("请从该图谱选择 2–7 个不同的项目。")
    graph["repos"] = [by_name[n.casefold()] for n in names]
    ids = {r["id"] for r in graph["repos"]}
    graph["edges"] = [e for e in graph.get("edges", []) if e["source"] in ids and
                      (e["target"] in ids or e.get("kind") == "github_topic")]
    # Acquisition batches and route summaries describe the parent map, not this research.
    for key in ("admission", "expansion", "atlas", "candidates", "candidate_edges"):
        graph.pop(key, None)
    result["graph"] = graph
    atlas = result.get("atlas")
    if atlas:
        atlas["understandings"] = [i for i in atlas.get("understandings", []) if i["repo_id"] in ids]
        atlas["relations"] = [e for e in atlas.get("relations", []) if e["source"] in ids and e["target"] in ids]
        for key in ("landscape", "deep_dive"):
            atlas.pop(key, None)
        atlas["relation_decisions"] = [e for e in atlas.get("relation_decisions", [])
                                       if e.get("source") in ids and e.get("target") in ids]
        atlas.pop("coverage", None)
        if "metrics" in atlas:
            atlas["metrics"].update(repositories=len(atlas["understandings"]),
                                    facts=sum(len(i.get("facts", [])) for i in atlas["understandings"]),
                                    relations=len(atlas["relations"]))
    result["ui"] = {**result.get("ui", {}), "selected_ids": [r["id"] for r in graph["repos"]],
                    "draft": "", "topic": "", "routeId": "", "panel": "projects"}
    return result


def create(conn, sid, base_id, names, *, ui=None):
    base = branches.node(conn, sid, base_id)
    view = snapshot(conn, sid, base_id)["view"]
    if ui is not None:
        view["ui"] = ui
    view = project(view, names)
    scope = [r["name"] for r in view["graph"]["repos"]]
    title = "研究 · " + " + ".join(n.rsplit("/", 1)[-1] for n in scope)
    bid = branches.fork(conn, sid, base_id, title, ui=view["ui"])
    conn.execute("UPDATE explorer_branches SET research_scope=? WHERE id=?", (branches.dump(scope), bid))
    graph, _ = graphs.store(conn, sid, view, title)
    state = branches.add_state(conn, sid, bid, base_id, tip=base["message_tip_id"], graph=graph,
                               ui=view["ui"], label=title)
    branches.activate(conn, sid, bid, state, ui=view["ui"])
    return bid


def validate_view(conn, sid, view):
    target = branches.branch(conn, sid, branches.cursor(conn, sid)["branch_id"])
    scope = profile(conn, sid, target)["scope"]
    if scope and {r["name"].casefold() for r in (view.get("graph") or {}).get("repos", [])} != {n.casefold() for n in scope}:
        raise ValueError("研究项目已固定；请返回项目探索，另选项目开始新研究。")
    if scope:
        view.setdefault("ui", {})["selected_ids"] = [r["id"] for r in view["graph"]["repos"]]
