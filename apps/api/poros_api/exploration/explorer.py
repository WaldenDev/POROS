"""Independent repository exploration; no profile or idea-generation dependency."""

from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from urllib.parse import quote
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from poros_api.infra.github_client import GitHubClient, GitHubProviderError
from poros_api.exploration.expansion_contracts import ExpansionRequest
from poros_api.exploration.explorer_expansion import expand_repository, repo_path
from poros_api.knowledge.atlas_contracts import MAX_REPOS
from poros_api.exploration.explorer_filters import SearchFilters, apply_filters, matches_filters
from poros_api.infra.llm import llm_available

router = APIRouter(prefix="/api/explore")
_cache: dict = {}
_lock = Lock()


class ExploreRequest(BaseModel):
    query: str = Field(default="", max_length=120)
    page: int = Field(default=1, ge=1, le=5)
    filters: SearchFilters = Field(default_factory=SearchFilters)
    stream: bool = False


class AdmissionRetry(BaseModel):
    graph: dict
    stream: bool = False

    @field_validator("graph")
    @classmethod
    def bounded_graph(cls, value):
        from poros_api.sessions.explorer_sessions import SessionView
        from poros_api.knowledge.atlas_sources import NAME
        SessionView.model_validate({"graph": value})
        candidates = value.get("candidates", [])
        if not isinstance(candidates, list) or len(candidates) > 120:
            raise ValueError("Too many candidates")
        for field in ("edges", "candidate_edges"):
            edges = value.get(field, [])
            if not isinstance(edges, list) or len(edges) > 2400 or any(not isinstance(e, dict) or
                    not all(isinstance(e.get(k), str) for k in ("source", "target", "kind")) for e in edges):
                raise ValueError("Invalid candidate edges")
        for repo in [*candidates, *value.get("repos", [])]:
            if (not isinstance(repo, dict) or not isinstance(repo.get("id"), str)
                    or not isinstance(repo.get("name"), str) or not NAME.fullmatch(repo["name"])):
                raise ValueError("Invalid repository candidate")
        admission = value.get("admission") or {}
        if not isinstance(admission, dict):
            raise ValueError("Invalid admission state")
        states = admission.get("states", [])
        if not isinstance(states, list) or len(states) > 120 or any(not isinstance(s, dict) or
                not isinstance(s.get("id"), str) or not isinstance(s.get("reason", ""), str) for s in states):
            raise ValueError("Invalid candidate states")
        return value


@router.post("/admission")
def retry_admission(payload: AdmissionRetry):
    from poros_api.knowledge.graph_admission import GraphAdmission
    from poros_api.knowledge.admission_stream import stream_admission
    graph = payload.graph
    existing = {r["id"]: r for r in graph.get("repos", [])}
    candidates = {r["id"]: existing.get(r["id"], r) for r in graph.get("candidates", [])}
    candidates.update(existing)
    pending = {s["id"]: s.get("reason") for s in (graph.get("admission") or {}).get("states", [])}
    ordered = sorted(candidates.values(), key=lambda r: 2 if r.get("baseline_dossier_id") else
                     0 if pending.get(r["id"]) in {"deferred", "reading_budget"} else 1)
    edges = {(e["source"], e["target"], e["kind"]): e for e in [*graph.get("edges", []), *graph.get("candidate_edges", [])]}
    proposed = {**graph, "repos": ordered, "edges": list(edges.values()), "warnings": []}
    if payload.stream:
        return stream_admission(lambda: proposed, previous=graph)
    return GraphAdmission().project(proposed, previous=graph)


def cached(path, params=None):
    key = (path, tuple(sorted((params or {}).items())))
    with _lock:
        entry = _cache.get(key)
        if entry and monotonic() - entry[0] < 300:
            return entry[1]
    value = GitHubClient().request_json(path, params)
    with _lock:
        if len(_cache) >= 128:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (monotonic(), value)
    return value


def normalize(item):
    return {
        "id": str(item["id"]),
        "name": item["full_name"],
        "url": item["html_url"],
        "description": item.get("description") or "",
        "stars": item.get("stargazers_count", 0),
        "language": item.get("language") or "Other",
        "topics": item.get("topics", [])[:6],
        "updated": item.get("pushed_at"),
        "avatar": item.get("owner", {}).get("avatar_url", ""),
    }


def explore(payload: ExploreRequest):
    today = datetime.now(timezone.utc).date()
    date = (today - timedelta(days=90)).isoformat()
    recent_floor = "stars:>100" if payload.filters.min_stars is None else ""
    established_floor = "stars:>500" if payload.filters.min_stars is None else ""
    queries = (
        [(payload.query.strip() + ("" if "archived:false" in payload.query else " archived:false"), "关键词匹配")]
        if payload.query.strip()
        else [
            (f"created:>{date} {recent_floor} archived:false", "近期创建"),
            (f"topic:developer-tools {established_floor} archived:false", "开发工具"),
            (f"topic:self-hosted {established_floor} archived:false", "自托管生态"),
        ]
    )
    nodes, edges, warnings, lanes = {}, [], [], []
    for query, reason in queries:
        query = apply_filters(query + " is:public", payload.filters, today)
        try:
            result = cached(
                "/search/repositories",
                {
                    "q": query,
                    "per_page": 12,
                    "page": payload.page,
                    "sort": "stars" if not payload.query.strip() else "best-match",
                },
            )
            if result.get("incomplete_results"):
                warnings.append("GitHub 返回了部分匹配结果")
            lane = []
            for item in result.get("items", []):
                if (
                    item.get("private")
                    or item.get("archived")
                    or not matches_filters(item, payload.filters, today)
                ):
                    continue
                node = normalize(item)
                node["reason"] = reason
                lane.append(node)
            lanes.append(lane)
        except (GitHubProviderError, OSError):
            warnings.append(f"{reason}暂不可用，请稍后重试")
    # Keep the debugging cohort small without letting the first browse lane monopolize it.
    for index in range(12):
        for lane in lanes:
            if index < len(lane) and len(nodes) < MAX_REPOS:
                node = lane[index]
                nodes.setdefault(node["id"], node)
    if not lanes and warnings:
        raise HTTPException(502, "GitHub 检索失败，请检查令牌、网络或限流状态")
    for node in nodes.values():
        for topic in node["topics"]:
            edges.append(
                {
                    "source": node["id"],
                    "target": "topic:" + topic,
                    "kind": "github_topic",
                    "evidence_url": node["url"],
                }
            )
    return {
        "schema_version": "explore.v1",
        "analysis_available": llm_available(),
        "repos": list(nodes.values()),
        "edges": edges,
        "warnings": warnings,
        "filters": payload.filters.model_dump(),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/search")
def search(payload: ExploreRequest):
    from poros_api.knowledge.graph_admission import GraphAdmission
    from poros_api.knowledge.admission_stream import stream_admission
    if payload.stream:
        return stream_admission(lambda: explore(payload))
    return GraphAdmission().project(explore(payload))


@router.get("/repos/{owner}/{name}")
def detail(owner: str, name: str):
    try:
        item = cached(f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}")
        return {
            **normalize(item),
            "license": (item.get("license") or {}).get("spdx_id"),
            "homepage": item.get("homepage"),
            "open_issues": item.get("open_issues_count", 0),
        }
    except (GitHubProviderError, OSError) as exc:
        raise HTTPException(502, "仓库详情暂不可用") from exc


@router.post("/repos/{owner}/{name}/expand")
def expand(owner: str, name: str, payload: ExpansionRequest = ExpansionRequest()):
    from poros_api.knowledge.graph_admission import GraphAdmission
    from poros_api.knowledge.admission_stream import stream_admission
    if payload.stream:
        return stream_admission(lambda: expand_candidates(owner, name, payload))
    return GraphAdmission().project(expand_candidates(owner, name, payload))


def expand_candidates(owner: str, name: str, payload: ExpansionRequest):
    try:
        source = cached(repo_path(owner + "/" + name))
        if source.get("private"):
            raise HTTPException(404, "关联探索仅支持公开仓库。")
        result = expand_repository(source, payload, cached, normalize)
        repos = {r["id"]: r for r in [normalize(source), *result.get("repos", [])]}
        return {**result, "repos": list(repos.values())}
    except (GitHubProviderError, OSError, RuntimeError) as exc:
        raise HTTPException(
            502, "关联探索暂不可用，请检查 GitHub / 模型服务后重试。"
        ) from exc
