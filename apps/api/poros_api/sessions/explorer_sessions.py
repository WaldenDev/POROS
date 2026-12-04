"""Session snapshots are separate from agent execution and private checkpoints."""

import json
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from poros_api.sessions.explorer_session_store import SessionConflict, get_session_store

router = APIRouter(prefix="/api/explore/sessions")


class SessionUI(BaseModel):
    draft: str = Field(default="", max_length=4000)
    starChoice: str = Field(default="auto", pattern=r"^(auto|0|100|500|1000|5000|10000|50000)$")
    viewMode: Literal["graph", "list"] = "graph"
    showTopics: bool = False
    showLinks: bool = True
    topic: str = Field(default="", max_length=100)
    panel: Literal["projects", "routes"] = "projects"
    routeId: str = Field(default="", max_length=200)
    selected_ids: list[str] = Field(default_factory=list, max_length=7)


class SessionView(BaseModel):
    graph: dict | None = None
    atlas: dict | None = None
    ui: SessionUI = Field(default_factory=SessionUI)

    @model_validator(mode="after")
    def bounded(self):
        if len(json.dumps(self.model_dump(), ensure_ascii=False).encode()) > 3_000_000:
            raise ValueError("Session snapshot is too large")
        if self.graph is not None:
            repos, edges = self.graph.get("repos"), self.graph.get("edges")
            if not isinstance(repos, list) or len(repos) > 120 or not isinstance(edges, list) or len(edges) > 2400:
                raise ValueError("Invalid graph snapshot")
            if any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not isinstance(r.get("name"), str)
                   or not isinstance(r.get("topics", []), list) for r in repos):
                raise ValueError("Invalid repository snapshot")
        return self


class SaveView(BaseModel):
    revision: int = Field(ge=0)
    view: SessionView
    replace_candidates: bool = False


class NavigateExploration(BaseModel):
    revision: int = Field(ge=0)
    action: Literal["checkout", "fork", "rename", "open", "research"]
    state_id: str | None = None
    branch_id: str | None = None
    title: str | None = Field(default=None, max_length=80)
    repositories: list[str] = Field(default_factory=list, max_length=7)

    @model_validator(mode="after")
    def valid(self):
        if self.action == "rename" and (not self.title or not self.title.strip()):
            raise ValueError("分支名称不能为空")
        return self


@router.get("/{id}/exploration")
def exploration(id: str):
    try:
        return get_session_store().exploration_tree(id)
    except KeyError:
        raise HTTPException(404, "未找到此探索") from None


@router.post("/{id}/exploration")
def navigate_exploration(id: str, request: NavigateExploration):
    try:
        return get_session_store().navigate(id, **request.model_dump())
    except KeyError:
        raise HTTPException(404, "未找到此探索节点或分支") from None
    except (SessionConflict, ValueError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/{id}/states/{state_id}")
def preview_state(id: str, state_id: str):
    try:
        return get_session_store().preview(id, state_id)
    except KeyError:
        raise HTTPException(404, "未找到此探索记录") from None


class ManageSession(BaseModel):
    revision: int = Field(ge=0)
    action: Literal["rename", "delete"]
    title: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def valid_title(self):
        if self.action == "rename" and (self.title is None or not self.title.strip()):
            raise ValueError("会话名称不能为空")
        return self


class RestoreGraph(BaseModel):
    revision: int = Field(ge=0)
    version_id: int = Field(gt=0)


@router.get("/{id}/graph-history")
def graph_versions(id: str, window: bool = False):
    try:
        return get_session_store().graph_navigation(id, window=window)
    except KeyError:
        raise HTTPException(404, "未找到此会话") from None


@router.post("/{id}/graph-history/restore")
def restore_graph(id: str, request: RestoreGraph):
    try:
        return get_session_store().restore_graph(id, request.revision, request.version_id)
    except KeyError:
        raise HTTPException(404, "未找到此会话或图谱版本") from None
    except SessionConflict as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("")
def list_sessions():
    store = get_session_store()
    return {"sessions": store.list()}


@router.post("")
def create_session():
    return get_session_store().create()


@router.get("/{id}")
def get_session(id: str):
    result = get_session_store().get(id)
    if result is None:
        raise HTTPException(404, "未找到此会话")
    return result


@router.post("/{id}/manage")
def manage_session(id: str, request: ManageSession):
    try:
        return get_session_store().manage(id, request.revision, request.action, request.title)
    except KeyError:
        raise HTTPException(404, "未找到此会话") from None
    except SessionConflict as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{id}/view")
def save_view(id: str, request: SaveView):
    try:
        store = get_session_store()
        revision = store.save_view(id, request.revision, request.view.model_dump(), replace_candidates=request.replace_candidates)
        return {"revision": revision, "exploration": store.exploration_position(id)}
    except KeyError:
        raise HTTPException(404, "未找到此会话") from None
    except SessionConflict as exc:
        raise HTTPException(409, str(exc)) from None
