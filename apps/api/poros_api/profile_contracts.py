"""Shared search context, independent of legacy ideation records."""

from typing import Literal

from pydantic import BaseModel, Field

Language = Literal["en", "zh"]
ProjectWeight = Literal["toy", "compact", "portfolio", "ambitious", "unspecified"]


class IntentSpec(BaseModel):
    schema_version: str = "intent_spec.v1"
    artifact_type: str = ""
    project_weight: ProjectWeight = "compact"
    skill_goals: list[str] = Field(default_factory=list)
    domain_interests: list[str] = Field(default_factory=list)
    avoid: list[str] = Field(default_factory=list)
    motivation: str = ""
    freeform_note: str = ""
    confidence: int = 40
    guide_enabled: bool = False
    guide_summary: str = ""


class UserProfile(BaseModel):
    schema_version: str = "user_profile.v1"
    role: str = "Agent Engineer"
    timebox: str = "compact"
    stacks: list[str] = Field(default_factory=lambda: ["Python", "TypeScript"])
    novelty: int = 68
    buildability: int = 74
    language: Language = "en"
    note: str = ""
    intent: IntentSpec = Field(default_factory=IntentSpec)
