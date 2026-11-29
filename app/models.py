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
# Stop / withdrawal orders ("撤播单")
# ---------------------------------------------------------------------------


class StopOrderIn(_In):
    """Body for POST /stop-orders.

    ``request_no`` is the operator's idempotency key: re-sending the same
    number with the same creative and affected issues returns the original
    order; the same number with different content is refused.
    """

    request_no: str = Field(min_length=1, description="Operator idempotency key")
    creative_id: str = Field(min_length=1)
    episode_ids: list[str] = Field(
        min_length=1, description="The issues the creative is withdrawn from"
    )

    @field_validator("episode_ids")
    @classmethod
    def _unique_episodes(cls, value: list[str]) -> list[str]:
        return _unique(value)


class StopOrderOut(BaseModel):
    stop_order_id: int
    request_no: str
    creative_id: str
    episode_ids: list[str]
    status: str
    accepted_at: str
    replayed: bool = False
    # Confirmed stop positions: never broadcast, removed from the playlist.
    confirmed_positions: int = 0
    # Positions still awaiting the player's confirmation.
    pending_positions: int = 0
    released_occupancy: int = 0


class StopPositionOut(BaseModel):
    """One claimed position the withdrawal order applies to."""

    stop_order_id: int
    claim_id: int
    slot_id: str
    episode_id: str
    claim_item_position: int
    creative_id: str
    contract_id: str | None
    # pending_player | confirmed | aired
    state: str
    # accepted | confirmed | report_recorded | not_played | superseded | None
    outcome: str | None = None
    confirmation_id: int | None = None
    confirmed_at: str | None = None
    released: bool = False
    facts: list[dict] = Field(default_factory=list)
    recall: dict | None = None


class StopConfirmIn(_In):
    """Body for POST /stop-orders/{id}/confirmations.

    One line per position inside a claimed segment that was never broadcast
    and has been taken off the player's local playlist.
    """

    claim_id: int
    confirmation_id: str = Field(min_length=1, description="Player idempotency key")
    positions: list[int] = Field(min_length=1)

    @field_validator("positions")
    @classmethod
    def _unique_positions(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("positions contains duplicates")
        return value


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


class AuditEntryOut(_In):
    audit_id: int
    at: str
    actor: str
    action: str
    entity: str
    entity_id: str
    detail: dict


# ---------------------------------------------------------------------------
# Revenue share (network -> affiliate station split)
# ---------------------------------------------------------------------------


class ShareContractIn(_In):
    """Registers the fixed per-play share for an existing contract.

    ``share_amount`` is a positive integer amount of cents; the same amount is
    paid for every counted full play, up to ``committed_plays`` plays.
    """

    contract_id: str = Field(min_length=1)
    share_amount: int = Field(gt=0, description="Cents paid per counted full play")
    committed_plays: int = Field(gt=0, description="At most this many plays are ever paid")


class ShareStationIn(_In):
    contract_id: str = Field(min_length=1)
    episode_id: str = Field(min_length=1)
    station_id: str = Field(min_length=1)


class ShareEntryOut(BaseModel):
    entry_id: int
    contract_id: str
    seq: int
    ordinal: int
    station_id: str
    amount: int
    episode_id: str
    slot_id: str
    slot_position: int
    claim_id: int
    fact_id: int
    claim_item_position: int


class StationBalanceOut(BaseModel):
    station_id: str
    accrued: int          # total currently counted for this station, cents
    paid: int             # payouts that succeeded
    in_flight: int        # approved/unknown payouts still occupying quota
    receivable: int       # max(0, accrued - paid - in_flight)
    deductible: int       # max(0, paid - accrued); offset by future income only
    detail_count: int


# ---------------------------------------------------------------------------
# Payout on behalf
# ---------------------------------------------------------------------------


class PayoutIn(_In):
    request_no: str = Field(min_length=1, description="Operator idempotency key")
    station_id: str = Field(min_length=1)
    amount: int = Field(gt=0, description="Positive integer amount in cents")


class PayoutOut(BaseModel):
    payout_id: int
    request_no: str
    remote_order_no: str
    station_id: str
    amount: int
    status: str           # pending / succeeded / failed
    created_at: str
    decided_at: str | None = None
    last_error: str | None = None
    remote_state: str | None = None
    replayed: bool = False


class PayoutEventOut(BaseModel):
    event_id: int
    at: str
    kind: str
    outcome: str
    detail: dict


# ---------------------------------------------------------------------------
# Advertiser billing and payment application
# ---------------------------------------------------------------------------

_MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


class EpisodeBillingMonthIn(_In):
    """Back-fill of an issue's attribution month (YYYY-MM); fixed once set."""

    billing_month: str = Field(pattern=_MONTH_PATTERN)


class ContractPriceIn(_In):
    """Fixed unit price per full play, in positive integer cents."""

    unit_price: int = Field(gt=0, description="Cents charged per complete full play")


class BillingCloseIn(_In):
    """Optional explicit close month; otherwise the next natural month."""

    billing_month: str | None = Field(default=None, pattern=_MONTH_PATTERN)


class PaymentIn(_In):
    """Operator records an advertiser payment; the serial number is unique."""

    serial_no: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    amount: int = Field(gt=0, description="Positive integer amount in cents")
