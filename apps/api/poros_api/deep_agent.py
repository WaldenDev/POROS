"""Optional bounded code-reading agent, reusing session jobs and grounded dossiers."""

from copy import deepcopy

from pydantic import ValidationError

from .atlas_sources import digest
from .atlas_store import AtlasStore
from .code_reader import CodeReader, NAVIGATION_TOOLS
from .deep_contracts import DeepAction, LIMIT, SYSTEM, VERSION
from .deep_context import (build_context, cached_navigation, known_file_owners, prepare_context,
                           recall_context, remember_navigation, remember_reading, serialized, window_id)
from .deep_evidence import answer, coverage, finish_pairs, initial_state, outcome, record_facts
from .deep_feedback import action_arguments, record_observation, validation_feedback
from .deep_sources import DeepSources, DeepSourceError
from .llm import llm_model, llm_provider, request_llm_json
from .llm_budget import AttemptBudget, ModelBudgetExceeded, attempt_context, current_budget
from .llm_contracts import LLMProviderError


def _read_files(action, state, revision, reader, sources, cancel, update):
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
            if len(state["documents"]) >= 48:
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


def run_deep_dive(payload, publish, cancel, previous=None, *, store=None, sources=None, complete=None, reader=None):
    from .explorer import cached

    store = store or AtlasStore()
    sources = sources or DeepSources(store, cached)
    reader = reader or CodeReader(sources, store=store, cancel=cancel)
    complete = complete or request_llm_json
    graph = deepcopy((previous or {}).get("graph"))
    if not graph:
        raise ValueError("Deep dive needs an existing graph")
    saved = (previous or {}).get("checkpoint") or {}
    state = deepcopy(saved.get("deep")) if saved.get("kind") == "deep_dive" else None
    if state is not None:
        # Retain pinned evidence on resume, but never cache it under an older policy.
        state["version"] = VERSION
        state.pop("delivery", None)
    if state is None:
        selected = {n.casefold() for n in payload.repositories}
        repos = [r for r in graph["repos"] if r["name"].casefold() in selected]
        if not 2 <= len(repos) <= 7 or len(repos) != len(selected):
            raise ValueError("Select 2-7 projects from this graph")
        original_messages = saved.get("messages") if saved.get("kind") == "deep_dive" else None
        question = original_messages[-1]["content"] if original_messages else payload.messages[-1].content
        state = initial_state(repos, question, store.library, (previous or {}).get("atlas"))
        state["model"] = f"{llm_provider()}/{llm_model()}"
    repos = {r["id"]: r for r in state["repositories"]}
    reader.bind(state.setdefault("code_capabilities", {}))
    prepare_context(state)
    budget = current_budget() or AttemptBudget()
    budget.limit = LIMIT
    state.setdefault("input_fact_ids", sorted(f["id"] for item in state["items"].values() for f in item["facts"]))
    cache_key = "deep-result:" + digest([VERSION, state["model"], state["question"],
        [(r["id"], r["name"], r.get("baseline_dossier_id")) for r in state["repositories"]],
        state["input_fact_ids"]])
    reused = False

    def checkpoint():
        return {"version": 1, "kind": "deep_dive", "deep": deepcopy(state), "search": None,
                "tool_history": [], "analyzed": True, "repositories": [r["name"] for r in repos.values()],
                "messages": [m.model_dump() for m in payload.messages], "filters": None,
                "candidate_pool": saved.get("candidate_pool") or (previous or {}).get("candidate_state")}

    def update(event=None, **values):
        publish(event=event, mode="deep_dive", budget_unit="model_calls",
                budget={"used": budget.used, "limit": LIMIT}, deep_dive=coverage(state, budget.used, reused),
                checkpoint=checkpoint(), **values)

    def deliver(reason, failure=None):
        report = coverage(state, budget.used, reused)
        result = outcome(state, budget.used, reused)
        done = report["status"] == "complete"
        if done:
            store.save_map(result["id"], result["scope"], result)
            store.save_checkpoint(cache_key, state)
        else:
            store.save_partial(result)
        update(event=failure.user_message() if failure else "深挖完成" if done else "深挖暂告一段落，已有材料已保留",
               status="completed" if done else "paused", stop_reason="deep_dive_complete" if done else reason,
               error=failure.user_message() if failure else "",
               error_detail=failure.diagnostic() if failure else None,
               graph=graph, atlas=result, answer=answer(state, report, failure=failure.user_message() if failure else ""))

    update(event="正在寻找值得研究的设计联系，按需补读材料")
    cached_state = store.checkpoint(cache_key) if not state["history"] else None
    if cached_state and coverage(cached_state, 0)["status"] == "complete":
        # A result is reusable only for the same pinned inputs and exact question.
        base_atlas = state["base_atlas"]
        state = deepcopy(cached_state)
        state["base_atlas"] = base_atlas
        reused = True
        deliver("cached")
        return
    with attempt_context(budget):
        for _ in range(30):
            if cancel.is_set():
                deliver("user_cancelled")
                return
            try:
                text = serialized(build_context(state, max(0, LIMIT - budget.used)))
            except DeepSourceError:
                state["warnings"].append("材料上下文达到本轮上限，未宣称完成未分析部分。")
                deliver("context_limit")
                return
            update()
            try:
                raw = complete(SYSTEM, text)
                action = DeepAction.model_validate(raw)
            except ModelBudgetExceeded:
                deliver("model_limit")
                return
            except LLMProviderError as exc:
                state["warnings"].append(exc.user_message())
                deliver("user_cancelled" if cancel.is_set() else "deep_dive_error", failure=None if cancel.is_set() else exc)
                return
            except ValidationError as exc:
                state["history"].append({"tool": "decision", "error": "输出格式未通过校验，请使用给定 action schema",
                                         "fields": validation_feedback(exc)})
                update(event="输出格式未通过校验，正在修正")
                continue
            if cancel.is_set():
                deliver("user_cancelled")
                return
            if action.focus.strip() and action.tool != "finish":
                state["focus"] = action.focus.strip()
                update(event="正在探究：" + state["focus"])
            try:
                if action.tool in NAVIGATION_TOOLS | {"list_files", "read_files"}:
                    if action.repo_id not in repos:
                        raise ValueError("Only selected repositories can be read")
                    id = action.repo_id
                    if id not in state["revisions"]:
                        state["revisions"][id] = sources.pin(repos[id])
                        update(event="已固定代码版本：" + repos[id]["name"])
                    revision = state["revisions"][id]
                    if action.tool in NAVIGATION_TOOLS:
                        if action.tool == "read_symbol" and len(state["documents"]) >= 48:
                            raise ValueError("Reading window limit reached; use existing evidence")
                        label = {"repo_map": "整理源码地图", "search_code": "检索实现",
                                 "read_symbol": "读取函数实现", "follow_symbol": "追踪相关定义与调用线索"}[action.tool]
                        update(event=label + "：" + repos[id]["name"])
                        result = cached_navigation(state, action, revision)
                        navigation_reused = result is not None
                        if navigation_reused:
                            documents = []
                        else:
                            result, documents = reader.execute(action, revision)
                        if id not in state.setdefault("code_repositories", []):
                            state["code_repositories"].append(id)
                        result["request"] = action_arguments(action)
                        reference = remember_navigation(state, result)
                        if documents:
                            state["active_window_ids"] = []
                        for doc in documents:
                            doc["repo_id"] = id
                            remember_reading(state, doc)
                        observed = {"tool": action.tool, "repo_id": id, "query": action.query,
                                    "symbol_id": action.symbol_id, "offset": action.offset,
                                    "files_read": len(documents), "commit": revision["commit"],
                                    "coverage": result["result"].get("coverage"),
                                    "capabilities": result["capabilities"],
                                    "snapshot_reused": result["snapshot_reused"], "navigation_reused": navigation_reused,
                                    "reference": reference}
                    elif action.tool == "list_files":
                        update(event="查看目录：" + repos[id]["name"] + "/" + action.directory)
                        listing = sources.directory(revision, action.directory)
                        state["directories"][id + ":" + action.directory] = listing
                        observed = {"tool": action.tool, "repo_id": id, "directory": action.directory,
                                    "entries": len(listing["entries"]), "truncated": listing.get("truncated", False)}
                    else:
                        observed = _read_files(action, state, revision, reader, sources, cancel, update)
                elif action.tool == "recall_context":
                    observed = {"tool": action.tool, **recall_context(state, action)}
                    update(event="已找回本次调查的材料，不重新请求仓库")
                elif action.tool == "record_facts":
                    if sum(len(i["facts"]) for i in state["items"].values()) >= 512:
                        raise ValueError("Fact limit reached; finish with existing evidence")
                    observed = {"tool": action.tool, **record_facts(state, action.facts, store)}
                    update(event=f"事实校验：通过 {observed['accepted']} 条，未通过 {len(observed['rejected'])} 条")
                else:
                    errors = finish_pairs(state, action.relations, action.pairs)
                    record_observation(state, action, {"tool": "finish", "errors": errors})
                    if errors:
                        update(event="部分关系引用未通过校验，保留有效结果并修正")
                        continue
                    # Deliberate, selective delivery is separate from exhaustive pair coverage.
                    # Legacy finishes without summary retain their partial/resume behavior.
                    if action.summary.strip() and any(p["status"] in {"supported", "insufficient"} for p in state["pairs"]) \
                            and not any(p["status"] == "failed" for p in state["pairs"]):
                        state["delivery"] = {"summary": action.summary.strip(),
                                             "open_questions": [q.strip()[:500] for q in action.open_questions if q.strip()]}
                    deliver("awaiting_user")
                    return
                observation = record_observation(state, action, observed)
                if observation.get("recovery"):
                    update(event="已有定位结果可复用，已提示代理阅读实现或调整调查方向")
                update()
            except (OSError, ValueError, KeyError) as exc:
                # Record a bounded tool failure, never a provider response body or credential.
                record_observation(state, action, {"tool": action.tool, "repo_id": action.repo_id,
                                         "error": str(exc) if isinstance(exc, DeepSourceError) else type(exc).__name__,
                                         "details": exc.details if isinstance(exc, DeepSourceError) else {},
                                         "files": [f.model_dump() for f in action.files],
                                         "hint": ("源码快照或定位暂不可用；改用 list_files/read_files 定向阅读，或使用已有材料。不要反复下载同一仓库。"
                                                  if action.tool in NAVIGATION_TOOLS else
                                                  "检查目录路径、文件类型、读取行范围和访问限制；可使用已有材料交付")})
                update(event="该材料暂不可读，已保留此前成果")
        deliver("tool_limit")
