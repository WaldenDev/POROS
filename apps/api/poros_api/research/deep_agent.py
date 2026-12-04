"""Research coordinator; preserves the existing deep-dive job and delivery contracts."""

from copy import deepcopy

from pydantic import ValidationError

from poros_api.knowledge.atlas_sources import digest
from poros_api.knowledge.atlas_store import AtlasStore
from poros_api.research.code_reader import CodeReader
from poros_api.research.deep_contracts import DeepAction, SYSTEM, VERSION, model_attempt_limit
from poros_api.research.deep_context import build_context, prepare_context, serialized
from poros_api.research.deep_evidence import answer, coverage, finish_pairs, initial_state, outcome
from poros_api.research.deep_feedback import record_observation, validation_feedback
from poros_api.research.deep_sources import DeepSources, DeepSourceError
from poros_api.research.deep_tasks import task_reports
from poros_api.research.deep_tools import DeepTools, tool_failure
from poros_api.research.deep_workers import ResearchTeam
from poros_api.infra.llm import llm_model, llm_provider, request_llm_json
from poros_api.infra.llm_budget import AttemptBudget, ModelBudgetExceeded, attempt_context, current_budget
from poros_api.infra.llm_contracts import LLMProviderError


def run_deep_dive(payload, publish, cancel, previous=None, *, store=None, sources=None, complete=None, reader=None):
    from poros_api.exploration.explorer import cached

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
    budget.limit = model_attempt_limit(len(repos))
    state["model_attempt_limit"] = budget.limit
    state.setdefault("input_fact_ids", sorted(f["id"] for item in state["items"].values() for f in item["facts"]))
    cache_key = "deep-result:" + digest([VERSION, state["model"], state["question"],
        [(r["id"], r["name"], r.get("baseline_dossier_id")) for r in state["repositories"]],
        state["input_fact_ids"]])
    reused = False
    tools = DeepTools(state, store, sources, reader, cancel)

    def checkpoint():
        return {"version": 1, "kind": "deep_dive", "deep": deepcopy(state), "search": None,
                "tool_history": [], "analyzed": True, "repositories": [r["name"] for r in repos.values()],
                "messages": [m.model_dump() for m in payload.messages], "filters": None,
                "candidate_pool": saved.get("candidate_pool") or (previous or {}).get("candidate_state")}

    def update(event=None, **values):
        with tools.lock:
            publish(event=event, mode="deep_dive", budget_unit="model_calls",
                    budget={"used": budget.used, "limit": budget.limit}, deep_dive=coverage(state, budget.used, reused),
                    checkpoint=checkpoint(), **values)

    def deliver(reason, failure=None):
        report = coverage(state, budget.used, reused)
        result = outcome(state, budget.used, reused)
        done = report["status"] == "complete"
        if done:
            state["pending_research"] = []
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
    team = ResearchTeam(state, tools, complete, update, budget, cancel)
    with attempt_context(budget):
        if not cancel.is_set():
            try:
                team.resume()
            except DeepSourceError as exc:
                state["history"].append({"tool": "delegate", "error": str(exc), "details": exc.details})
        for _ in range(30):
            if cancel.is_set():
                deliver("user_cancelled")
                return
            try:
                text = serialized(build_context(state, max(0, budget.limit - budget.used), research_reports=task_reports(state)))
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
                if action.tool == "delegate":
                    observed = team.delegate(action.tasks)
                elif action.tool != "finish":
                    observed = tools.execute(action, state, update)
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
                record_observation(state, action, tool_failure(action, exc))
                update(event="该材料暂不可读，已保留此前成果")
        deliver("tool_limit")
