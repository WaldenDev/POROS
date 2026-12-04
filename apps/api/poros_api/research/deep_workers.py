"""Bounded parallel ReAct workers; the coordinator remains the only final author."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
import logging

from pydantic import ValidationError

from poros_api.research.deep_context import build_context, serialized
from poros_api.research.deep_contracts import MAX_PROJECTS, WORKER_ATTEMPTS, ResearchTask, WorkerAction
from poros_api.research.deep_feedback import record_observation, validation_feedback
from poros_api.research.deep_prompt import WORKER_SYSTEM
from poros_api.research.deep_reports import accept_report
from poros_api.research.deep_sources import DeepSourceError
from poros_api.research.deep_tasks import MAX_TASKS, create_task, merge_task, project_tasks, task_id, task_reports
from poros_api.research.deep_tools import tool_failure
from poros_api.infra.llm_budget import AttemptBudget, ModelBudgetExceeded, attempt_context
from poros_api.infra.llm_contracts import LLMProviderError

COORDINATOR_RESERVE = 3
logger = logging.getLogger(__name__)


class ResearchTeam:
    def __init__(self, state, tools, complete, update, budget, cancel):
        self.state, self.tools, self.complete = state, tools, complete
        self.update, self.budget, self.cancel = update, budget, cancel
        state.setdefault("research_tasks", {})
        state.setdefault("pending_research", [])

    def resume(self):
        pending = self.state["pending_research"]
        if pending:
            self.delegate([ResearchTask.model_validate({key: self.state["research_tasks"][id][key]
                                                       for key in ("question", "repo_ids")}) for id in pending])

    def delegate(self, specs):
        if not 1 <= len(specs) <= MAX_PROJECTS:
            raise DeepSourceError("delegate_needs_one_to_seven_tasks")
        tasks = self.state["research_tasks"]
        specs = project_tasks(self.state, specs, fill_missing=not tasks)
        ids = [task_id(spec) for spec in specs]
        if len(tasks.keys() | set(ids)) > MAX_TASKS:
            raise DeepSourceError("research_task_limit", details={"hint": "Reuse existing research findings and synthesize."})
        pending = [id for id in ids if tasks.get(id, {}).get("status") != "completed"]
        allowance = min(WORKER_ATTEMPTS,
                        max(0, self.budget.limit - self.budget.used - COORDINATOR_RESERVE) // max(1, len(pending)))
        if pending and allowance < 2:
            raise DeepSourceError("insufficient_worker_budget", details={
                "hint": "Use existing findings to finish or pause. Worker calls and retries share the global budget."})
        for id, spec in zip(ids, specs):
            if id not in tasks:
                tasks[id] = create_task(self.state, spec)
        self.state["pending_research"] = pending
        self.update(event=f"正在分工研究，{len(pending)} 个项目各由一个研究 Agent 调查" if pending else "已复用完成的子任务")
        # Context propagation preserves cancellation, model metrics and provider retry settings.
        # Tool/storage operations are serialized; independent model requests run concurrently.
        with ThreadPoolExecutor(max_workers=max(1, len(pending)), thread_name_prefix="poros-research") as pool:
            futures = {pool.submit(copy_context().run, self._run, tasks[id], allowance): id for id in pending}
            for future in as_completed(futures):
                id = futures[future]
                try:
                    future.result()
                except Exception as exc:
                    logger.error("Research worker failed type=%s", type(exc).__name__)
                    with self.tools.lock:
                        tasks[id].update(status="failed", stop_reason="worker_error",
                                         error={"code": "worker_error", "exception_type": type(exc).__name__})
                        merge_task(self.state, tasks[id])
                        self.update(event="一个研究子任务中断，已保留其他成果")
        self.state["pending_research"] = [id for id in pending if tasks[id]["status"] != "completed"]
        self.update(event="研究子任务已返回，由主代理综合判断")
        return {"tool": "delegate", "tasks": [report for report in task_reports(self.state) if report["id"] in ids]}

    def _run(self, task, allowance):
        state = task["state"]
        budget = AttemptBudget(limit=allowance, parent=self.budget)
        prior_attempts = task["attempts"]

        def update(event=None):
            with self.tools.lock:
                task["attempts"] = prior_attempts + budget.used
                merge_task(self.state, task)
                self.update(event=("研究子任务：" + event) if event else None)

        def stop(status, reason, error=None):
            with self.tools.lock:
                task.update(status=status, stop_reason=reason, error=error)
                update(event="已保留调查材料" if status != "completed" else "已提交调查发现")

        with self.tools.lock:
            task.update(status="running", error=None, stop_reason=None)
            update(event=task["question"])
        with attempt_context(budget):
            for _ in range(12):
                if self.cancel.is_set():
                    stop("paused", "user_cancelled")
                    return
                try:
                    with self.tools.lock:
                        prompt = build_context(state, max(0, allowance - budget.used),
                                               action_schema=WorkerAction, role="researcher")
                    action = WorkerAction.model_validate(self.complete(WORKER_SYSTEM, serialized(prompt)))
                except ModelBudgetExceeded:
                    stop("paused", "worker_budget")
                    return
                except LLMProviderError as exc:
                    stop("paused" if self.cancel.is_set() else "failed",
                         "user_cancelled" if self.cancel.is_set() else "model_error", exc.diagnostic())
                    return
                except DeepSourceError:
                    stop("paused", "context_limit")
                    return
                except ValidationError as exc:
                    with self.tools.lock:
                        state["history"].append({"tool": "decision", "error": "worker_action_schema",
                                                 "fields": validation_feedback(exc)})
                        update()
                    continue
                if self.cancel.is_set():
                    stop("paused", "user_cancelled")
                    return
                with self.tools.lock:
                    if action.focus.strip():
                        state["focus"] = action.focus.strip()
                    try:
                        if action.tool == "finish":
                            if any(f.facts for f in action.findings) and sum(len(i["facts"]) for i in self.state["items"].values()) >= 512:
                                raise DeepSourceError("fact_limit")
                            task.update(accept_report(state, action, self.tools.store))
                            stop("completed", "reported")
                            return
                        if budget.used >= allowance:
                            raise DeepSourceError("worker_final_call_requires_report", details={
                                "hint": "The final call is reserved for finish with grounded findings or explicit evidence gaps."})
                        observed = self.tools.execute(action, state, update)
                        record_observation(state, action, observed)
                    except (OSError, ValueError, KeyError) as exc:
                        record_observation(state, action, tool_failure(action, exc))
                    update()
            stop("paused", "worker_step_limit")
