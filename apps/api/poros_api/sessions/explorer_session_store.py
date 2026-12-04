"""SQLite-owned conversations and agent checkpoints; independent of workers and LLMs."""

import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from poros_api.knowledge.atlas_sources import now
from poros_api.config import get_settings
from poros_api.sessions import explorer_graph_history as graph_history
from poros_api.infra.database import connect, migrate
from poros_api.infra.database_migrations import explorer_v1
from poros_api.sessions.explorer_branch_migration import explorer_v2
from poros_api.sessions import explorer_branches as branches
from poros_api.sessions import explorer_research as research


class SessionConflict(ValueError):
    pass


def public_run(record):
    resumable = record["status"] == "paused" or (
        record["status"] in {"cancelled", "failed"} and (record.get("checkpoint") or {}).get("kind") == "deep_dive")
    return {**{k: v for k, v in record.items() if k not in {"checkpoint", "resumed_by", "active", "cancel"}},
            "can_continue": resumable and bool(record.get("checkpoint")) and not record.get("resumed_by")}


class ExplorerSessionStore:
    def __init__(self, path=None):
        self.path = Path(path or get_settings().db_path)
        migrate(self.path, "explorer", [explorer_v1, explorer_v2, research.explorer_v3])

    def connect(self):
        return connect(self.path)

    def create(self):
        id, stamp = uuid4().hex, now()
        with self.connect() as conn:
            conn.execute("INSERT INTO explorer_sessions (id, title, messages, view, head_run_id, revision, created_at, updated_at) VALUES (?, ?, '[]', ?, NULL, 0, ?, ?)",
                         (id, "新探索", json.dumps({"graph": None, "atlas": None, "ui": {}}), stamp, stamp))
            branches.initialize(conn, id)
        return self.get(id)

    def list(self):
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, title, revision, created_at, updated_at FROM explorer_sessions "
                "WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 100")]

    def get(self, id):
        with self.connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM explorer_sessions WHERE id=? AND deleted_at IS NULL", (id,)).fetchone()
            if not row:
                return None
            result = {**dict(row), "messages": json.loads(row["messages"]), "view": graph_history.hydrate(conn, row)}
            run = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (row["head_run_id"],)).fetchone()
            result["latest_run"] = public_run(json.loads(run[0])) if run else None
            if result["latest_run"] and not branches.resumable_here(conn, id, row["head_run_id"]):
                result["latest_run"]["can_continue"] = False
            result["exploration"] = branches.metadata(conn, id)
            return result

    def execution_context(self, id, revision):
        with self.connect() as conn:
            conn.execute("BEGIN")
            session = conn.execute("SELECT revision FROM explorer_sessions WHERE id=?", (id,)).fetchone()
            if not session or session[0] != revision:
                raise SessionConflict("探索状态已变化，请重新载入后发送。")
            position = branches.cursor(conn, id)
            state = branches.node(conn, id, position["state_id"])
            return {"state_id": state["id"], "branch_id": position["branch_id"],
                    "candidate_state": branches.candidates(conn, id, state), **branches.metadata(conn, id)}

    def run(self, id):
        with self.connect() as conn:
            row = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (id,)).fetchone()
            return json.loads(row[0]) if row else None

    def begin(self, record, message, expected_revision=None, resumed_from=None):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute("SELECT * FROM explorer_sessions WHERE id=?", (record["session_id"],)).fetchone()
            if not session or session["deleted_at"]:
                raise KeyError("Session not found")
            if expected_revision is not None and session["revision"] != expected_revision:
                raise SessionConflict("会话已在其他窗口更新，请重新载入后发送。")
            if record.get("base_state_id") and record["base_state_id"] != branches.cursor(conn, record["session_id"])["state_id"]:
                raise SessionConflict("探索分支已变化，请重新载入后发送。")
            head = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (session["head_run_id"],)).fetchone()
            if head and json.loads(head[0])["status"] in {"queued", "running"}:
                raise SessionConflict("此会话已有任务运行，请等待或停止后再发送。")
            if resumed_from:
                if not branches.resumable_here(conn, record["session_id"], resumed_from):
                    raise SessionConflict("只能在原分支的暂停节点继续该任务。")
                old = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (resumed_from,)).fetchone()
                source = json.loads(old[0]) if old else None
                if not source or source["session_id"] != record["session_id"] or not public_run(source)["can_continue"]:
                    raise SessionConflict("这一轮不能继续，或已经继续过，请重新载入会话。")
                source["resumed_by"] = record["id"]
                conn.execute("UPDATE explorer_agent_runs SET payload=? WHERE id=?", (json.dumps(source, ensure_ascii=False), resumed_from))
            messages = json.loads(session["messages"])
            messages.append({**message, "id": record["id"] + ":user", "run_id": record["id"]})
            view = json.loads(session["view"])
            view.setdefault("ui", {})["draft"] = ""
            if record.get("mode") == "deep_dive":
                names = {n.casefold() for n in (record.get("checkpoint") or {}).get("repositories", [])}
                view["ui"]["selected_ids"] = [r["id"] for r in (record.get("graph") or {}).get("repos", [])
                                                if r["name"].casefold() in names]
            title = message["content"].strip()[:48] if not session["title_custom"] and not json.loads(session["messages"]) else session["title"]
            conn.execute("INSERT INTO explorer_agent_runs(id,session_id,payload,updated_at) VALUES (?, ?, ?, ?)",
                         (record["id"], record["session_id"], json.dumps(record, ensure_ascii=False), now()))
            branches.bind_run(conn, record, messages[-1], view.get("ui", {}), resumed=bool(resumed_from))
            view = json.loads(conn.execute("SELECT view FROM explorer_sessions WHERE id=?", (record["session_id"],)).fetchone()[0])
            view.setdefault("ui", {})["draft"] = ""
            conn.execute("UPDATE explorer_sessions SET title=?, messages=?, view=?, head_run_id=?, revision=revision+1, updated_at=? WHERE id=?",
                         (title, json.dumps(messages, ensure_ascii=False), json.dumps(view, ensure_ascii=False), record["id"], now(), record["session_id"]))

    def save_run(self, record):
        clean = {k: v for k, v in record.items() if k not in {"cancel", "active"}}
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE explorer_agent_runs SET payload=?, updated_at=? WHERE id=?",
                         (json.dumps(clean, ensure_ascii=False), now(), clean["id"]))
            session = conn.execute("SELECT * FROM explorer_sessions WHERE id=?", (clean["session_id"],)).fetchone()
            if not session or session["deleted_at"]:
                return
            branches.publish_run(conn, clean)

    def save_view(self, id, revision, view, label="图谱更新", *, replace_candidates=False):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute("SELECT * FROM explorer_sessions WHERE id=?", (id,)).fetchone()
            if not session or session["deleted_at"]:
                raise KeyError("Session not found")
            if session["revision"] != revision:
                raise SessionConflict("会话已有更新，未覆盖新内容。请重新载入会话。")
            head = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (session["head_run_id"],)).fetchone()
            if head and json.loads(head[0])["status"] in {"queued", "running"}:
                raise SessionConflict("任务运行中，请等待结果后再保存视图。")
            try:
                research.validate_view(conn, id, view)
            except ValueError as exc:
                raise SessionConflict(str(exc)) from None
            branches.save_view(conn, id, view, label, replace_candidates=replace_candidates)
            conn.execute("UPDATE explorer_sessions SET revision=revision+1, updated_at=? WHERE id=?", (now(), id))
        return revision + 1

    def graph_versions(self, id):
        return self.graph_navigation(id)["versions"]

    def graph_navigation(self, id, window=False):
        with self.connect() as conn:
            conn.execute("BEGIN")
            session = conn.execute("SELECT graph_version_id FROM explorer_sessions WHERE id=? AND deleted_at IS NULL", (id,)).fetchone()
            if not session:
                raise KeyError("Session not found")
            current = session["graph_version_id"]
            total, position = conn.execute("SELECT count(*),count(CASE WHEN id<=? THEN 1 END) FROM explorer_graph_versions WHERE session_id=?",
                                           (current, id)).fetchone()
            return {"versions": graph_history.summaries(conn, id, current, window), "current_version_id": current,
                    "total": total, "current_position": position}

    def restore_graph(self, id, revision, version_id):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute("SELECT * FROM explorer_sessions WHERE id=? AND deleted_at IS NULL", (id,)).fetchone()
            if not session:
                raise KeyError("Session not found")
            if session["revision"] != revision:
                raise SessionConflict("会话已有更新，请重新载入后再恢复图谱。")
            head = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (session["head_run_id"],)).fetchone()
            if head and json.loads(head[0])["status"] in {"queued", "running"}:
                raise SessionConflict("任务运行中，请等待或停止后再恢复图谱。")
            version = conn.execute("SELECT payload FROM explorer_graph_versions WHERE id=? AND session_id=?",
                                   (version_id, id)).fetchone()
            if not version:
                raise KeyError("Version not found")
            state = conn.execute("SELECT id,branch_id FROM explorer_states WHERE session_id=? AND graph_version_id=? ORDER BY rowid DESC LIMIT 1", (id, version_id)).fetchone()
            if not state:
                raise KeyError("Graph has no exploration state")
            branches.activate(conn, id, state["branch_id"], state["id"])
            conn.execute("UPDATE explorer_sessions SET revision=revision+1,updated_at=? WHERE id=?", (now(), id))
        return self.get(id)

    def exploration_tree(self, id):
        with self.connect() as conn:
            conn.execute("BEGIN")
            return branches.tree(conn, id)

    def exploration_position(self, id):
        with self.connect() as conn:
            conn.execute("BEGIN")
            return branches.metadata(conn, id)

    def preview(self, id, state_id):
        with self.connect() as conn:
            conn.execute("BEGIN")
            return research.snapshot(conn, id, state_id)

    def navigate(self, id, revision, action, *, state_id=None, branch_id=None, title=None, repositories=None):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute("SELECT * FROM explorer_sessions WHERE id=? AND deleted_at IS NULL", (id,)).fetchone()
            if not session:
                raise KeyError("Session not found")
            if session["revision"] != revision:
                raise SessionConflict("探索已在其他窗口更新，请重新载入。")
            if conn.execute("SELECT 1 FROM explorer_agent_runs WHERE session_id=? AND status IN ('queued','running')", (id,)).fetchone():
                raise SessionConflict("任务运行中，请等待或停止后再切换分支。")
            position = branches.cursor(conn, id)
            if action == "research":
                base = state_id or position["state_id"]
                ui = json.loads(session["view"]).get("ui", {}) if base == position["state_id"] else None
                research.create(conn, id, base, repositories or [], ui=ui)
            elif action == "open":
                target = branches.branch(conn, id, branch_id or branches.metadata(conn, id)["home_branch_id"])
                if target["origin"] == "legacy_archive":
                    raise ValueError("旧图谱只支持预览或从中开始研究。")
                branches.activate(conn, id, target["id"], target["head_state_id"])
            elif action == "fork":
                base = state_id or position["state_id"]
                ui = json.loads(session["view"]).get("ui", {}) if base == position["state_id"] else None
                branches.fork(conn, id, base, title or "新分支", ui=ui)
            elif action == "rename":
                target = branches.branch(conn, id, branch_id or position["branch_id"])
                conn.execute("UPDATE explorer_branches SET title=? WHERE id=?", (title.strip()[:80], target["id"]))
            elif action == "checkout":
                target = branches.branch(conn, id, branch_id or position["branch_id"])
                branches.activate(conn, id, target["id"], state_id or target["head_state_id"])
            else:
                raise ValueError("Unknown branch action")
            conn.execute("UPDATE explorer_sessions SET revision=revision+1,updated_at=? WHERE id=?", (now(), id))
        return self.get(id)

    def manage(self, id, revision, action, title=None):
        """CAS and the active-run guard share the same transaction as the mutation."""
        if action not in {"rename", "delete"}:
            raise ValueError("Unknown session action")
        if action == "rename" and (not isinstance(title, str) or not 1 <= len(title.strip()) <= 80):
            raise ValueError("会话名称须为 1–80 个字符")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute("SELECT * FROM explorer_sessions WHERE id=?", (id,)).fetchone()
            if not session or session["deleted_at"]:
                raise KeyError("Session not found")
            if session["revision"] != revision:
                raise SessionConflict("会话已有更新，请重新载入后再操作。")
            head = conn.execute("SELECT payload FROM explorer_agent_runs WHERE id=?", (session["head_run_id"],)).fetchone()
            if head and json.loads(head[0])["status"] in {"queued", "running"}:
                raise SessionConflict("任务运行中，请等待或停止后再管理会话。")
            stamp = now()
            if action == "rename":
                conn.execute("UPDATE explorer_sessions SET title=?, title_custom=1, revision=revision+1, updated_at=? WHERE id=?",
                             (title.strip(), stamp, id))
            else:
                conn.execute("DELETE FROM explorer_sessions WHERE id=?", (id,))
        return {"id": id, "revision": revision + 1}

    def recover_interrupted(self):
        with self.connect() as conn:
            records = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM explorer_agent_runs WHERE status IN ('queued','running')")]
        for record in records:
            if record["status"] not in {"queued", "running"}:
                continue
            record = deepcopy(record)
            record.update(status="paused" if record.get("checkpoint") else "failed", stop_reason="server_restart",
                          error="", answer="服务重启中断了上轮任务，已恢复最近保存的项目与材料。点击继续才会调用模型；未完成的请求可能需要重试。")
            self.save_run(record)


@lru_cache(maxsize=1)
def get_session_store():
    return ExplorerSessionStore()
