"""Bounded conversation agent over existing Explorer tools, not a new search engine."""

import json
from copy import deepcopy
from threading import Event
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from fastapi import HTTPException

from poros_api.knowledge import atlas_jobs
from poros_api.exploration import explorer
from poros_api.exploration.analysis_delivery import analysis_fallback
from poros_api.knowledge.atlas_sources import NAME
from poros_api.exploration.expansion_contracts import ExpansionRequest
from poros_api.infra.llm import LLMProviderError, request_llm_json
from poros_api.exploration.explorer_search_intent import IntentPlanningError, SearchLane, recognize_search_intent, apply_explicit_filters
from poros_api.exploration.explorer_search import EnhancedSearch
from poros_api.exploration.explorer_filters import SearchFilters, matches_repo_filters
from poros_api.exploration.explorer_candidates import CandidatePool, CandidateSelection
from poros_api.exploration.explorer_prompt import PROMPT_VERSION, SYSTEM
from poros_api.exploration.explorer_turn import ActionContractError, ExplorationTurn, prepare_analysis
from poros_api.knowledge.graph_admission import GraphAdmission


TOOL_LIMIT = 10
CONTINUE_PROMPT = "继续上一轮探索，沿用原筛选条件，复用已找到的项目、查询记录与分析材料，不重复已完成的工作。"


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=6000)


class AgentRequest(BaseModel):
    action: Literal["chat", "deep_dive"] = "chat"
    messages: list[Message] = Field(min_length=1, max_length=16)
    repositories: list[str] = Field(default_factory=list, max_length=12)
    previous_run_id: str | None = Field(default=None, max_length=64)
    filters: SearchFilters | None = None
    resume: bool = False
    session_id: str | None = Field(default=None, max_length=64)
    session_revision: int | None = Field(default=None, ge=0)

    @field_validator("repositories")
    @classmethod
    def valid_names(cls, names):
        if any(not NAME.fullmatch(n) or any(p in {".", ".."} for p in n.split("/")) for n in names):
            raise ValueError("Expected owner/name")
        return list(dict.fromkeys(names))


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: Literal["search", "expand", "analyze", "deep_dive", "select", "finish"]
    arguments: dict = Field(default_factory=dict)
    message: str = Field(default="", max_length=6000)
    selection: list[str] = Field(default_factory=list, max_length=12)


TOOLS = {
    "deep_dive": {"repositories": "2-7 exact names already on the current graph. Only when the user explicitly asks "
                  "to dig into implementation or relationships of multiple projects. Reads code on demand, no execution. "
                  "Never use automatically after search. Returns the final evidence-backed delivery directly."},
    "select": {"repositories": "Choose actual names from recalled_candidates within max_repositories to update the map without searching. "
               "Unselected candidates remain available; select fewer when evidence is insufficient."},
    "search": {"note": "First call: omit arguments; server recognizes intent and plans queries. "
               "Existing candidates can be selected without searching. Retrieve only for an actual gap, a new direction, "
               "or an explicit request for more. At most ONE corrective batch, only for empty or clearly off-topic results.",
               "correction": {"kind": "empty or off_topic", "reason": "concrete observed gap, required after first acquisition"}, "queries": [{
                   "query": "<=75 chars, no in:/stars:/language:/pushed:/archived:/is:",
                   "purpose": "which relevant retrieval angle this query covers",
                   "filters": {"min_stars": "integer or null", "language": "string or null",
                               "pushed_days": "30/90/180/365 or null"}}]},
    "expand": {"repository": "owner/name from current projects", "mode": "alternatives/ecosystem/inspiration",
               "correction": {"kind": "empty or off_topic", "reason": "required after first acquisition"}},
    "analyze": {"repositories": "exact targets, within max_repositories; NOT the entire display selection",
                "query": "capability/evidence focus <=120 chars; do not name different target repositories"},
    "finish": {"note": "Optional selection updates the map directly from recalled_candidates, without a separate select call."},
}


def observation(graph, atlas, names):
    return {
        "projects": [{k: r.get(k) for k in ("name", "description", "stars", "language")}
                     for r in (graph or {}).get("repos", [])] or names,
        "warnings": (graph or {}).get("warnings", []),
        "analysis": None if not atlas else {
            "status": atlas.get("status"), "warnings": atlas.get("warnings", []),
            "projects": [{"name": r["name"], "facts": r["facts"], "unknowns": r.get("unknowns", [])}
                         for r in atlas.get("understandings", [])],
            "relations": atlas.get("relations", []), "landscape": atlas.get("landscape"),
        },
    }


def compatible_atlas(atlas, graph):
    if not atlas:
        return atlas
    names = {r["name"].casefold() for r in (graph or {}).get("repos", [])}
    return atlas if all(r["name"].casefold() in names for r in atlas.get("understandings", [])) else None


def run_agent(payload, publish, cancel: Event, previous=None):
    admission = GraphAdmission()
    analysis_request = (previous or {}).get("analysis_request") if payload.resume else None
    analysis_result = (previous or {}).get("atlas") if analysis_request else None
    publish(agent_prompt_version=PROMPT_VERSION)
    graph = (previous or {}).get("graph")
    atlas = (previous or {}).get("atlas")
    names = payload.repositories or [r["name"] for r in (graph or {}).get("repos", [])]
    # A manually changed map supersedes the previous conversational map.
    changed_map = bool(not payload.resume and payload.repositories and not
                       {n.casefold() for n in payload.repositories}.issubset(
                           {r["name"].casefold() for r in (graph or {}).get("repos", [])}))
    if changed_map:
        graph, atlas = None, None
    pool = CandidatePool(graph, candidate_filter=(lambda repo: matches_repo_filters(repo, payload.filters))
                         if payload.filters is not None else None)
    if not payload.resume and not changed_map and (previous or {}).get("candidate_state"):
        pool.restore(previous["candidate_state"], graph)
    pool.filter_view()
    graph = pool.graph
    if graph is not None:
        names = [r["name"] for r in graph.get("repos", [])]
        if payload.filters is not None:
            graph["filters"] = payload.filters.model_dump()
    atlas = compatible_atlas(atlas, graph)
    log, analyzed, search, intent_report = [], False, None, {}
    turn = ExplorationTurn()
    if payload.resume:
        saved = (previous or {}).get("checkpoint")
        if not saved or saved.get("version") != 1:
            raise ValueError("Continuation state is missing or incompatible")
        log, analyzed = deepcopy(saved["tool_history"]), saved["analyzed"]
        analysis_request = saved.get("analysis_request") or analysis_request
        analysis_result = atlas if analysis_request and analyzed else None
        intent_report = deepcopy(saved.get("intent_report", {}))
        turn = ExplorationTurn.restore(saved.get("turn"), log)
        if saved["search"]:
            search = EnhancedSearch.restore(saved["search"], graph)
            pool = search.pool
        elif saved.get("candidate_pool"):
            pool.restore(saved["candidate_pool"], graph)
        graph = pool.graph
        names = [r["name"] for r in (graph or {}).get("repos", [])] or saved.get("repositories", [])
        publish(event="继续上一轮：已恢复候选与材料", graph=graph, atlas=atlas,
                search=search.snapshot() if search else None)

    def checkpoint():
        return {"version": 1, "agent_prompt_version": PROMPT_VERSION, "search": search.checkpoint() if search else None,
                "analysis_request": analysis_request,
                "candidate_pool": pool.checkpoint(),
                "tool_history": log, "analyzed": analyzed, "repositories": names, "intent_report": intent_report,
                "turn": turn.snapshot(),
                "messages": [m.model_dump() for m in payload.messages],
                "filters": payload.filters.model_dump(exclude_unset=True) if payload.filters is not None else None}

    def admit(candidate_graph):
        nonlocal graph, atlas, names
        prior = graph
        def progress(updated, event):
            nonlocal graph, atlas
            graph = updated
            pool.graph = graph
            atlas = compatible_atlas(atlas, graph)
            publish(event=event, graph=graph, atlas=atlas, checkpoint=checkpoint())
        graph = admission.project(candidate_graph, previous=prior, cancel=cancel, progress=progress)
        pool.graph = graph
        atlas = compatible_atlas(atlas, graph)
        names = [r["name"] for r in (graph or {}).get("repos", [])]
        return graph

    def pause():
        repo_count = len((graph or {}).get("repos", []))
        facts = sum(len(r.get("facts", [])) for r in (atlas or {}).get("understandings", []))
        publish(status="paused", stop_reason="step_limit", graph=graph, atlas=atlas,
                budget={"used": TOOL_LIMIT, "limit": TOOL_LIMIT},
                answer=f"本轮 {TOOL_LIMIT} 步已用完，已保留 {repo_count} 个展示项目、{facts} 条通过引用校验的事实。"
                       "任务尚未完成，可以继续探索；已有成果不会重新计算。",
                checkpoint=checkpoint())

    def hand_back(reason="delivery_unavailable"):
        if analysis_request:
            publish(**analysis_fallback(analysis_request, analysis_result, reason), graph=graph, atlas=atlas, checkpoint=checkpoint())
            return
        projects = [r["name"] for r in (graph or {}).get("repos", [])]
        readers = [r["name"] for r in (atlas or {}).get("understandings", [])]
        answer = (f"本轮保留了 {len(projects)} 个候选：" + "、".join(projects) + "。") if projects else "本轮未找到可交付的项目。"
        if readers:
            answer += "已整理材料的项目：" + "、".join(readers) + "；证据不足之处仍待核实。"
        elif any(r.get("baseline_dossier_id") for r in (graph or {}).get("repos", [])):
            answer += "入图项目已完成 README 基础分析，尚未进行针对当前问题的专题分析。"
        else:
            answer += "候选能力尚未完成深读核实。"
        admission_state = (graph or {}).get("admission") or {}
        pending = admission_state.get("total", 0) - admission_state.get("accepted", 0)
        if pending:
            answer += f"另有 {pending} 个候选尚未通过 README 基础分析，未作为新节点入图，可在待整理候选中查看原因并重试。"
        answer += "本轮先停在这里；你可以指定要深入的项目，或提出新的检索方向。"
        publish(status="completed", stop_reason="awaiting_user", answer=answer, graph=graph, atlas=atlas, checkpoint=checkpoint())

    for step in range(TOOL_LIMIT + 1):
        if cancel.is_set():
            return
        budget = {"used": min(step, TOOL_LIMIT), "limit": TOOL_LIMIT}
        publish(event="正在选择下一步", graph=graph, atlas=atlas, budget=budget, checkpoint=checkpoint())
        read_limit = search.intent.deep_read_limit if search else None
        available = turn.available(TOOLS, analyzed, read_limit) if step < TOOL_LIMIT else {"finish": {}}
        if len((graph or {}).get("repos", [])) < 2 or turn.acquisitions:
            available.pop("deep_dive", None)
        workspace = (previous or {}).get("workspace") or {}
        if workspace.get("kind") == "explore":
            available.pop("deep_dive", None)
        if workspace.get("scope"):
            available = {k: v for k, v in available.items() if k in {"analyze", "deep_dive", "finish"}}
        if "select" in available:
            available["select"] = {**available["select"], "max_repositories": pool.limit}
        delivery_only = list(available) == ["finish"] and step < TOOL_LIMIT
        prompt = json.dumps({
            "tools": available, "conversation": [m.model_dump() for m in payload.messages],
            "budget": budget,
            "workspace_policy": {**workspace,
                "instruction": "Project exploration builds the map. For code-level research, ask the user to select projects and start research."
                if workspace.get("kind") == "explore" else
                "Continue this research using the fixed project scope. Answer from existing materials when sufficient; do not search or replace projects."},
            "turn_policy": {**turn.snapshot(), "acquisition_limit": 2, "delivery_only": delivery_only},
            "explicit_filters": payload.filters.model_dump(exclude_unset=True) if payload.filters is not None else None,
            "current": observation(graph, atlas, names), "tool_history": log,
            "baseline_evidence": admission.evidence(graph), "admission": (graph or {}).get("admission"),
            "candidate_context": {"pool_count": len(pool.names), "eligible_count": len(pool.candidates()),
                                  "selection_limit": pool.limit, "can_select_without_search": True,
                                  "focus_repositories": payload.repositories,
                                  "previous_queries": sorted(pool.seen_queries)},
            "search": search.snapshot() if search else None,
            "recalled_candidates": [{"name": r["name"], "description": r.get("description", "")[:240],
                                     "stars": r.get("stars"), "topics": r.get("topics", [])}
                                    for r in pool.candidates()],
            "output_schema": Decision.model_json_schema(),
        }, ensure_ascii=False)
        try:
            output = request_llm_json(SYSTEM, prompt)
        except LLMProviderError:
            if delivery_only:
                hand_back("summary_model_error")
                return
            if step >= TOOL_LIMIT:
                break
            raise
        # Some compatible models echo context fields; never treat those as commands.
        try:
            decision = Decision.model_validate({k: output[k] for k in Decision.model_fields if k in output})
        except ValidationError as exc:
            if delivery_only:
                hand_back("invalid_summary_format")
                return
            log.append({"tool": "decision", "ok": False, "error": "Invalid decision format",
                        "fields": [{"location": e["loc"], "type": e["type"]} for e in exc.errors()]})
            continue
        if cancel.is_set():
            return
        if decision.tool not in available:
            if delivery_only:
                hand_back("unavailable_summary_tool")
                return
            if step >= TOOL_LIMIT:
                break
            turn.rejections += 1
            log.append({"tool": decision.tool, "ok": False, "error": "Tool unavailable in this interactive turn; analyze requested targets or finish."})
            continue
        prepared = None
        if decision.tool == "deep_dive":
            targets = decision.arguments.get("repositories")
            current_names = {r["name"].casefold(): r["name"] for r in (graph or {}).get("repos", [])}
            if (not isinstance(targets, list) or not all(isinstance(n, str) for n in targets)
                    or not 2 <= len(set(n.casefold() for n in targets)) <= 7
                    or not all(n.casefold() in current_names for n in targets) or decision.selection):
                turn.rejections += 1
                log.append({"tool": "deep_dive", "ok": False, "error": "Choose 2-7 actual current projects; do not change selection."})
                continue
            if workspace.get("scope") and {n.casefold() for n in targets} != {n.casefold() for n in workspace["scope"]}:
                turn.rejections += 1
                log.append({"tool": "deep_dive", "ok": False, "error": "Keep all fixed research projects in the deep-dive scope."})
                continue
            from poros_api.research.deep_agent import run_deep_dive
            request = payload.model_copy(update={"action": "deep_dive",
                "repositories": list(dict.fromkeys(current_names[n.casefold()] for n in targets))})
            run_deep_dive(request, publish, cancel, {"graph": graph, "atlas": atlas, "checkpoint": checkpoint()})
            return
        selection = decision.selection
        if workspace.get("scope") and selection:
            if {n.casefold() for n in selection} != {n.casefold() for n in workspace["scope"]}:
                log.append({"tool": "selection", "ok": False, "error": "Research scope is fixed. Answer for the existing projects."})
                turn.rejections += 1
                continue
            selection = []
        if decision.tool == "select":
            try:
                selected = CandidateSelection.model_validate(decision.arguments).repositories
                if selection and [n.casefold() for n in selection] != [n.casefold() for n in selected]:
                    raise ValueError("Conflicting selections")
                selection = selected
            except (ValueError, ValidationError):
                turn.rejections += 1
                log.append({"tool": "select", "ok": False,
                            "error": "Provide repositories from recalled_candidates; do not supply conflicting selection lists."})
                continue
        if decision.tool == "analyze":
            try:
                known = [r["name"] for r in pool.candidates()] or names
                prepared = prepare_analysis(decision.arguments, selection or names, known, read_limit)
            except (ActionContractError, ValidationError) as exc:
                turn.rejections += 1
                error = str(exc) if isinstance(exc, ActionContractError) else "Invalid analysis parameters; provide exact repositories and a capability focus."
                log.append({"tool": "analyze", "ok": False, "error": error})
                publish(event="深读目标未通过校验，尚未开始分析，正在重新选择")
                continue
        if selection:
            try:
                if analyzed and not {r["name"].casefold() for r in (atlas or {}).get("understandings", [])}.issubset(
                        {name.casefold() for name in selection}):
                    raise ValueError("Keep the analyzed projects in this turn's delivery")
                proposed = pool.select(selection)
                graph = admit(proposed)
                atlas = compatible_atlas(atlas, graph)
                names = [r["name"] for r in graph["repos"]]
                publish(graph=graph, atlas=atlas, search=search.snapshot() if search else None, checkpoint=checkpoint())
            except ValueError:
                turn.rejections += 1
                if delivery_only:
                    hand_back("invalid_delivery_selection")
                    return
                log.append({"tool": "selection", "ok": False,
                            "error": "Choose only recalled_candidates names, within candidate_limit; map unchanged"})
                continue
        if decision.tool == "finish":
            if selection and {n.casefold() for n in selection} != {n.casefold() for n in names}:
                hand_back("admission_pending")
                return
            publish(status="completed", stop_reason="turn_complete", answer=decision.message or "本轮探索已结束。", graph=graph, atlas=atlas, checkpoint=checkpoint())
            return
        publish(budget={"used": step + 1, "limit": TOOL_LIMIT})
        try:
            args = decision.arguments
            if decision.tool == "select":
                log.append({"tool": "select", "arguments": {"repositories": names}, "ok": True, "count": len(names)})
                publish(event=f"已从现有候选中选出 {len(names)} 个项目，未新增检索", checkpoint=checkpoint())
                continue
            if decision.tool in {"search", "expand"}:
                recent = [h for h in (search.history if search else []) if "returned" in h]
                has_results = any(h["returned"] > 0 for h in recent) if search else bool((graph or {}).get("repos"))
                turn.validate_correction(args, has_results)
                turn.acquisitions += 1
                publish(event="正在检索当前需求的候选项目" if turn.acquisitions == 1 else "正在进行本轮唯一一次纠偏检索")
            if decision.tool == "search":
                if search is None:
                    publish(event="识别需求并规划检索方向")
                    try:
                        intent = recognize_search_intent(payload.messages, observation(graph, None, names)["projects"], payload.filters, report=intent_report)
                    finally:
                        publish(intent_report=deepcopy(intent_report))
                    intent = apply_explicit_filters(intent, payload.filters)
                    search = EnhancedSearch(intent, graph, pool=pool)
                    pool = search.pool
                    lanes = intent.queries
                else:
                    values = args.get("queries")
                    if values is None and args.get("query"):
                        values = [{"query": args["query"], "filters": args.get("filters", {})}]
                    if not isinstance(values, list) or not 1 <= len(values) <= 3:
                        raise ValueError("Provide 1-3 revised queries based on actual search feedback")
                    lanes = [SearchLane.model_validate(value) for value in values]

                def accept_result(updated_graph, summary):
                    publish(event=f"已找到 {summary['pool_count']} 个候选，尚未完成基础分析的项目不会入图", search=summary, checkpoint=checkpoint())

                proposed = search.run(lanes, cancel, accept_result)
                if cancel.is_set():
                    return
                if proposed is not None:
                    graph = admit(proposed)
                atlas = compatible_atlas(atlas, graph)
                publish(search=search.snapshot())
                names = [r["name"] for r in (graph or {}).get("repos", [])]
            elif decision.tool == "expand":
                name = args.get("repository", "")
                if name not in names:
                    raise ValueError("Select a repository from current results")
                filters = search.intent.hard_filters if search else (payload.filters or SearchFilters())
                result = explorer.expand_candidates(*name.split("/"), ExpansionRequest(mode=args.get("mode", "alternatives"), filters=filters))
                # Expansion is a new bounded cohort, retaining its anchor.
                anchor = next((r for r in (graph or {}).get("repos", []) if r["name"] == name), None)
                if anchor is None:
                    anchor = explorer.detail(*name.split("/"))
                repos = {r["id"]: r for r in [anchor, *result["repos"]]}
                proposed = {**result, "repos": list(repos.values())[:12]}
                ids = {r["id"] for r in proposed["repos"]}
                proposed["edges"] = [e for e in proposed["edges"] if e["source"] in ids and
                                  (e["target"] in ids or e["kind"] == "github_topic")]
                analysis_result = None
                search = None
                pool = CandidatePool(proposed)
                graph = admit(proposed)
                names = [r["name"] for r in graph["repos"]]
            else:
                request = prepared
                args = request.model_dump()
                analysis_request = deepcopy(args)
                atlas = None
                id = atlas_jobs.start(request)["id"]
                analysis_runs = {id: {"status": "queued", "model_calls": []}}
                publish(analysis_runs=deepcopy(analysis_runs))
                publish(event="正在深读：" + "、".join(args["repositories"]), analysis_request=deepcopy(args))
                analyzed = True
                for _ in range(900):
                    if cancel.wait(1):
                        return
                    update = atlas_jobs.job(id)
                    analysis_runs[id] = {"status": update["status"], "model_calls": update.get("model_calls", [])}
                    publish(analysis_runs=deepcopy(analysis_runs))
                    call = update.get("model_call") or {}
                    progress = f"整理材料 · {update.get('stage', '')} · {update.get('completed', 0)}/{update.get('total', 0)}"
                    if call.get("status") == "retrying":
                        progress += f" · 模型请求将在 {call['delay_seconds']:g} 秒后重试"
                    elif call.get("status") == "requesting" and call.get("attempt", 1) > 1:
                        progress += f" · 模型重试 {call['attempt']}/{call['max_attempts']}"
                    publish(event=progress)
                    if update["status"] == "failed":
                        raise RuntimeError("Analysis failed; search results are preserved")
                    if update.get("preview"):
                        analysis_result = update["preview"]
                        publish(graph=graph, atlas=update["preview"])
                    if update["status"] == "completed":
                        atlas = update["result"]
                        analysis_result = atlas
                        break
                else:
                    raise RuntimeError("Analysis wait timed out")
                if not any(item.get("facts") for item in (atlas or {}).get("understandings", [])):
                    log.append({"tool": "analyze", "arguments": args, "ok": False, "error": "No validated facts"})
                    hand_back("no_validated_facts")
                    return
            publish(graph=graph, atlas=atlas)
            log.append({"tool": decision.tool, "arguments": args, "ok": True,
                        "count": len(args["repositories"]) if decision.tool == "analyze" else len(names),
                        "warnings": (atlas or {}).get("warnings", []) if decision.tool == "analyze" else (graph or {}).get("warnings", [])})
            publish(graph=graph, atlas=atlas, checkpoint=checkpoint())
        except ActionContractError as exc:
            turn.rejections += 1
            log.append({"tool": decision.tool, "ok": False, "error": str(exc)})
        except LLMProviderError as exc:
            if cancel.is_set():
                return
            publish(status="failed", stop_reason="model_error", graph=graph, atlas=atlas,
                    error=exc.user_message(), error_detail=exc.diagnostic(), checkpoint=checkpoint())
            return
        except IntentPlanningError:
            publish(status="failed", stop_reason="intent_planning_failed", graph=graph, atlas=atlas,
                    error="需求解析未通过格式校验，已停止修复并保留已有图谱。请补充或简化需求后重试。",
                    checkpoint=checkpoint())
            return
        except Exception as exc:
            # Provider exception bodies may contain upstream data. Keep observations redacted.
            failure = {"tool": decision.tool, "ok": False, "error": type(exc).__name__}
            if isinstance(exc, ValidationError):
                failure["fields"] = [{"location": e["loc"], "type": e["type"]} for e in exc.errors()]
            if isinstance(exc, HTTPException):
                failure["http_status"] = exc.status_code
                if exc.status_code in {429, 502, 503}:
                    publish(status="failed", stop_reason="upstream_error", error="上游服务暂不可用或限流，请检查 GitHub / 模型配置后再试。已有结果保留。", graph=graph, atlas=atlas)
                    return
            log.append(failure)
            if decision.tool == "analyze" and analysis_request:
                hand_back("analysis_failed")
                return
            publish(event=f"{decision.tool} 未完成，正在调整；已有结果保留")
    if not cancel.is_set():
        pause()
