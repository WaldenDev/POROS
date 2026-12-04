"""The single boundary between retrieved candidates and a newly published graph."""

from copy import deepcopy
from threading import Event

from pydantic import ValidationError

from poros_api.knowledge.atlas_store import AtlasStore
from poros_api.infra.github_client import GitHubProviderError
from poros_api.infra.llm import LLMProviderError, llm_available
from poros_api.knowledge.readme_baseline import BaselineReader, BaselineUnavailable, ReadingBudget, baseline_summary

MAX_PROJECTS = 4
REASONS = {
    "readme_unavailable": "README 暂不可用", "readme_empty": "README 为空",
    "readme_over_limit": "README 超出本轮完整阅读上限", "reading_budget": "本轮阅读预算已用完，后续可接着读",
    "deferred": "等待下一批分析", "invalid_citation": "原文引用未通过校验",
    "insufficient_readme_evidence": "README 未产出有依据的用途说明",
    "model_unavailable": "需要配置模型后完成基础分析", "model_error": "模型分析未完成，可重试",
    "source_error": "材料获取失败，可重试", "invalid_extraction": "分析格式未通过校验",
    "repository_identity_changed": "仓库身份发生变化，需重新检索", "cancelled": "已停止",
}


class GraphAdmission:
    def __init__(self, reader=None, available=None, budget=None):
        self.reader = reader
        self.available = llm_available if available is None else lambda: available
        self.budget = budget or ReadingBudget()
        self.attempted = {}

    def evidence(self, graph):
        ids = [r for r in (graph or {}).get("repos", []) if r.get("baseline_dossier_id")]
        if not ids:
            return []
        store = self.reader.store if self.reader else AtlasStore()
        items = []
        for repo in ids:
            dossier = store.library.dossier(repo["baseline_dossier_id"])
            if dossier and dossier["kind"] == "baseline" and dossier["understanding"]["repo_id"] == repo["id"]:
                item = dossier["understanding"]
                items.append({"name": item["name"], "facts": [{"kind": f["kind"], "claim": f["claim"], "url": f["citation"]["url"]}
                             for f in item["facts"][:8]], "unknowns": item.get("unknowns", []), "dossier_id": dossier["id"]})
        return items

    def project(self, candidates, *, previous=None, cancel=None, progress=None):
        from poros_api.exploration.explorer import cached

        cancel = cancel or Event()
        progress = progress or (lambda *_: None)
        repos = candidates.get("repos", [])
        accepted, states = [], []
        available = self.available()
        if self.reader is None and repos:
            self.reader = BaselineReader(AtlasStore(), cached)

        def result():
            ids = {r["id"] for r in accepted}
            graph = {**candidates, "repos": deepcopy(accepted),
                "edges": [e for e in candidates.get("edges", []) if e["source"] in ids and (e["target"] in ids or e["kind"] == "github_topic")],
                "candidates": deepcopy(repos), "candidate_edges": deepcopy(candidates.get("edges", [])),
                "admission": {"version": 1, "total": len(repos), "accepted": len(accepted),
                    "states": [{**s, "message": REASONS.get(s["reason"], "")} for s in states], "model_calls": self.budget.used}}
            if not accepted and previous and previous.get("repos"):
                graph = {**previous, "candidates": graph["candidates"], "candidate_edges": graph["candidate_edges"],
                         "admission": {**graph["admission"], "retained_previous": True}}
            return graph

        for index, repo in enumerate(repos):
            state = {"id": repo["id"], "name": repo["name"], "status": "pending", "reason": "deferred"}
            states.append(state)
            if cancel.is_set():
                state.update(reason="cancelled")
                continue
            try:
                verified = self.reader.verified(repo)
            except (OSError, ValueError):
                verified = None
            if verified:
                accepted.append({**repo, "baseline_summary": baseline_summary(verified)})
                state.update(status="ready", reason="", dossier_id=verified["id"])
                continue
            if not available:
                state.update(reason="model_unavailable")
                continue
            # Avoid repeated failed/paid attempts within the same interactive turn.
            key = repo["id"]
            if key not in self.attempted and len(self.attempted) >= MAX_PROJECTS:
                continue
            try:
                state.update(status="reading", reason="")
                progress(result(), f"正在分析 README：{repo['name']}（{index + 1}/{len(repos)}）")
                if key not in self.attempted:
                    self.attempted[key] = BaselineUnavailable("invalid_extraction")
                    self.attempted[key] = self.reader.read(repo, self.budget, cancel,
                        lambda done, total: progress(result(), f"{repo['name']} · README {done + 1}/{total} 段"))
                dossier = self.attempted[key]
                if isinstance(dossier, Exception):
                    raise dossier
                if cancel.is_set():
                    raise BaselineUnavailable("cancelled")
                accepted.append({**repo, "baseline_dossier_id": dossier["id"], "baseline_version": dossier["prompt_version"],
                                 "baseline_summary": baseline_summary(dossier)})
                state.update(status="ready", reason="", dossier_id=dossier["id"])
            except (BaselineUnavailable, LLMProviderError, GitHubProviderError, OSError, ValidationError) as exc:
                code = str(exc) if isinstance(exc, BaselineUnavailable) else "model_error" if isinstance(exc, LLMProviderError) else "invalid_extraction" if isinstance(exc, ValidationError) else "source_error"
                self.attempted[key] = BaselineUnavailable(code)
                state.update(status="pending", reason=code)
            progress(result(), f"已入图 {len(accepted)} 个；其余候选保留，未完成分析不会作为新节点展示")
        graph = result()
        pending = sum(s["status"] != "ready" for s in states)
        if pending:
            graph["warnings"] = list(dict.fromkeys([*graph.get("warnings", []), f"{pending} 个候选尚未完成 README 基础分析，未作为新节点入图。可指定项目重试或继续。"] ))
        return graph
