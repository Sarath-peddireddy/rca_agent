"""Structured five-section RCA report contract for later agent milestones."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class VerdictCategory(str, Enum):
    USER_BEHAVIOR = "USER_BEHAVIOR"
    CLIENT_MISCONFIGURATION = "CLIENT_MISCONFIGURATION"
    PRODUCT_BUG = "PRODUCT_BUG"
    FALSE_ALARM = "FALSE_ALARM"
    INSUFFICIENT_CONTEXT = "INSUFFICIENT_CONTEXT"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExecutiveVerdict(StrictModel):
    verdict_category: VerdictCategory
    summary: str = Field(min_length=1, description="Two-sentence executive summary.")


class CasePermissionSnapshot(StrictModel):
    case_id: str | None = None
    case_status: str | None = None
    client_id: str | None = None
    client_name: str | None = None
    client_config: dict[str, str | list[str] | None] = Field(default_factory=dict)
    os_platform: str | None = None
    app_version: str | None = None
    permissions: dict[str, str] = Field(default_factory=dict)
    network_type: str | None = None


class TimelineEvent(StrictModel):
    timestamp: str
    step_name: str
    description: str
    log_id: int | None = None


class ChronologicalTimeline(StrictModel):
    events: list[TimelineEvent] = Field(default_factory=list)


class EvidenceItem(StrictModel):
    explanation: str
    log_id: int | None = None
    http_status: int | None = None
    failure_code: str | None = None
    source_file_ref: str | None = None


class RootCauseEvidence(StrictModel):
    root_cause: str
    evidence: list[EvidenceItem] = Field(default_factory=list)


class TechTeamActionAndPrevention(StrictModel):
    immediate_action: str
    prevention_suggestion: str
    client_response_summary: str


class RCAReport(StrictModel):
    executive_verdict: ExecutiveVerdict
    case_and_permission_snapshot: CasePermissionSnapshot
    chronological_timeline: ChronologicalTimeline
    root_cause_evidence: RootCauseEvidence
    tech_team_action_and_prevention_suggestions: TechTeamActionAndPrevention
