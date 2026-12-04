"""Small action vocabulary for optional, read-only multi-project deep dives."""

from typing import Literal

from pydantic import Field

from poros_api.knowledge.atlas_contracts import FactDraft, Quote, RelationDraft, StrictModel
from poros_api.research.deep_prompt import SYSTEM as SYSTEM

LIMIT = 20
MAX_PROJECTS = 7
WORKER_ATTEMPTS = 8
COORDINATOR_ATTEMPTS = 4
VERSION = "deep-dive.9"


def model_attempt_limit(project_count):
    return max(LIMIT, WORKER_ATTEMPTS * min(MAX_PROJECTS, project_count) + COORDINATOR_ATTEMPTS)


class FileRead(StrictModel):
    path: str = Field(min_length=1, max_length=512)
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class DeepFact(FactDraft):
    repo_id: str


class LineCitation(StrictModel):
    window_id: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class LineFact(DeepFact):
    citation: LineCitation


class DeepRelation(RelationDraft):
    kind: Literal["same_problem", "complements", "integrates"]
    fact_ids: list[str] = Field(min_length=1, max_length=48)
    integration_quote: Quote | None = None
    design_question: str = Field(default="", max_length=180)
    significance: str = Field(default="", max_length=700)


class PairVerdict(StrictModel):
    source: str
    target: str
    status: Literal["supported", "insufficient"]
    reason: str = Field(min_length=4, max_length=280)


class ResearchTask(StrictModel):
    question: str = Field(min_length=8, max_length=500)
    repo_ids: list[str] = Field(min_length=1, max_length=7)


class DeepAction(StrictModel):
    tool: Literal["repo_map", "search_code", "read_symbol", "follow_symbol",
                  "list_files", "read_files", "recall_context", "record_facts", "delegate", "finish"]
    repo_id: str = ""
    directory: str = Field(default="", max_length=512)
    query: str = Field(default="", max_length=200)
    symbol_id: str = Field(default="", max_length=64)
    offset: int = Field(default=0, ge=0, le=5000)
    references: list[str] = Field(default_factory=list, max_length=4)
    section: Literal["readings", "navigation", "facts", "library"] = "readings"
    files: list[FileRead] = Field(default_factory=list, max_length=4)
    facts: list[object] = Field(default_factory=list, max_length=12)
    relations: list[object] = Field(default_factory=list, max_length=24)
    pairs: list[object] = Field(default_factory=list, max_length=21)
    focus: str = Field(default="", max_length=280)
    summary: str = Field(default="", max_length=2000)
    open_questions: list[str] = Field(default_factory=list, max_length=5)
    tasks: list[ResearchTask] = Field(default_factory=list, max_length=MAX_PROJECTS)


class ResearchFinding(StrictModel):
    claim: str = Field(min_length=4, max_length=700)
    fact_ids: list[str] = Field(default_factory=list, max_length=12)
    facts: list[LineFact] = Field(default_factory=list, max_length=6)


class WorkerAction(DeepAction):
    tool: Literal["repo_map", "search_code", "read_symbol", "follow_symbol",
                  "list_files", "read_files", "recall_context", "record_facts", "finish"]
    fact_ids: list[str] = Field(default_factory=list, max_length=48)
    findings: list[ResearchFinding] = Field(default_factory=list, max_length=8)
