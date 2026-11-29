"""Exact lexicographic planner.

The problem is small by construction (<= 10 contracts, <= 6 episodes, 3 ad
breaks each) and the brief explicitly allows exact enumeration.  We model it
as a binary integer program and solve one MILP per priority tier, pinning each
tier's optimum before moving down.  That yields a *lexicographic* optimum:
first maximise the total plays deliverable for the highest priority tier, then
the next, and so on, with no fairness requirement inside a tier.

Hard constraints, all from the brief:

* slot capacity in integer seconds and item count cap;
* at most one creative per client per ad break;
* at most one creative per exclusive category per ad break;
* a contract may not be planned beyond its remaining demand
  (``required - already played - pending claims``);
* a contract may not exceed its per-episode cap, net of already played and
  pending items in that episode.

The module is pure: no database, no clock, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csr_matrix


class PlanningError(RuntimeError):
    """Raised when the solver reports an unexpected status."""


@dataclass(frozen=True)
class CreativeSpec:
    id: str
    client_id: str
    category: str
    duration_seconds: int


@dataclass(frozen=True)
class SlotSpec:
    id: str
    episode_id: str
    capacity_seconds: int
    max_items: int


@dataclass(frozen=True)
class ContractSpec:
    id: str
    client_id: str
    priority: int
    episode_ids: frozenset[str]
    creative_ids: frozenset[str]  # empty means: any creative of the client
    remaining_total: int
    remaining_per_episode: dict[str, int] = field(default_factory=dict)
    # Optional extra per-creative allowance, on top of the contract's own
    # rules.  The recall path uses it to fence off a withdrawn creative while
    # still letting the contract use any other compliant creative of its own.
    creative_allocations: dict[str, int] = field(default_factory=dict)

    def eligible_creative(self, creative: CreativeSpec) -> bool:
        if creative.client_id != self.client_id:
            return False
        if self.creative_ids and creative.id not in self.creative_ids:
            return False
        if self.creative_allocations and creative.id not in self.creative_allocations:
            return False
        return True


@dataclass(frozen=True)
class Placement:
    slot_id: str
    creative_id: str
    contract_id: str


@dataclass
class PlanResult:
    placements: list[Placement]
    objective_value: int
    tier_totals: dict[int, int]
    planned_per_contract: dict[str, int]
    algorithm: str = "milp-lexicographic"


# ---------------------------------------------------------------------------
# Internal MILP machinery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Var:
    contract_id: str
    slot_index: int
    creative_id: str
    client_id: str
    category: str
    duration: int
    priority: int


def _build_vars(
    slots: list[SlotSpec],
    contracts: list[ContractSpec],
    creatives: dict[str, CreativeSpec],
    per_creative: bool = False,
) -> list[_Var]:
    """One variable per (contract, slot, creative class).

    Creatives that share a client, exclusive category and duration are
    interchangeable for every constraint in the model (a slot takes at most
    one creative of a client and at most one of a category), so they collapse
    to a single representative.  This keeps the MILP small without losing any
    feasible schedule.  The exception is a withdrawal: it fences off one
    *creative*, so ``per_creative`` keeps one class per creative (and so does
    a contract carrying an explicit per-creative allowance).
    """
    variables: list[_Var] = []
    for contract in contracts:
        if contract.remaining_total <= 0:
            continue
        eligible = [
            creatives[cid]
            for cid in sorted(creatives)
            if contract.eligible_creative(creatives[cid])
        ]
        if not eligible:
            continue
        classes: dict[tuple[str, str], CreativeSpec] = {}
        if per_creative or contract.creative_allocations:
            # Do not let two creatives with the same category collapse into
            # one representative: the withdrawal is creative-specific.
            for creative in eligible:
                classes[(creative.id, "")] = creative
        else:
            # representative per (category, duration); sorted() means min id
            # wins
            for creative in eligible:
                classes.setdefault(
                    (creative.category, str(creative.duration_seconds)), creative
                )

        for si, slot in enumerate(slots):
            if slot.capacity_seconds <= 0 or slot.max_items <= 0:
                continue
            if slot.episode_id not in contract.episode_ids:
                continue
            if contract.remaining_per_episode.get(slot.episode_id, 0) <= 0:
                continue
            for _key, creative in sorted(classes.items()):
                if creative.duration_seconds > slot.capacity_seconds:
                    continue
                variables.append(
                    _Var(
                        contract_id=contract.id,
                        slot_index=si,
                        creative_id=creative.id,
                        client_id=creative.client_id,
                        category=creative.category,
                        duration=creative.duration_seconds,
                        priority=contract.priority,
                    )
                )
    return variables


class _Rows:
    def __init__(self, n: int) -> None:
        self.n = n
        self.rows: list[dict[int, float]] = []
        self.lower: list[float] = []
        self.upper: list[float] = []

    def add(self, coefficients: dict[int, float], lower: float, upper: float) -> None:
        if not coefficients:
            return
        self.rows.append(coefficients)
        self.lower.append(lower)
        self.upper.append(upper)

    def matrix(self) -> csr_matrix | None:
        if not self.rows:
            return None
        data: list[float] = []
        row_idx: list[int] = []
        col_idx: list[int] = []
        for r, coefficients in enumerate(self.rows):
            for c, value in coefficients.items():
                row_idx.append(r)
                col_idx.append(c)
                data.append(float(value))
        return csr_matrix((data, (row_idx, col_idx)), shape=(len(self.rows), self.n))


def _base_rows(
    variables: list[_Var],
    slots: list[SlotSpec],
    contracts: list[ContractSpec],
) -> _Rows:
    rows = _Rows(len(variables))

    slot_vars: dict[int, list[int]] = {}
    slot_client: dict[tuple[int, str], list[int]] = {}
    slot_category: dict[tuple[int, str], list[int]] = {}
    contract_vars: dict[str, list[int]] = {}
    contract_episode: dict[tuple[str, str], list[int]] = {}
    contract_creative: dict[tuple[str, str], list[int]] = {}
    episode_of_slot = {i: s.episode_id for i, s in enumerate(slots)}
    contract_by_id = {c.id: c for c in contracts}

    for vi, var in enumerate(variables):
        slot_vars.setdefault(var.slot_index, []).append(vi)
        slot_client.setdefault((var.slot_index, var.client_id), []).append(vi)
        slot_category.setdefault((var.slot_index, var.category), []).append(vi)
        contract_vars.setdefault(var.contract_id, []).append(vi)
        contract_episode.setdefault(
            (var.contract_id, episode_of_slot[var.slot_index]), []
        ).append(vi)
        contract_creative.setdefault(
            (var.contract_id, var.creative_id), []
        ).append(vi)

    # 1. capacity in seconds per slot
    for si, idxs in slot_vars.items():
        rows.add(
            {i: float(variables[i].duration) for i in idxs},
            -np.inf,
            float(slots[si].capacity_seconds),
        )
    # 2. item count per slot
    for si, idxs in slot_vars.items():
        rows.add({i: 1.0 for i in idxs}, -np.inf, float(
            min(slots[si].max_items, len(idxs))
        ))
    # 3. one creative per client per slot
    for (si, _client), idxs in slot_client.items():
        if len(idxs) > 1:
            rows.add({i: 1.0 for i in idxs}, -np.inf, 1.0)
    # 4. one creative per exclusive category per slot
    for (si, _category), idxs in slot_category.items():
        if len(idxs) > 1:
            rows.add({i: 1.0 for i in idxs}, -np.inf, 1.0)
    # 5. contract remaining demand (season total)
    for contract_id, idxs in contract_vars.items():
        contract = contract_by_id[contract_id]
        rows.add({i: 1.0 for i in idxs}, -np.inf, float(contract.remaining_total))
    # 6. contract per-episode cap
    for (contract_id, episode_id), idxs in contract_episode.items():
        cap = contract_by_id[contract_id].remaining_per_episode.get(episode_id, 0)
        rows.add({i: 1.0 for i in idxs}, -np.inf, float(cap))
    # 7. optional per-creative allowance (used to fence off withdrawn material)
    for (contract_id, creative_id), idxs in contract_creative.items():
        allowances = contract_by_id[contract_id].creative_allocations
        if not allowances:
            continue
        rows.add({i: 1.0 for i in idxs}, -np.inf,
                 float(allowances.get(creative_id, 0)))

    return rows


def _solve(
    variables: list[_Var],
    base: _Rows,
    objective: np.ndarray,
    extra: list[LinearConstraint],
) -> np.ndarray:
    matrix = base.matrix()
    constraints: list[LinearConstraint] = list(extra)
    if matrix is not None:
        constraints.insert(
            0,
            LinearConstraint(matrix, np.array(base.lower), np.array(base.upper)),
        )
    result = milp(
        c=-objective,
        constraints=constraints or (),
        integrality=np.ones(len(variables)),
        bounds=Bounds(np.zeros(len(variables)), np.ones(len(variables))),
        options={"mip_rel_gap": 0.0, "presolve": True, "time_limit": 120.0},
    )
    if result.status != 0 or result.x is None:
        raise PlanningError(
            f"MILP did not reach optimality: status={result.status} "
            f"message={result.message!r}"
        )
    return result.x


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def solve_lexicographic(
    slots: list[SlotSpec],
    contracts: list[ContractSpec],
    creatives: list[CreativeSpec],
    suppress: Iterable[tuple[str, str]] = (),
    avoid: Iterable[str] = (),
) -> PlanResult:
    """Return an optimal plan over ``slots``.

    Slots are expected in broadcast order (episode order, then break order),
    which is also the order placements are emitted in.  ``contracts`` carry
    *remaining* demand: the caller has already subtracted plays that happened
    and items sitting in unreported player claims.

    ``suppress`` holds ``(creative_id, episode_id)`` pairs that must not be
    placed anywhere - a stop withdrawal.  The objective, priorities and every
    break/contract constraint stay exactly as they are; only the withdrawn
    material is fenced off, so a contract may still be served by another
    compliant creative of its own.

    ``avoid`` is a pure tie-break applied *after* every priority tier has
    been pinned and the earliest breaks have been filled: among equally
    optimal plans it prefers creatives outside the set.  It never changes the
    lexicographic optimum; it only makes a make-good substitution
    deterministic.
    """
    blocked = set(suppress)
    avoided = set(avoid)
    creative_by_id = {c.id: c for c in creatives}
    variables = _build_vars(slots, contracts, creative_by_id,
                            per_creative=bool(blocked))
    if blocked:
        episode_of_slot = {i: s.episode_id for i, s in enumerate(slots)}
        variables = [
            v for v in variables
            if (v.creative_id, episode_of_slot[v.slot_index]) not in blocked
        ]
    tiers = sorted({c.priority for c in contracts}, reverse=True)

    if not variables:
        return PlanResult(
            placements=[],
            objective_value=0,
            tier_totals={tier: 0 for tier in tiers},
            planned_per_contract={},
        )

    base = _base_rows(variables, slots, contracts)
    pinned: list[LinearConstraint] = []
    tier_totals: dict[int, int] = {}
    x: np.ndarray | None = None

    for tier in tiers:
        coef = np.array(
            [1.0 if v.priority == tier else 0.0 for v in variables], dtype=float
        )
        x = _solve(variables, base, coef, pinned)
        total = int(round(float(coef @ x)))
        tier_totals[tier] = total
        pinned.append(LinearConstraint(coef.reshape(1, -1), [total], [total]))

    # Every tier total is now pinned, so any further choice is equally
    # lexicographically optimal.  Fill earlier breaks first, one break at a
    # time, via a sequence of solves.  Each step only adds one 0/1 row, so
    # this never depends on large coefficients cancelling late-break gains.
    # Earliest-first keeps later capacity for make-goods and is reproducible.
    for slot_index in range(len(slots)):
        here = [vi for vi, var in enumerate(variables) if var.slot_index == slot_index]
        if not here:
            continue
        coef = np.zeros(len(variables))
        coef[here] = 1.0
        x = _solve(variables, base, coef, pinned)
        used = int(round(float(coef @ x)))
        if used:
            pinned.append(LinearConstraint(coef.reshape(1, -1), [used], [used]))

    if avoided:
        # Same optimum, different creative: prefer the non-withdrawn one.
        coef = np.array(
            [0.0 if v.creative_id in avoided else 1.0 for v in variables],
            dtype=float,
        )
        x = _solve(variables, base, coef, pinned)

    assert x is not None
    placements: list[Placement] = []
    per_contract: dict[str, int] = {}
    by_slot: dict[int, list[_Var]] = {}
    for vi, var in enumerate(variables):
        if x[vi] > 0.5:
            by_slot.setdefault(var.slot_index, []).append(var)
            per_contract[var.contract_id] = per_contract.get(var.contract_id, 0) + 1
    for slot_index in sorted(by_slot):
        chosen = sorted(by_slot[slot_index], key=lambda v: v.creative_id)
        for var in chosen:
            placements.append(
                Placement(
                    slot_id=slots[slot_index].id,
                    creative_id=var.creative_id,
                    contract_id=var.contract_id,
                )
            )

    return PlanResult(
        placements=placements,
        objective_value=sum(tier_totals.values()),
        tier_totals=tier_totals,
        planned_per_contract=per_contract,
    )


def max_additional_for_contract(
    slots: list[SlotSpec],
    contract: ContractSpec,
    creatives: list[CreativeSpec],
) -> int:
    """How many extra plays this contract could still get if it had the slots
    to itself (same capacity / exclusivity / cap rules, other contracts
    ignored).  Used to tell "impossible even alone" apart from "crowded out by
    a higher priority tier"."""
    if contract.remaining_total <= 0:
        return 0
    result = solve_lexicographic(slots, [contract], creatives)
    return result.planned_per_contract.get(contract.id, 0)
