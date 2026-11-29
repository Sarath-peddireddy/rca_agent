"""Structured contract for client communication and engineering handoff."""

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


class ClientFacingRCA(StrictModel):
    incident_summary: str = Field(min_length=1)
    root_cause: str = Field(min_length=1)
    resolution: str = Field(min_length=1)
    prevention_corrective_actions: str = Field(min_length=1)
    final_assessment: str = Field(min_length=1)


class Citation(StrictModel):
    """Exact identifiers observed in read-only tool outputs."""

    log_ids: list[int] = Field(default_factory=list)
    failure_codes: list[str] = Field(default_factory=list)
    http_statuses: list[int] = Field(default_factory=list)
    source_file_refs: list[str] = Field(default_factory=list)


class RCAReport(StrictModel):
    verdict_category: VerdictCategory
    client_facing_rca: ClientFacingRCA
    engineering_recommendation: str = Field(min_length=1)
    citations: list[Citation] = Field(default_factory=list)
    confidence_score: float | None = Field(default=None, ge=0, le=1)
    needs_human_review: bool = True
