"""Pydantic request/response schemas for the ad-break service.

Numbers are integers throughout.  An ad break ("slot") has an integer second
capacity and an integer item cap.  A creative has a fixed integer duration.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _In(BaseModel):
    """Input models reject unknown fields so typos fail loudly."""

    model_config = ConfigDict(extra="forbid")


def _unique(value: list[str]) -> list[str]:
    if len(set(value)) != len(value):
        raise ValueError("list contains duplicates")
    return value


# ---------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------


class EpisodeIn(_In):
    id: str = Field(min_length=1)
    season_id: str = Field(min_length=1)
    position: int = Field(ge=0, description="Chronological order inside the season")
    title: str = ""


class SlotIn(_In):
    id: str = Field(min_length=1)
    episode_id: str = Field(min_length=1)
    position: int = Field(ge=0, description="Order of the ad break inside the episode")
    capacity_seconds: int = Field(ge=0)
    max_items: int = Field(ge=0)


class CreativeIn(_In):
    id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    exclusive_category: str = Field(min_length=1)
    duration_seconds: int = Field(gt=0)


class ContractIn(_In):
    id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    required_plays: int = Field(ge=0, description="Plays required over the whole season")
    per_episode_cap: int = Field(ge=0, description="Max plays of this contract in one episode")
    priority: int = Field(description="Strictly ordered; higher number wins")
    episode_ids: list[str] = Field(min_length=1)
    creative_ids: list[str] = Field(default_factory=list)

    @field_validator("episode_ids", "creative_ids")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        return _unique(value)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


class PlanItemOut(BaseModel):
    slot_id: str
    position: int
    creative_id: str
    client_id: str
    exclusive_category: str
    contract_id: str | None
    duration_seconds: int


class SlotPlanOut(BaseModel):
    slot_id: str
    episode_id: str
    capacity_seconds: int
    placed_seconds: int
    items: list[PlanItemOut]


class ContractCoverageOut(BaseModel):
    contract_id: str
    client_id: str
    priority: int
    required_plays: int
    played_plays: int
    reserved_plays: int
    planned_plays: int
    projected_plays: int
    required_gap: int
    # Best case if this contract alone had every remaining free slot.
    attainable_max: int
    impossible: bool


class PlanOut(BaseModel):
    plan_id: int
    revision: int
    status: str
    algorithm: str
    objective_value: int
    # objective contribution per priority tier, highest tier first
    tier_objective: dict[str, int]
    contracts: list[ContractCoverageOut]
    slots: list[SlotPlanOut]
    total_gap: int
    impossible_contracts: list[str]
    created_at: str
    claimed_at: str | None = None
    superseded_by: int | None = None


class ClaimRequest(_In):
    """Body for POST /plans/{id}/claims.

    ``slot_ids`` selects which planned segments the player takes; omitted means
    every segment in the plan.  Claiming is all-or-nothing: if any requested
    segment is already locked the call fails without taking any.
    """

    slot_ids: list[str] | None = None

    @field_validator("slot_ids")
    @classmethod
    def _unique_slots(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            return _unique(value)
        return value


# ---------------------------------------------------------------------------
# Claims / playback
# ---------------------------------------------------------------------------


class ClaimOut(BaseModel):
    claim_id: int
    plan_id: int
    plan_revision: int
    slot_id: str
    status: str
    items: list[PlanItemOut]
    placed_seconds: int
    capacity_seconds: int
    claimed_at: str
    returned_at: str | None = None


class ReportItemIn(_In):
    creative_id: str = Field(min_length=1)
    position: int = Field(ge=0, description="Position inside the claimed segment")
    outcome: Literal["played", "short_play", "not_played"]
    actual_seconds: int | None = Field(
        default=None,
        ge=0,
        description="Aired seconds for short_play; informational, never converts to plays",
    )


class ReportIn(_In):
    claim_id: int
    report_id: str = Field(min_length=1, description="Player idempotency key")
    items: list[ReportItemIn]
    reported_at: str | None = None


class CorrectionIn(_In):
    """Replaces an earlier report; must reference the report being corrected."""

    supersedes_report_id: str = Field(min_length=1)
    correction_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    items: list[ReportItemIn]
    corrected_at: str | None = None


class PlaybackFactOut(BaseModel):
    fact_id: int
    claim_id: int
    report_id: str
    slot_id: str
    creative_id: str
    contract_id: str | None
    position: int
    outcome: str
    counts: bool
    actual_seconds: int | None
    recorded_at: str


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


class AuditEntryOut(BaseModel):
    audit_id: int
    at: str
    actor: str
    action: str
    entity: str
    entity_id: str
    detail: dict
