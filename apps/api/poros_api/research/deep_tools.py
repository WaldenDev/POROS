"""Shared read-only tools; serializes source/cache writes across research workers."""

from copy import deepcopy
from threading import RLock

from poros_api.research.code_reader import NAVIGATION_TOOLS
from poros_api.research.deep_context import (cached_navigation, known_file_owners, recall_context,
                           remember_navigation, remember_reading, window_id)
from poros_api.research.deep_evidence import record_facts
from poros_api.research.deep_feedback import action_arguments
from poros_api.research.deep_memory import recall_library
from poros_api.research.deep_sources import DeepSourceError


def _read_files(action, state, revision, reader, sources, cancel, update, root):
    id = action.repo_id
    if not action.files:
        raise DeepSourceError("files_required", details={"hint": "Specify 1-4 files under one repo_id."})
    known = {entry["path"] for key, listing in state["directories"].items()
             if key.startswith(id + ":") for entry in listing["entries"] if entry["type"] == "file"}
    navigation_error = None
    if id in state.get("code_repositories", []) and any(f.path not in known for f in action.files):
        try:
            reader.navigation(revision)
        except (OSError, ValueError, KeyError) as exc:
            navigation_error = exc
    paths, errors = [], []
    state["active_window_ids"] = []
    for file in action.files:
        if cancel.is_set():
            break
        try:
            local = reader.available(revision, file.path)
            if file.path not in known and not local:
                owners = [owner for owner in known_file_owners(state, file.path) if owner != id]
                if owners:
                    raise DeepSourceError("file_repository_mismatch", details={"known_repo_ids": owners,
                        "hint": "This path was discovered in another selected repository. Read it in a separate call with its repo_id; the server did not switch repositories."})
                if navigation_error is not None:
                    raise navigation_error
                raise DeepSourceError("file_not_discovered", details={
                    "hint": "Locate this path in the requested repository using repo_map/search_code or list its parent directory."})
            if len(root["documents"]) >= 48:
                raise DeepSourceError("reading_window_limit", details={
                    "hint": "Use the already retained reading windows and finish the investigation."})
            update(event="读取文件：" + revision["name"] + "/" + file.path)
            doc = (reader if local else sources).read(revision, file.path, file.start_line, file.end_line)
            doc["repo_id"] = id
            remember_reading(state, doc)
            paths.append({"path": file.path, "window_id": window_id(doc),
                          "start_line": doc["start_line"], "end_line": doc["end_line"],
                          "lines": len(doc["text"].splitlines()), "total_lines": doc["total_lines"],
                          "next_start_line": doc.get("next_start_line"),
                          "end_clipped_to_limit": doc.get("end_clipped_to_limit", False),
                          "end_clipped_to_eof": doc.get("end_clipped_to_eof", False)})
            update()
        except (OSError, ValueError, KeyError) as exc:
            errors.append({"repo_id": id, "repository": revision["name"], **file.model_dump(),
                           "code": str(exc) if isinstance(exc, DeepSourceError) else type(exc).__name__,
                           "details": exc.details if isinstance(exc, DeepSourceError) else {},
                           "hint": "Correct only this file request; successful windows in files are retained. Do not retry the whole batch."})
    if errors:
        update(event=f"文件读取：成功 {len(paths)} 份，失败 {len(errors)} 份；已保留成功材料")
    return {"tool": "read_files", "repo_id": id, "files": paths, "errors": errors}

class DeepTools:
    def __init__(self, state, store, sources, reader, cancel):
        self.root = state
        self.store = store
        self.sources = sources
        self.reader = reader
        self.cancel = cancel
        self.lock = RLock()

    def execute(self, action, state, update):
        with self.lock:
            # A sibling's known source failure also applies to this scoped worker.
            for id in state["items"]:
                capability = self.root.get("code_capabilities", {}).get(id)
                if capability is not None:
                    state.setdefault("code_capabilities", {})[id] = deepcopy(capability)
            self.reader.bind(state.setdefault("code_capabilities", {}))
            return self._execute(action, state, update)

    def _execute(self, action, state, update):
        repos = {repo["id"]: repo for repo in state["repositories"]}
        if action.tool in NAVIGATION_TOOLS | {"list_files", "read_files"}:
            if action.repo_id not in repos:
                raise DeepSourceError("repository_outside_task")
            id = action.repo_id
            if id not in state["revisions"]:
                if id not in self.root["revisions"]:
                    self.root["revisions"][id] = self.sources.pin(repos[id])
                state["revisions"][id] = self.root["revisions"][id]
                update(event="已固定代码版本：" + repos[id]["name"])
            revision = state["revisions"][id]
            if action.tool in NAVIGATION_TOOLS:
                if action.tool == "read_symbol" and len(self.root["documents"]) >= 48:
                    raise DeepSourceError("reading_window_limit")
                label = {"repo_map": "整理源码地图", "search_code": "检索实现",
                         "read_symbol": "读取函数实现", "follow_symbol": "追踪相关定义与调用线索"}[action.tool]
                update(event=label + "：" + repos[id]["name"])
                result = cached_navigation(state, action, revision)
                navigation_reused = result is not None
                if navigation_reused:
                    documents = []
                else:
                    result, documents = self.reader.execute(action, revision)
                if id not in state.setdefault("code_repositories", []):
                    state["code_repositories"].append(id)
                result["request"] = action_arguments(action)
                reference = remember_navigation(state, result)
                if documents:
                    state["active_window_ids"] = []
                for doc in documents:
                    doc["repo_id"] = id
                    remember_reading(state, doc)
                return {"tool": action.tool, "repo_id": id, "query": action.query,
                        "symbol_id": action.symbol_id, "offset": action.offset,
                        "files_read": len(documents), "commit": revision["commit"],
                        "coverage": result["result"].get("coverage"),
                        "capabilities": result["capabilities"],
                        "snapshot_reused": result["snapshot_reused"], "navigation_reused": navigation_reused,
                        "reference": reference}
            if action.tool == "list_files":
                update(event="查看目录：" + repos[id]["name"] + "/" + action.directory)
                listing = self.sources.directory(revision, action.directory)
                state["directories"][id + ":" + action.directory] = listing
                return {"tool": action.tool, "repo_id": id, "directory": action.directory,
                        "entries": len(listing["entries"]), "truncated": listing.get("truncated", False)}
            return _read_files(action, state, revision, self.reader, self.sources, self.cancel, update, self.root)
        if action.tool == "recall_context":
            if action.section == "library" and len(self.root["documents"]) + len(action.files or action.references) > 48:
                raise DeepSourceError("reading_window_limit")
            result = (recall_library(state, action, self.store.library, self.sources)
                      if action.section == "library" else recall_context(state, action))
            observed = {"tool": action.tool, **result}
            update(event="已找回本次调查的材料，不重新请求仓库")
            return observed
        if action.tool == "record_facts":
            if sum(len(item["facts"]) for item in self.root["items"].values()) >= 512:
                raise DeepSourceError("fact_limit")
            observed = {"tool": action.tool, **record_facts(state, action.facts, self.store)}
            update(event=f"事实校验：通过 {observed['accepted']} 条，未通过 {len(observed['rejected'])} 条")
            return observed
        raise DeepSourceError("tool_not_available")


def tool_failure(action, exc):
    return {"tool": action.tool, "repo_id": action.repo_id,
            "error": str(exc) if isinstance(exc, DeepSourceError) else type(exc).__name__,
            "details": exc.details if isinstance(exc, DeepSourceError) else {},
            "files": [file.model_dump() for file in action.files],
            "hint": ("源码快照或定位暂不可用；改用 list_files/read_files 定向阅读，或使用已有材料。不要反复下载同一仓库。"
                     if action.tool in NAVIGATION_TOOLS else
                     "检查任务范围、目录路径、文件类型、读取行范围和访问限制；可使用已有材料交付")}
