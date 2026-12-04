"""Single local worker with durable session history and restart-safe checkpoints."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import logging
from threading import Event, Lock
import traceback
from uuid import uuid4

from fastapi import APIRouter, HTTPException

from poros_api.exploration.explorer_agent import AgentRequest, Message, TOOL_LIMIT, CONTINUE_PROMPT, run_agent
from poros_api.exploration.explorer_filters import SearchFilters
from poros_api.sessions.explorer_session_store import SessionConflict, get_session_store, public_run
from poros_api.infra.llm import llm_available
from poros_api.infra.llm_contracts import LLMProviderError
from poros_api.infra.llm_resilience import call_context
from poros_api.exploration.agent_metrics import run_metrics
from poros_api.infra.llm_budget import AttemptBudget, attempt_context
from poros_api.research.deep_contracts import model_attempt_limit
from poros_api.sessions import explorer_research as research

router = APIRouter(prefix="/api/explore/agent")
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="poros-agent")
_lock = Lock()
_jobs: dict = {}
logger = logging.getLogger(__name__)


def _work(id, payload, previous):
    store = get_session_store()
    calls = {}
    calls_lock = Lock()
    def publish(event=None, **values):
        with _lock:
            record = _jobs[id]
            if record["cancel"].is_set() and record.get("mode") != "deep_dive":
                return
            changed = any(record.get(k) != v for k, v in values.items())
            if "analysis_runs" in values:
                values["analysis_runs"] = {**record.get("analysis_runs", {}), **values["analysis_runs"]}
            record.update(deepcopy(values))
            record["metrics"] = run_metrics(record)
            if event and (not record["events"] or record["events"][-1] != event):
                record["events"] = [*record["events"], event][-24:]
                changed = True
            if changed:
                store.save_run(record)

    def model_event(value):
        with calls_lock:
            record_model_event(value)

    def record_model_event(value):
        calls[value["call_id"]] = value
        event = None
        if value["status"] == "retrying":
            reason = LLMProviderError("", code=value["error"]["code"],
                                      response_issue=value["error"].get("response_issue")).user_message().split("；")[0]
            event = f"{reason}，{value['delay_seconds']:g} 秒后重试（第 {value['next_attempt']}/{value['max_attempts']} 次）"
        elif value["status"] == "requesting" and value["attempt"] > 1:
            event = f"正在重试模型请求（第 {value['attempt']}/{value['max_attempts']} 次）"
        elif value["status"] == "succeeded" and value["attempt"] > 1:
            event = "模型请求已恢复，继续当前步骤"
        logger.info("Agent %s model call %s", id, value)
        publish(event=event, model_calls=list(calls.values()))

    try:
        publish(status="running")
        budget = AttemptBudget(notify=lambda used, limit: publish(budget={"used": used, "limit": limit}))
        with call_context(cancel=_jobs[id]["cancel"], on_event=model_event), attempt_context(budget):
            if getattr(payload, "action", "chat") == "deep_dive":
                from poros_api.research.deep_agent import run_deep_dive
                run_deep_dive(payload, publish, _jobs[id]["cancel"], previous)
            else:
                run_agent(payload, publish, _jobs[id]["cancel"], previous)
    except LLMProviderError as exc:
        logger.warning("Agent %s model failure %s", id, exc.diagnostic())
        publish(status="failed", stop_reason="model_error", error=exc.user_message(), error_detail=exc.diagnostic())
    except Exception as exc:
        # Frame locations help diagnose bugs without logging exception text, source lines or locals.
        frames = [{"file": frame.filename.rsplit("/", 1)[-1], "line": frame.lineno, "function": frame.name}
                  for frame in traceback.extract_tb(exc.__traceback__)]
        logger.error("Agent %s internal failure type=%s frames=%s", id, type(exc).__name__, frames)
        publish(status="failed", stop_reason="internal_error",
                error="代理内部处理出错，错误位置已记录；已有图谱和材料已保留。",
                error_detail={"code": "internal_error", "exception_type": type(exc).__name__})
    finally:
        with _lock:
            _jobs[id]["active"] = False
            if _jobs[id]["cancel"].is_set():
                _jobs[id].update(status="cancelled", stop_reason="user_cancelled",
                    answer=_jobs[id].get("answer") if _jobs[id].get("mode") == "deep_dive" and _jobs[id].get("answer")
                    else "已停止后续步骤，已有项目与材料已保存。")
                _jobs[id]["metrics"] = run_metrics(_jobs[id])
                store.save_run(_jobs[id])


@router.post("/runs")
def start(payload: AgentRequest):
    if not llm_available():
        raise HTTPException(503, "请先配置模型 API，再使用聊天探索。")
    if payload.messages[-1].role != "user":
        raise HTTPException(422, "最后一条消息必须来自用户")
    store = get_session_store()
    with _lock:
        if any(j["active"] for j in _jobs.values()):
            raise HTTPException(429, "已有探索任务运行，请稍后再试。")
        old = store.run(payload.previous_run_id) if payload.previous_run_id else None
        if payload.resume and old is None:
            raise HTTPException(410, "未找到续跑记录，请从会话历史重新打开任务。")
        session_id = payload.session_id or (old or {}).get("session_id")
        session = store.get(session_id) if session_id else store.create()
        if not session:
            raise HTTPException(404, "会话不存在，请重新载入。")
        session_id = session["id"]
        if old and old["session_id"] != session_id:
            raise HTTPException(409, "不能将另一会话的任务接入当前会话。")
        try:
            context = store.execution_context(session_id, session["revision"])
        except SessionConflict as exc:
            raise HTTPException(409, str(exc)) from None
        user_message = {"role": "user", "content": payload.messages[-1].content}
        if payload.filters is not None:
            stars = payload.filters.min_stars
            user_message["stars"] = "Star 不限" if stars == 0 else f"Star ≥ {stars:,}" if stars is not None else "Star 按需求"
        if payload.resume:
            if old is None:
                raise HTTPException(410, "未找到续跑记录，请从会话历史重新打开任务。")
            saved = old.get("checkpoint")
            resumable = old["status"] == "paused" or (old["status"] in {"cancelled", "failed"} and (saved or {}).get("kind") == "deep_dive")
            if old.get("resumed_by") or not resumable or not saved or saved.get("version") != 1:
                raise HTTPException(409, "这一轮不能继续，或已经继续过，请重新载入会话。")
            payload = payload.model_copy(update={
                "action": "deep_dive" if saved.get("kind") == "deep_dive" else "chat",
                "messages": [Message.model_validate(m) for m in saved["messages"][-15:]] + [Message(role="user", content=CONTINUE_PROMPT)],
                "filters": SearchFilters.model_validate(saved["filters"]) if saved["filters"] is not None else None,
                "repositories": saved.get("repositories", []),
            })
            user_message = {"role": "user", "content": "继续上一轮探索，复用已有成果。"}
            previous = {k: old.get(k) for k in ("graph", "atlas", "checkpoint")}
        else:
            messages = [Message(role=m["role"], content=m["content"][:6000]) for m in session["messages"][-15:]]
            payload = payload.model_copy(update={"messages": [*messages, payload.messages[-1]]})
            previous = {"graph": session["view"].get("graph"), "atlas": session["view"].get("atlas")}
            previous["candidate_state"] = context["candidate_state"]
        if payload.action == "deep_dive" and not payload.resume:
            names = {r["name"].casefold() for r in (previous.get("graph") or {}).get("repos", [])}
            targets = {n.casefold() for n in payload.repositories}
            if not 2 <= len(targets) <= 7 or not targets <= names:
                raise HTTPException(422, "请从当前图谱选择 2–7 个项目深挖。")
            if context["scope"] and targets != {n.casefold() for n in context["scope"]}:
                raise HTTPException(409, "研究项目已固定，请返回探索另选项目。")
            projected = research.project(previous, payload.repositories)
            previous.update(graph=projected["graph"], atlas=projected.get("atlas"), candidate_state=None)
        previous["workspace"] = {"kind": context["kind"], "scope": context["scope"]}
        if context["scope"]:
            payload = payload.model_copy(update={"repositories": context["scope"], "filters": None})
        if len(_jobs) >= 32:
            del _jobs[next(iter(_jobs))]
        id = uuid4().hex
        record = {"id": id, "session_id": session_id, "status": "queued", "events": [], "metrics_version": 1,
                  "branch_id": context["branch_id"], "base_state_id": context["state_id"],
                  "mode": payload.action, "budget_unit": "model_calls" if payload.action == "deep_dive" else "steps",
                  "graph": previous.get("graph"), "atlas": previous.get("atlas"), "answer": "", "error": "",
                  "budget": {"used": 0, "limit": model_attempt_limit(len(set(payload.repositories)))
                             if payload.action == "deep_dive" else TOOL_LIMIT},
                  "checkpoint": previous.get("checkpoint") if payload.resume else {
                      "version": 1, "kind": payload.action, "search": None, "tool_history": [], "analyzed": False,
                      "candidate_pool": previous.get("candidate_state"),
                      "repositories": payload.repositories, "messages": [m.model_dump() for m in payload.messages],
                      "filters": payload.filters.model_dump(exclude_unset=True) if payload.filters is not None else None}}
        try:
            store.begin(record, user_message, payload.session_revision if payload.session_revision is not None else session["revision"],
                        payload.previous_run_id if payload.resume else None)
        except (SessionConflict, ValueError) as exc:
            raise HTTPException(409, str(exc)) from None
        except KeyError:
            raise HTTPException(404, "会话已删除，请重新载入。") from None
        _jobs[id] = {**record, "active": True, "cancel": Event()}
    _executor.submit(_work, id, payload, deepcopy(previous))
    return {"id": id, "session_id": session_id, "branch_id": record["branch_id"],
            "base_state_id": record["base_state_id"], "budget": record["budget"]}


@router.get("/runs/{id}")
def get(id: str):
    store = get_session_store()
    record = store.run(id)
    if record is None:
        raise HTTPException(404, "未找到此任务，请从会话历史重新打开。")
    session = store.get(record["session_id"])
    if session is None:
        raise HTTPException(404, "会话已删除。")
    result = public_run(record)
    if session["latest_run"] and session["latest_run"]["id"] == id:
        result["can_continue"] = session["latest_run"]["can_continue"]
    else:
        result["can_continue"] = False
    return {**result, "session_revision": session["revision"], "exploration": session["exploration"]}


@router.post("/runs/{id}/cancel")
def cancel(id: str):
    with _lock:
        if id not in _jobs or not _jobs[id]["active"]:
            raise HTTPException(409, "任务当前未在运行")
        _jobs[id]["cancel"].set()
    return {"status": "stopping"}
