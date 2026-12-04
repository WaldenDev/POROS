"""Search planning contract shared by the Explorer and development engines."""

from pydantic import BaseModel


class SearchBrief(BaseModel):
    schema_version: str = "search_brief.v1"
    pivot: str
    role_id: str
    profile_hint: str
    search_intent: str
    query_families: list[str]
    avoid_directions: list[str]
    fit_rubric: list[str]
    provider: str = "rules"
