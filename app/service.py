"""Business logic: catalogue, planning, claims, reports, corrections, returns.

Invariants that matter:

* A plan never touches a slot that has a live claim, and never changes the
  items of an existing claim.
* A slot locks when a player claims its segment and stays locked until the
  player explicitly returns the whole segment with no broadcast fact ever
  recorded for it.  A short play is a broadcast fact and keeps the slot locked
  while still consuming its original seconds.
* Contract fulfilment is a count of effective "played" facts.  Late reports
  and corrections change that count, which changes *future* plans only.
* Corrections must cite the report they replace and are kept in an audit log;
  history is never rewritten in place.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

from .db import Database, utcnow
from .models import (
    ClaimOut,
    ContractCoverageOut,
    ContractIn,
    CorrectionIn,
    CreativeIn,
    EpisodeIn,
    PlanItemOut,
    PlanOut,
    PlaybackFactOut,
    ReportIn,
    SlotIn,
    SlotPlanOut,
    StopOrderIn,
    StopOrderOut,
    StopPositionOut,
)
from .planner import (
    ContractSpec,
    CreativeSpec,
    SlotSpec,
    max_additional_for_contract,
    solve_lexicographic,
)

MAX_CONTRACTS = 10
MAX_EPISODES = 6
MAX_SLOTS_PER_EPISODE = 3


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _episode_positions(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        row["id"]: row["position"]
        for row in conn.execute("SELECT id, position FROM episodes")
    }


def _slot_rows(conn: sqlite3.Connection, free_only: bool) -> list[sqlite3.Row]:
    sql = """
        SELECT s.*, e.position AS episode_position
        FROM slots s JOIN episodes e ON e.id = s.episode_id
        WHERE e.status = 'open'
    """
    if free_only:
        sql += """
          AND NOT EXISTS (
              SELECT 1 FROM claims c WHERE c.slot_id = s.id AND c.active = 1
          )
        """
    sql += " ORDER BY e.position, s.position, s.id"
    return list(conn.execute(sql))


def _slot_row(conn: sqlite3.Connection, slot_id: str) -> sqlite3.Row:
    row = conn.execute(
        """SELECT s.*, e.position AS episode_position
           FROM slots s JOIN episodes e ON e.id = s.episode_id WHERE s.id = ?""",
        (slot_id,),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "slot_not_found", f"unknown slot {slot_id!r}")
    return row


def _creative_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM creatives ORDER BY id"))


def _contract_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM contracts ORDER BY priority DESC, id"))


def _claim_row(conn: sqlite3.Connection, claim_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "claim_not_found", f"unknown claim {claim_id}")
    return row


def _claim_items(conn: sqlite3.Connection, claim_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM claim_items WHERE claim_id = ? ORDER BY position",
            (claim_id,),
        )
    )


def _stop_order_row(conn: sqlite3.Connection, stop_order_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stop_orders WHERE id = ?", (stop_order_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "stop_order_not_found",
                           f"unknown stop order {stop_order_id}")
    return row


def _stop_order_episodes(conn: sqlite3.Connection, stop_order_id: int) -> list[str]:
    return [
        row["episode_id"]
        for row in conn.execute(
            "SELECT episode_id FROM stop_order_episodes WHERE stop_order_id = ? "
            "ORDER BY episode_id",
            (stop_order_id,),
        )
    ]


def _stop_pairs(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str], set[str]]:
    """``(creative, episode) -> {stop_order_id}`` for every accepted order."""
    pairs: dict[tuple[str, str], set[str]] = {}
    for row in conn.execute(
        "SELECT so.creative_id, soe.episode_id, so.id "
        "FROM stop_orders so JOIN stop_order_episodes soe "
        "ON soe.stop_order_id = so.id"
    ):
        pairs.setdefault((row["creative_id"], row["episode_id"]), set()).add(
            str(row["id"])
        )
    return pairs


def _creatives_hit(
    conn: sqlite3.Connection, pairs: dict[tuple[str, str], set[str]],
    items: Iterable[sqlite3.Row], episode_id: str,
) -> list[dict]:
    """The items inside ``episode_id`` that any accepted order withdraws."""
    hits = []
    for item in items:
        key = (item["creative_id"], episode_id)
        if key in pairs:
            hits.append({
                "creative_id": item["creative_id"],
                "position": item["position"],
                "stop_order_ids": sorted(int(x) for x in pairs[key]),
            })
    return hits


def _episode_of_slot(conn: sqlite3.Connection, slot_id: str) -> str:
    row = conn.execute(
        "SELECT episode_id FROM slots WHERE id = ?", (slot_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "slot_not_found", f"unknown slot {slot_id!r}")
    return row["episode_id"]


def _plan_items(conn: sqlite3.Connection, plan_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT pi.*, cr.client_id, cr.exclusive_category "
            "FROM plan_items pi JOIN creatives cr ON cr.id = pi.creative_id "
            "WHERE pi.plan_id = ? ORDER BY pi.slot_id, pi.position",
            (plan_id,),
        )
    )


def _plan_row(conn: sqlite3.Connection, plan_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "plan_not_found", f"unknown plan {plan_id}")
    return row


def _contract_accounting(
    conn: sqlite3.Connection,
) -> dict[str, dict[str, Any]]:
    """Effective plays and pending (unreported, locked) items per contract.

    ``pending`` counts items sitting inside a live claim that has not reported
    yet.  They may still air, so a plan must not offer the same demand again.
    Items with a reported outcome - even ``not_played`` - are not pending: the
    segment has been dealt with and its capacity is gone.

    A stop-confirmed position is different from both: it definitively never
    aired *and* it has been taken off the player's playlist, so its pending
    occupancy is gone before the report arrives (the report may follow minutes
    later).  Without this the make-up could not be planned until then.
    """
    accounting: dict[str, dict[str, Any]] = {
        row["id"]: {"played": 0, "pending": 0, "played_by_episode": {}, "pending_by_episode": {}}
        for row in conn.execute("SELECT id FROM contracts")
    }

    for row in conn.execute(
        """
        SELECT ci.contract_id AS cid, s.episode_id AS eid, COUNT(*) AS n
        FROM effective_facts ef
        JOIN playback_events ev ON ev.id = ef.fact_id
        JOIN claim_items ci ON ci.claim_id = ef.claim_id AND ci.position = ef.position
        JOIN claims c ON c.id = ef.claim_id
        JOIN slots s ON s.id = c.slot_id
        WHERE ef.counts = 1 AND ci.contract_id IS NOT NULL
        GROUP BY ci.contract_id, s.episode_id
        """
    ):
        entry = accounting[row["cid"]]
        entry["played"] += row["n"]
        entry["played_by_episode"][row["eid"]] = (
            entry["played_by_episode"].get(row["eid"], 0) + row["n"]
        )

    for row in conn.execute(
        """
        SELECT ci.contract_id AS cid, s.episode_id AS eid, COUNT(*) AS n
        FROM claim_items ci
        JOIN claims c ON c.id = ci.claim_id
        JOIN slots s ON s.id = c.slot_id
        WHERE c.active = 1 AND ci.contract_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM effective_facts ef
              WHERE ef.claim_id = ci.claim_id AND ef.position = ci.position
          )
          AND NOT EXISTS (
              SELECT 1 FROM stop_confirmations sc
              WHERE sc.claim_id = ci.claim_id
                AND sc.claim_item_position = ci.position
                AND sc.released = 1
          )
        GROUP BY ci.contract_id, s.episode_id
        """
    ):
        entry = accounting[row["cid"]]
        entry["pending"] += row["n"]
        entry["pending_by_episode"][row["eid"]] = (
            entry["pending_by_episode"].get(row["eid"], 0) + row["n"]
        )
    return accounting


def _contract_specs(
    conn: sqlite3.Connection,
    accounting: dict[str, dict[str, Any]],
) -> list[ContractSpec]:
    specs: list[ContractSpec] = []
    for row in _contract_rows(conn):
        entry = accounting[row["id"]]
        episodes = set(json.loads(row["episode_ids"]))
        remaining_by_episode = {
            eid: max(
                0,
                row["per_episode_cap"]
                - entry["played_by_episode"].get(eid, 0)
                - entry["pending_by_episode"].get(eid, 0),
            )
            for eid in episodes
        }
        remaining_total = max(0, row["required_plays"] - entry["played"] - entry["pending"])
        specs.append(
            ContractSpec(
                id=row["id"],
                client_id=row["client_id"],
                priority=row["priority"],
                episode_ids=frozenset(episodes),
                creative_ids=frozenset(json.loads(row["creative_ids"])),
                remaining_total=remaining_total,
                remaining_per_episode=remaining_by_episode,
            )
        )
    return specs


def _creative_specs(conn: sqlite3.Connection) -> list[CreativeSpec]:
    return [
        CreativeSpec(
            id=row["id"],
            client_id=row["client_id"],
            category=row["exclusive_category"],
            duration_seconds=row["duration_seconds"],
        )
        for row in _creative_rows(conn)
    ]


def _slot_specs(rows: Iterable[sqlite3.Row]) -> list[SlotSpec]:
    return [
        SlotSpec(
            id=row["id"],
            episode_id=row["episode_id"],
            capacity_seconds=row["capacity_seconds"],
            max_items=row["max_items"],
        )
        for row in rows
    ]


def _plan_item_out(row: sqlite3.Row) -> PlanItemOut:
    return PlanItemOut(
        slot_id=row["slot_id"],
        position=row["position"],
        creative_id=row["creative_id"],
        client_id=row["client_id"],
        exclusive_category=row["exclusive_category"],
        contract_id=row["contract_id"],
        duration_seconds=row["duration_seconds"],
    )


def _claim_out(conn: sqlite3.Connection, row: sqlite3.Row) -> ClaimOut:
    items = [
        PlanItemOut(
            slot_id=row["slot_id"],
            position=item["position"],
            creative_id=item["creative_id"],
            client_id=conn.execute(
                "SELECT client_id FROM creatives WHERE id = ?", (item["creative_id"],)
            ).fetchone()["client_id"],
            exclusive_category=conn.execute(
                "SELECT exclusive_category FROM creatives WHERE id = ?",
                (item["creative_id"],),
            ).fetchone()["exclusive_category"],
            contract_id=item["contract_id"],
            duration_seconds=item["duration_seconds"],
        )
        for item in _claim_items(conn, row["id"])
    ]
    return ClaimOut(
        claim_id=row["id"],
        plan_id=row["plan_id"],
        plan_revision=row["plan_revision"],
        slot_id=row["slot_id"],
        status=row["status"],
        items=items,
        placed_seconds=row["placed_seconds"],
        capacity_seconds=row["capacity_seconds"],
        claimed_at=row["claimed_at"],
        returned_at=row["returned_at"],
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class Service:
    def __init__(self, database: Database) -> None:
        self.db = database

    # -- catalogue -------------------------------------------------------

    def create_episode(self, payload: EpisodeIn, actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM episodes").fetchone()["n"]
            if count >= MAX_EPISODES:
                raise ServiceError(409, "episode_limit", f"at most {MAX_EPISODES} episodes")
            if conn.execute("SELECT 1 FROM episodes WHERE id = ?", (payload.id,)).fetchone():
                raise ServiceError(409, "duplicate_episode", f"episode {payload.id!r} exists")
            if conn.execute(
                "SELECT 1 FROM episodes WHERE season_id = ? AND position = ?",
                (payload.season_id, payload.position),
            ).fetchone():
                raise ServiceError(
                    409, "position_taken", "another episode already has this position"
                )
            conn.execute(
                "INSERT INTO episodes(id, season_id, position, title) VALUES (?,?,?,?)",
                (payload.id, payload.season_id, payload.position, payload.title),
            )
            self.db.audit(conn, actor, "create", "episode", payload.id, payload.model_dump())
            return {"id": payload.id}

    def create_slot(self, payload: SlotIn, actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM slots WHERE id = ?", (payload.id,)).fetchone():
                raise ServiceError(409, "duplicate_slot", f"slot {payload.id!r} exists")
            if not conn.execute(
                "SELECT 1 FROM episodes WHERE id = ?", (payload.episode_id,)
            ).fetchone():
                raise ServiceError(409, "unknown_episode", f"episode {payload.episode_id!r} does not exist")
            same_episode = conn.execute(
                "SELECT COUNT(*) AS n FROM slots WHERE episode_id = ?", (payload.episode_id,)
            ).fetchone()["n"]
            if same_episode >= MAX_SLOTS_PER_EPISODE:
                raise ServiceError(
                    409, "slot_limit", f"at most {MAX_SLOTS_PER_EPISODE} ad breaks per episode"
                )
            if conn.execute(
                "SELECT 1 FROM slots WHERE episode_id = ? AND position = ?",
                (payload.episode_id, payload.position),
            ).fetchone():
                raise ServiceError(409, "position_taken", "another slot already has this position")
            conn.execute(
                "INSERT INTO slots(id, episode_id, position, capacity_seconds, max_items) "
                "VALUES (?,?,?,?,?)",
                (payload.id, payload.episode_id, payload.position,
                 payload.capacity_seconds, payload.max_items),
            )
            self.db.audit(conn, actor, "create", "slot", payload.id, payload.model_dump())
            return {"id": payload.id}

    def create_creative(self, payload: CreativeIn, actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM creatives WHERE id = ?", (payload.id,)).fetchone():
                raise ServiceError(409, "duplicate_creative", f"creative {payload.id!r} exists")
            conn.execute(
                "INSERT INTO creatives(id, client_id, exclusive_category, duration_seconds) "
                "VALUES (?,?,?,?)",
                (payload.id, payload.client_id, payload.exclusive_category,
                 payload.duration_seconds),
            )
            self.db.audit(conn, actor, "create", "creative", payload.id, payload.model_dump())
            return {"id": payload.id}

    def create_contract(self, payload: ContractIn, actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM contracts").fetchone()["n"]
            if count >= MAX_CONTRACTS:
                raise ServiceError(409, "contract_limit", f"at most {MAX_CONTRACTS} contracts")
            if conn.execute("SELECT 1 FROM contracts WHERE id = ?", (payload.id,)).fetchone():
                raise ServiceError(409, "duplicate_contract", f"contract {payload.id!r} exists")
            known_episodes = {
                row["id"] for row in conn.execute("SELECT id FROM episodes")
            }
            missing = set(payload.episode_ids) - known_episodes
            if missing:
                raise ServiceError(409, "unknown_episode", f"unknown episodes: {sorted(missing)}")
            creatives = {
                row["id"]: row for row in conn.execute("SELECT * FROM creatives")
            }
            for cid in payload.creative_ids:
                creative = creatives.get(cid)
                if creative is None:
                    raise ServiceError(409, "unknown_creative", f"unknown creative {cid!r}")
                if creative["client_id"] != payload.client_id:
                    raise ServiceError(
                        409, "creative_client_mismatch",
                        f"creative {cid!r} belongs to client {creative['client_id']!r}",
                    )
            conn.execute(
                "INSERT INTO contracts(id, client_id, required_plays, per_episode_cap, "
                "priority, episode_ids, creative_ids) VALUES (?,?,?,?,?,?,?)",
                (payload.id, payload.client_id, payload.required_plays,
                 payload.per_episode_cap, payload.priority,
                 _json(payload.episode_ids), _json(payload.creative_ids)),
            )
            self.db.audit(conn, actor, "create", "contract", payload.id, payload.model_dump())
            return {"id": payload.id}

    def set_episode_status(self, episode_id: str, status: str, actor: str = "operator") -> dict:
        if status not in {"open", "closed"}:
            raise ServiceError(422, "bad_status", "status must be 'open' or 'closed'")
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()
            if row is None:
                raise ServiceError(404, "episode_not_found", f"unknown episode {episode_id!r}")
            conn.execute("UPDATE episodes SET status = ? WHERE id = ?", (status, episode_id))
            self.db.audit(conn, actor, "set_status", "episode", episode_id,
                          {"from": row["status"], "to": status})
            return {"id": episode_id, "status": status}

    def list_episodes(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT e.*, (SELECT COUNT(*) FROM slots s WHERE s.episode_id = e.id) AS slots "
                "FROM episodes e ORDER BY e.position, e.id"
            )
            return [dict(row) for row in rows]

    def list_slots(self) -> list[dict]:
        with self.db.read() as conn:
            rows = _slot_rows(conn, free_only=False)
            return [dict(row) for row in rows]

    def list_creatives(self) -> list[dict]:
        with self.db.read() as conn:
            return [dict(row) for row in _creative_rows(conn)]

    def list_contracts(self) -> list[dict]:
        with self.db.read() as conn:
            out = []
            for row in _contract_rows(conn):
                item = dict(row)
                item["episode_ids"] = json.loads(item["episode_ids"])
                item["creative_ids"] = json.loads(item["creative_ids"])
                out.append(item)
            return out

    # -- planning --------------------------------------------------------

    def create_plan(self, actor: str = "operator") -> PlanOut:
        with self.db.tx() as conn:
            return self._create_plan_locked(conn, actor)

    def _create_plan_locked(self, conn: sqlite3.Connection, actor: str) -> PlanOut:
        free_rows = _slot_rows(conn, free_only=True)
        slots = _slot_specs(free_rows)
        creatives = _creative_specs(conn)
        accounting = _contract_accounting(conn)
        contracts = _contract_specs(conn, accounting)
        contract_rows = {row["id"]: row for row in _contract_rows(conn)}

        # An accepted stop withdrawal fences its (creative, issue) pairs off
        # from every new plan: those issues must never schedule the creative
        # again.  Other compliant creatives of the same contract stay usable.
        stop_pairs = _stop_pairs(conn)
        withdrawn = set(stop_pairs)
        # Prefer creatives that are not withdrawn anywhere, so a make-good
        # does not land on a creative that some other issue has withdrawn -
        # the returned position list can then always point at the item.
        avoid = {creative_id for creative_id, _episode in withdrawn}

        result = solve_lexicographic(slots, contracts, creatives,
                                     suppress=withdrawn, avoid=avoid)

        revision = (
            conn.execute("SELECT COALESCE(MAX(revision), 0) AS r FROM plans").fetchone()["r"] + 1
        )
        created_at = utcnow()

        planned_by_contract: dict[str, int] = result.planned_per_contract
        coverage: list[ContractCoverageOut] = []
        for contract_id in sorted(contract_rows):
            contract_row = contract_rows[contract_id]
            spec = next((c for c in contracts if c.id == contract_id), None)
            entry = accounting[contract_id]
            planned = planned_by_contract.get(contract_id, 0)
            projected = entry["played"] + entry["pending"] + planned
            if spec is not None:
                alone = max_additional_for_contract(slots, spec, creatives)
            else:
                alone = 0
            attainable = entry["played"] + entry["pending"] + alone
            required = contract_row["required_plays"]
            coverage.append(
                ContractCoverageOut(
                    contract_id=contract_id,
                    client_id=contract_row["client_id"],
                    priority=contract_row["priority"],
                    required_plays=required,
                    played_plays=entry["played"],
                    reserved_plays=entry["pending"],
                    planned_plays=planned,
                    projected_plays=projected,
                    required_gap=max(0, required - projected),
                    attainable_max=attainable,
                    impossible=attainable < required,
                )
            )

        total_gap = sum(c.required_gap for c in coverage)
        impossible = [c.contract_id for c in coverage if c.impossible]

        cursor = conn.execute(
            "INSERT INTO plans(revision, status, algorithm, objective_value, tier_objective, "
            "coverage, total_gap, impossible_contracts, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                revision,
                "draft",
                result.algorithm,
                result.objective_value,
                _json({str(k): v for k, v in result.tier_totals.items()}),
                _json([c.model_dump() for c in coverage]),
                total_gap,
                _json(impossible),
                created_at,
            ),
        )
        plan_id = cursor.lastrowid
        assert plan_id is not None

        by_slot: dict[str, list] = {}
        for placement in result.placements:
            by_slot.setdefault(placement.slot_id, []).append(placement)
        creative_by_id = {c.id: c for c in creatives}
        for slot_id, placements in by_slot.items():
            for position, placement in enumerate(placements):
                creative = creative_by_id[placement.creative_id]
                conn.execute(
                    "INSERT INTO plan_items(plan_id, slot_id, position, creative_id, "
                    "contract_id, duration_seconds) VALUES (?,?,?,?,?,?)",
                    (plan_id, slot_id, position, placement.creative_id,
                     placement.contract_id, creative.duration_seconds),
                )

        # Any previous plan is superseded for planning purposes; live claims
        # made from it stay untouched.  Unclaimed allocations of old plans are
        # simply not carried over.
        conn.execute(
            "UPDATE plans SET superseded_by = ? WHERE superseded_by IS NULL AND id <> ?",
            (plan_id, plan_id),
        )
        conn.execute(
            "UPDATE plans SET status = 'superseded' WHERE status = 'draft' AND id <> ?",
            (plan_id,),
        )

        self.db.audit(
            conn, actor, "create", "plan", str(plan_id),
            {
                "revision": revision,
                "objective_value": result.objective_value,
                "tier_objective": {str(k): v for k, v in result.tier_totals.items()},
                "total_gap": total_gap,
                "free_slots": [s.id for s in slots],
            },
        )
        return self._plan_out(conn, plan_id)

    def _plan_out(self, conn: sqlite3.Connection, plan_id: int) -> PlanOut:
        row = _plan_row(conn, plan_id)
        items = _plan_items(conn, plan_id)
        slot_rows = {
            r["id"]: r for r in _slot_rows(conn, free_only=False)
        }
        grouped: dict[str, list[PlanItemOut]] = {}
        for item in items:
            grouped.setdefault(item["slot_id"], []).append(_plan_item_out(item))
        slot_plans: list[SlotPlanOut] = []
        for slot_id in sorted(
            grouped,
            key=lambda sid: (
                slot_rows[sid]["episode_position"] if sid in slot_rows else 0,
                slot_rows[sid]["position"] if sid in slot_rows else 0,
                sid,
            ),
        ):
            slot_row = slot_rows[slot_id]
            placed = sum(i.duration_seconds for i in grouped[slot_id])
            slot_plans.append(
                SlotPlanOut(
                    slot_id=slot_id,
                    episode_id=slot_row["episode_id"],
                    capacity_seconds=slot_row["capacity_seconds"],
                    placed_seconds=placed,
                    items=grouped[slot_id],
                )
            )
        return PlanOut(
            plan_id=row["id"],
            revision=row["revision"],
            status=row["status"],
            algorithm=row["algorithm"],
            objective_value=row["objective_value"],
            tier_objective=json.loads(row["tier_objective"]),
            contracts=[ContractCoverageOut(**c) for c in json.loads(row["coverage"])],
            slots=slot_plans,
            total_gap=row["total_gap"],
            impossible_contracts=json.loads(row["impossible_contracts"]),
            created_at=row["created_at"],
            claimed_at=row["claimed_at"],
            superseded_by=row["superseded_by"],
        )

    def get_plan(self, plan_id: int) -> PlanOut:
        with self.db.read() as conn:
            return self._plan_out(conn, plan_id)

    def list_plans(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT p.*, (SELECT COUNT(*) FROM claims c WHERE c.plan_id = p.id) AS claims "
                "FROM plans p ORDER BY p.revision DESC"
            )
            out = []
            for row in rows:
                item = dict(row)
                for key in ("tier_objective", "coverage", "impossible_contracts"):
                    item[key] = json.loads(item[key])
                out.append(item)
            return out

    # -- claims ----------------------------------------------------------

    def claim_plan(self, plan_id: int, slot_ids: list[str] | None,
                   actor: str = "player") -> list[ClaimOut]:
        with self.db.tx() as conn:
            plan = _plan_row(conn, plan_id)
            if plan["superseded_by"] is not None or plan["status"] == "superseded":
                raise ServiceError(
                    409, "plan_superseded",
                    f"plan {plan_id} was superseded; re-plan before claiming",
                )
            items = _plan_items(conn, plan_id)
            planned_slots = sorted({item["slot_id"] for item in items})
            if slot_ids is None:
                chosen = planned_slots
            else:
                if not slot_ids:
                    raise ServiceError(422, "no_slots", "slot_ids must not be empty")
                unknown = set(slot_ids) - set(planned_slots)
                if unknown:
                    raise ServiceError(
                        409, "slot_not_in_plan",
                        f"slots have no placement in plan {plan_id}: {sorted(unknown)}",
                    )
                chosen = list(slot_ids)
            if not chosen:
                raise ServiceError(409, "empty_plan", f"plan {plan_id} has no placements")

            # Validate every requested slot before writing anything, so a
            # partially-locked plan never yields a partial claim.
            #
            # Stop withdrawal: a segment that still contains a withdrawn
            # creative must not be handed out.  One bad segment fails the
            # whole batch - claiming is all-or-nothing, so a partially
            # withdrawn claim is never written.
            stop_pairs = _stop_pairs(conn)
            blocked: list[dict] = []
            for slot_id in chosen:
                existing = conn.execute(
                    "SELECT id FROM claims WHERE slot_id = ? AND active = 1", (slot_id,)
                ).fetchone()
                if existing is not None:
                    raise ServiceError(
                        409, "slot_locked",
                        f"slot {slot_id!r} is already claimed (claim {existing['id']})",
                    )
                if not any(i["slot_id"] == slot_id for i in items):
                    raise ServiceError(
                        409, "slot_not_in_plan", f"plan has no items in {slot_id!r}"
                    )
                hits = _creatives_hit(
                    conn, stop_pairs,
                    [i for i in items if i["slot_id"] == slot_id],
                    _episode_of_slot(conn, slot_id),
                )
                if hits:
                    blocked.append({"slot_id": slot_id, "withdrawn": hits})
            if blocked:
                raise ServiceError(
                    409, "slot_withdrawn",
                    "refusing the whole batch: segment(s) still contain "
                    "withdrawn creative(s); re-plan before claiming",
                    {"slots": blocked, "slot_ids": [b["slot_id"] for b in blocked]},
                )

            created: list[int] = []
            for slot_id in chosen:
                slot_row = _slot_row(conn, slot_id)
                slot_items = [i for i in items if i["slot_id"] == slot_id]
                placed = sum(i["duration_seconds"] for i in slot_items)
                cursor = conn.execute(
                    "INSERT INTO claims(plan_id, plan_revision, slot_id, status, active, "
                    "claimed_at, placed_seconds, capacity_seconds) VALUES (?,?,?,?,?,?,?,?)",
                    (plan_id, plan["revision"], slot_id, "claimed", 1, utcnow(),
                     placed, slot_row["capacity_seconds"]),
                )
                claim_id = cursor.lastrowid
                assert claim_id is not None
                for position, item in enumerate(slot_items):
                    conn.execute(
                        "INSERT INTO claim_items(claim_id, position, creative_id, "
                        "contract_id, duration_seconds) VALUES (?,?,?,?,?)",
                        (claim_id, position, item["creative_id"], item["contract_id"],
                         item["duration_seconds"]),
                    )
                self.db.audit(
                    conn, actor, "claim", "claim", str(claim_id),
                    {"plan_id": plan_id, "slot_id": slot_id,
                     "items": [item["creative_id"] for item in slot_items]},
                )
                created.append(claim_id)

            conn.execute(
                "UPDATE plans SET status = 'claimed', claimed_at = COALESCE(claimed_at, ?) "
                "WHERE id = ?",
                (utcnow(), plan_id),
            )
            self.db.audit(
                conn, actor, "claim", "plan", str(plan_id),
                {"claims": created, "slots": chosen},
            )
            return [self._claim_out_conn(conn, cid) for cid in created]

    def _claim_out_conn(self, conn: sqlite3.Connection, claim_id: int) -> ClaimOut:
        return _claim_out(conn, _claim_row(conn, claim_id))

    def get_claim(self, claim_id: int) -> ClaimOut:
        with self.db.read() as conn:
            return self._claim_out_conn(conn, claim_id)

    def list_claims(self, slot_id: str | None = None) -> list[ClaimOut]:
        with self.db.read() as conn:
            if slot_id is None:
                rows = conn.execute("SELECT * FROM claims ORDER BY id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM claims WHERE slot_id = ? ORDER BY id", (slot_id,)
                ).fetchall()
            return [self._claim_out_conn(conn, row["id"]) for row in rows]

    # -- reports ---------------------------------------------------------

    def report(self, claim_id: int, payload: ReportIn, actor: str = "player") -> dict:
        with self.db.tx() as conn:
            claim = _claim_row(conn, claim_id)
            existing = conn.execute(
                "SELECT * FROM reports WHERE claim_id = ? AND report_key = ?",
                (claim_id, payload.report_id),
            ).fetchone()
            if existing is not None:
                # Idempotent replay: never double count.
                return {
                    "claim_id": claim_id,
                    "report_id": payload.report_id,
                    "duplicate": True,
                    "facts": self._facts_for_claim(conn, claim_id),
                }
            if payload.claim_id != claim_id:
                raise ServiceError(422, "claim_mismatch", "body claim_id does not match path")
            released_cleanly = claim["status"] == "released"
            # A claim whose every unreported position was stop-confirmed is
            # ``closed``; a late report is still the player's chance to say
            # what actually aired (the broadcast truth wins).  The confirmed
            # positions themselves are pinned to not_played by validation.
            stop_closed = (
                claim["status"] == "closed"
                and claim["returned_at"] is None
                and conn.execute(
                    "SELECT 1 FROM stop_confirmations WHERE claim_id = ? LIMIT 1",
                    (claim_id,),
                ).fetchone() is not None
            )
            if not released_cleanly and not stop_closed and (
                claim["status"] != "claimed" or claim["returned_at"] is not None
            ):
                raise ServiceError(
                    409, "claim_not_open",
                    f"claim {claim_id} is {claim['status']}; corrections must cite the "
                    "existing report",
                )

            items = self._validate_report_items(conn, claim, payload.items, payload.report_id)
            self._write_report(conn, claim, payload.report_id, "report", None, None,
                               items, payload.reported_at or utcnow())
            if released_cleanly:
                # Late news: the operator returned the segment as unplayed but
                # the player did broadcast it.  Take the slot back (or refuse
                # if it has already been re-sold) before recording the play.
                self._relock_if_aired(conn, claim, items)
            conn.execute(
                "UPDATE claims SET status = 'reported' WHERE id = ?", (claim_id,)
            )
            self.db.audit(
                conn, actor, "report", "claim", str(claim_id),
                {"report_id": payload.report_id,
                 "outcomes": {str(i.position): i.outcome for i in items}},
            )
            return {
                "claim_id": claim_id,
                "report_id": payload.report_id,
                "duplicate": False,
                "facts": self._facts_for_claim(conn, claim_id),
            }

    def correct(self, claim_id: int, payload: CorrectionIn, actor: str = "player") -> dict:
        with self.db.tx() as conn:
            claim = _claim_row(conn, claim_id)
            if claim["status"] not in ("reported", "closed", "released"):
                raise ServiceError(
                    409, "correction_not_allowed",
                    f"claim {claim_id} cannot be corrected (status {claim['status']}); "
                    "a correction must cite an existing report",
                )
            latest = conn.execute(
                "SELECT * FROM reports WHERE claim_id = ? ORDER BY id DESC LIMIT 1",
                (claim_id,),
            ).fetchone()
            if latest is None:
                raise ServiceError(409, "correction_not_allowed", "claim has no reports")
            if payload.supersedes_report_id != latest["report_key"]:
                raise ServiceError(
                    409, "stale_correction",
                    f"correction must cite the latest report "
                    f"{latest['report_key']!r}, not {payload.supersedes_report_id!r}",
                )
            duplicate = conn.execute(
                "SELECT * FROM reports WHERE claim_id = ? AND report_key = ?",
                (claim_id, payload.correction_id),
            ).fetchone()
            if duplicate is not None:
                return {
                    "claim_id": claim_id,
                    "report_id": payload.correction_id,
                    "duplicate": True,
                    "facts": self._facts_for_claim(conn, claim_id),
                }
            items = self._validate_report_items(
                conn, claim, payload.items, payload.correction_id
            )
            self._write_report(
                conn, claim, payload.correction_id, "correction",
                payload.supersedes_report_id, payload.reason, items,
                payload.corrected_at or utcnow(),
            )
            self._relock_if_aired(conn, claim, items)
            conn.execute(
                "UPDATE claims SET status = 'reported' WHERE id = ?", (claim_id,)
            )
            self.db.audit(
                conn, actor, "correct", "claim", str(claim_id),
                {
                    "correction_id": payload.correction_id,
                    "supersedes": payload.supersedes_report_id,
                    "reason": payload.reason,
                    "outcomes": {str(i.position): i.outcome for i in items},
                },
            )
            return {
                "claim_id": claim_id,
                "report_id": payload.correction_id,
                "duplicate": False,
                "facts": self._facts_for_claim(conn, claim_id),
            }

    def _relock_if_aired(self, conn, claim, items) -> None:
        """A corrected report can reveal that a released segment did air.

        The slot was freed on the promise that nothing was broadcast.  We
        cannot un-broadcast it.  If nobody has taken the slot since, take it
        back so no plan can reuse capacity that was consumed.  If it *has*
        been re-sold, refuse the correction outright: accepting it would mean
        two different breaks both claim the same seconds, and silently
        accepting the double-sale would be worse than a hard conflict.

        Confirmed stop positions are excluded: the operator's broadcast truth
        takes precedence over a stale "never played" confirmation, but the
        confirmation itself is never rewritten (it keeps its outcome, only
        its released occupancy was already returned and is not touched here).
        """
        aired = any(i.outcome in ("played", "short_play") for i in items)
        if not aired or claim["active"] == 1:
            return
        resold = conn.execute(
            "SELECT id, plan_id FROM claims WHERE slot_id = ? AND active = 1",
            (claim["slot_id"],),
        ).fetchone()
        if resold is not None:
            raise ServiceError(
                409, "slot_already_resold",
                f"corrected report shows slot {claim['slot_id']!r} aired, but it "
                f"has since been claimed by claim {resold['id']}; the correction "
                "cannot be applied and the slot cannot be double-sold",
                {"claim_id": claim["id"], "slot_id": claim["slot_id"],
                 "resold_to_claim": resold["id"]},
            )
        conn.execute(
            "UPDATE claims SET active = 1, returned_clean = 0, status = 'reported' "
            "WHERE id = ?",
            (claim["id"],),
        )
        self.db.audit(
            conn, "system", "relock", "claim", str(claim["id"]),
            {"reason": "correction revealed an aired segment after clean return",
             "slot_id": claim["slot_id"]},
        )

    def _validate_report_items(self, conn, claim, items, report_key: str):
        claim_items = _claim_items(conn, claim["id"])
        by_position = {item["position"]: item for item in claim_items}
        seen: dict[int, tuple] = {}
        cleaned = []
        for item in items:
            if item.position not in by_position:
                raise ServiceError(
                    422, "unknown_position",
                    f"claim {claim['id']} has no item at position {item.position}",
                )
            expected = by_position[item.position]
            if item.creative_id != expected["creative_id"]:
                raise ServiceError(
                    422, "creative_mismatch",
                    f"position {item.position} is {expected['creative_id']!r}, "
                    f"not {item.creative_id!r}",
                )
            signature = (item.creative_id, item.outcome, item.actual_seconds)
            if item.position in seen:
                if seen[item.position] == signature:
                    continue  # duplicate line for the same fact: record once
                raise ServiceError(
                    422, "conflicting_duplicate",
                    f"position {item.position} appears twice with different outcomes",
                )
            seen[item.position] = signature
            cleaned.append(item)
        missing = sorted(set(by_position) - set(seen))
        if missing:
            raise ServiceError(
                422, "incomplete_report",
                f"report must cover every claimed item; missing positions {missing}",
            )
        # A position confirmed stopped before the report is authoritative:
        # it was never broadcast and is off the playlist, so a later report
        # may not turn it into a play or a short play.  (A report that
        # arrived first is handled by confirm_stop, which refuses then.)
        confirmed = {
            row["claim_item_position"]
            for row in conn.execute(
                "SELECT claim_item_position FROM stop_confirmations "
                "WHERE claim_id = ?",
                (claim["id"],),
            )
        }
        cleaned = [
            item.model_copy(update={"outcome": "not_played", "actual_seconds": None})
            if item.position in confirmed
            and item.outcome in ("played", "short_play")
            else item
            for item in cleaned
        ]
        return sorted(cleaned, key=lambda i: i.position)

    def _write_report(self, conn, claim, report_key: str, kind: str,
                      supersedes: str | None, reason: str | None,
                      items, when: str) -> None:
        conn.execute(
            "INSERT INTO reports(claim_id, report_key, kind, supersedes_report_id, "
            "reason, payload, received_at) VALUES (?,?,?,?,?,?,?)",
            (claim["id"], report_key, kind, supersedes, reason,
             _json([i.model_dump() for i in items]), when),
        )
        if supersedes is not None:
            conn.execute(
                "UPDATE reports SET superseded_by_report_id = ? "
                "WHERE claim_id = ? AND report_key = ?",
                (report_key, claim["id"], supersedes),
            )
            conn.execute(
                "UPDATE playback_events SET superseded_by_report = ? "
                "WHERE claim_id = ? AND report_id = ? AND superseded_by_report IS NULL",
                (report_key, claim["id"], supersedes),
            )
        for item in items:
            counts = 1 if item.outcome == "played" else 0
            cursor = conn.execute(
                "INSERT INTO playback_events(claim_id, report_id, creative_id, contract_id, "
                "position, outcome, counts, actual_seconds, recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    claim["id"],
                    report_key,
                    item.creative_id,
                    conn.execute(
                        "SELECT contract_id FROM claim_items WHERE claim_id = ? AND position = ?",
                        (claim["id"], item.position),
                    ).fetchone()["contract_id"],
                    item.position,
                    item.outcome,
                    counts,
                    item.actual_seconds,
                    when,
                ),
            )
            fact_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO effective_facts(claim_id, position, fact_id, outcome, counts) "
                "VALUES (?,?,?,?,?) ON CONFLICT(claim_id, position) DO UPDATE SET "
                "fact_id = excluded.fact_id, outcome = excluded.outcome, "
                "counts = excluded.counts",
                (claim["id"], item.position, fact_id, item.outcome, counts),
            )

    def _facts_for_claim(self, conn, claim_id: int) -> list[dict]:
        rows = conn.execute(
            "SELECT ef.*, ev.creative_id, ev.contract_id, ev.actual_seconds, "
            "ev.recorded_at, ev.superseded_by_report "
            "FROM effective_facts ef JOIN playback_events ev ON ev.id = ef.fact_id "
            "WHERE ef.claim_id = ? ORDER BY ef.position",
            (claim_id,),
        )
        return [dict(row) for row in rows]

    def list_facts(self, contract_id: str | None = None,
                   claim_id: int | None = None) -> list[PlaybackFactOut]:
        with self.db.read() as conn:
            sql = """
                SELECT ev.*, c.slot_id
                FROM playback_events ev JOIN claims c ON c.id = ev.claim_id
                WHERE ev.superseded_by_report IS NULL
            """
            args: list[Any] = []
            if contract_id is not None:
                sql += " AND ev.contract_id = ?"
                args.append(contract_id)
            if claim_id is not None:
                sql += " AND ev.claim_id = ?"
                args.append(claim_id)
            sql += " ORDER BY ev.id"
            return [
                PlaybackFactOut(
                    fact_id=row["id"],
                    claim_id=row["claim_id"],
                    report_id=row["report_id"],
                    slot_id=row["slot_id"],
                    creative_id=row["creative_id"],
                    contract_id=row["contract_id"],
                    position=row["position"],
                    outcome=row["outcome"],
                    counts=bool(row["counts"]),
                    actual_seconds=row["actual_seconds"],
                    recorded_at=row["recorded_at"],
                )
                for row in conn.execute(sql, args)
            ]

    # -- return ----------------------------------------------------------

    def return_segment(self, claim_id: int, actor: str = "player") -> dict:
        with self.db.tx() as conn:
            claim = _claim_row(conn, claim_id)
            if claim["returned_at"] is not None:
                raise ServiceError(409, "already_returned", f"claim {claim_id} is already returned")
            ever_aired = conn.execute(
                "SELECT 1 FROM playback_events WHERE claim_id = ? "
                "AND outcome IN ('played','short_play') LIMIT 1",
                (claim_id,),
            ).fetchone() is not None
            now = utcnow()
            if ever_aired:
                # A segment that aired stays locked; a short play occupies its
                # original seconds and cannot be topped up in the same break.
                conn.execute(
                    "UPDATE claims SET returned_at = ?, returned_clean = 0, status = 'closed' "
                    "WHERE id = ?",
                    (now, claim_id),
                )
                locked = True
                released = False
            else:
                conn.execute(
                    "UPDATE claims SET returned_at = ?, returned_clean = 1, status = 'released', "
                    "active = 0 WHERE id = ?",
                    (now, claim_id),
                )
                locked = False
                released = True
            self.db.audit(
                conn, actor, "return", "claim", str(claim_id),
                {"released": released, "still_locked": locked},
            )
            return {
                "claim_id": claim_id,
                "slot_id": claim["slot_id"],
                "released": released,
                "still_locked": locked,
                "message": (
                    "whole unplayed segment returned; slot is free for replanning"
                    if released
                    else "segment aired at least once; slot remains locked"
                ),
            }

    # -- stop / withdrawal orders ("撤播单") ------------------------------

    def submit_stop_order(self, payload: StopOrderIn,
                          actor: str = "operator") -> dict:
        """Accept a withdrawal order, idempotently.

        The same ``request_no`` with the same creative + issues returns the
        original order (``replayed: true``).  The same number with different
        content is refused.  Acceptance fences the (creative, issue) pairs off
        from every future plan and from any not-yet-claimed segment that still
        contains the creative; already-claimed segments are handled by the
        player's stop confirmations.
        """
        signature = {
            "creative_id": payload.creative_id,
            "episode_ids": sorted(set(payload.episode_ids)),
        }
        digest = _json(signature)
        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT * FROM stop_orders WHERE request_no = ?",
                (payload.request_no,),
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != digest:
                    raise ServiceError(
                        409, "stop_order_conflict",
                        f"stop order {payload.request_no!r} already exists with "
                        "different content",
                        {"existing": {
                            "creative_id": existing["creative_id"],
                            "episode_ids": _stop_order_episodes(conn, existing["id"]),
                        }},
                    )
                return self._stop_order_out(conn, existing, replayed=True)

            if conn.execute(
                "SELECT 1 FROM creatives WHERE id = ?", (payload.creative_id,)
            ).fetchone() is None:
                raise ServiceError(404, "creative_not_found",
                                   f"unknown creative {payload.creative_id!r}")
            known = {row["id"] for row in conn.execute("SELECT id FROM episodes")}
            missing = sorted(set(payload.episode_ids) - known)
            if missing:
                raise ServiceError(404, "episode_not_found",
                                   f"unknown episodes: {missing}")

            cursor = conn.execute(
                "INSERT INTO stop_orders(request_no, creative_id, episode_ids, "
                "payload_hash, status, accepted_at) VALUES (?,?,?,?,?,?)",
                (payload.request_no, payload.creative_id,
                 _json(signature["episode_ids"]), digest, "accepted", utcnow()),
            )
            stop_order_id = cursor.lastrowid
            assert stop_order_id is not None
            for episode_id in signature["episode_ids"]:
                conn.execute(
                    "INSERT INTO stop_order_episodes(stop_order_id, episode_id) "
                    "VALUES (?,?)",
                    (stop_order_id, episode_id),
                )
            self.db.audit(
                conn, actor, "accept", "stop_order", str(stop_order_id),
                {"request_no": payload.request_no, **signature},
            )
            row = conn.execute("SELECT * FROM stop_orders WHERE id = ?",
                               (stop_order_id,)).fetchone()
            return self._stop_order_out(conn, row, replayed=False)

    def _stop_order_out(self, conn: sqlite3.Connection, row: sqlite3.Row,
                        replayed: bool) -> dict:
        out = StopOrderOut(
            stop_order_id=row["id"],
            request_no=row["request_no"],
            creative_id=row["creative_id"],
            episode_ids=_stop_order_episodes(conn, row["id"]),
            status=row["status"],
            accepted_at=row["accepted_at"],
            replayed=replayed,
        )
        positions = self._stop_positions(conn, row["id"])
        out.confirmed_positions = sum(
            1 for p in positions if p.confirmation_id is not None
        )
        out.pending_positions = sum(
            1 for p in positions if p.state == "pending_player"
        )
        out.released_occupancy = sum(
            1 for p in positions if p.confirmation_id is not None and p.released
        )
        return out.model_dump()

    def get_stop_order(self, stop_order_id: int) -> dict:
        with self.db.read() as conn:
            row = _stop_order_row(conn, stop_order_id)
            return self._stop_order_out(conn, row, replayed=False)

    def list_stop_orders(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM stop_orders ORDER BY id").fetchall()
            return [self._stop_order_out(conn, row, replayed=False) for row in rows]

    def _stop_positions(self, conn: sqlite3.Connection,
                        stop_order_id: int) -> list[StopPositionOut]:
        """Every claimed position the order can affect, plus its last outcome.

        A position is one item inside a claimed segment whose creative is the
        withdrawn creative and whose slot airs in an affected issue.  It is
        ``pending_player`` until the player confirms it (or the player's own
        report/return makes it moot); ``confirmed`` once a stop confirmation
        was accepted; ``aired`` when the player's validated report says it did
        air first - then the stop confirmation can no longer claim it.
        """
        order = _stop_order_row(conn, stop_order_id)
        episode_ids = set(_stop_order_episodes(conn, stop_order_id))
        positions: list[StopPositionOut] = []
        claims = conn.execute(
            """
            SELECT c.* FROM claims c
            JOIN slots s ON s.id = c.slot_id
            WHERE s.episode_id IN ({})
            ORDER BY c.id
            """.format(",".join("?" for _ in episode_ids) or "NULL"),
            tuple(episode_ids),
        ).fetchall() if episode_ids else []
        for claim in claims:
            slot_episode = _episode_of_slot(conn, claim["slot_id"])
            for item in _claim_items(conn, claim["id"]):
                if item["creative_id"] != order["creative_id"]:
                    continue
                position = StopPositionOut(
                    stop_order_id=stop_order_id,
                    claim_id=claim["id"],
                    slot_id=claim["slot_id"],
                    episode_id=slot_episode,
                    claim_item_position=item["position"],
                    creative_id=item["creative_id"],
                    contract_id=item["contract_id"],
                    state="pending_player",
                )
                # The player's effective fact for this very position.
                fact = conn.execute(
                    "SELECT ev.* FROM effective_facts ef "
                    "JOIN playback_events ev ON ev.id = ef.fact_id "
                    "WHERE ef.claim_id = ? AND ef.position = ?",
                    (claim["id"], item["position"]),
                ).fetchone()
                if fact is not None:
                    # The player's report already settled this position.  A
                    # report of a full or short play means it really aired;
                    # a not_played report is the settled outcome too.
                    position.state = (
                        "aired" if fact["outcome"] in ("played", "short_play")
                        else "reported"
                    )
                    position.outcome = fact["outcome"]
                    position.facts = [{
                        "fact_id": fact["id"],
                        "report_id": fact["report_id"],
                        "outcome": fact["outcome"],
                        "counts": bool(fact["counts"]),
                        "recorded_at": fact["recorded_at"],
                    }]
                confirmation = conn.execute(
                    "SELECT * FROM stop_confirmations WHERE claim_id = ? "
                    "AND claim_item_position = ?",
                    (claim["id"], item["position"]),
                ).fetchone()
                if confirmation is not None:
                    # A confirmation accepted before any report is the
                    # authoritative "never aired" outcome.  If a report was
                    # recorded first, the report keeps precedence (state
                    # stays aired/reported) - a fact is never overwritten.
                    position.confirmation_id = confirmation["id"]
                    position.confirmed_at = confirmation["confirmed_at"]
                    position.released = bool(confirmation["released"])
                    if fact is None:
                        position.state = "confirmed"
                        position.outcome = "confirmed"
                    position.recall = self._recall_for(conn, confirmation["id"])
                elif claim["returned_at"] is not None:
                    # A whole-segment return or a whole-segment report ends
                    # the wait: nothing is left for the player to confirm.
                    if fact is None:
                        position.state = "closed"
                        position.outcome = "returned"
                positions.append(position)
        return positions

    def _recall_for(self, conn: sqlite3.Connection,
                    confirmation_id: int) -> dict | None:
        row = conn.execute(
            "SELECT * FROM recall_placements WHERE confirmation_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (confirmation_id,),
        ).fetchone()
        if row is None:
            return None
        detail = json.loads(row["detail"])
        return {
            "outcome": row["outcome"],
            "place": detail.get("place"),
            "plan_id": row["plan_id"],
            "detail": detail,
        }

    def list_stop_positions(self, stop_order_id: int) -> list[dict]:
        with self.db.read() as conn:
            _stop_order_row(conn, stop_order_id)
            return [p.model_dump() for p in self._stop_positions(conn, stop_order_id)]

    def list_all_stop_positions(self, claim_id: int | None = None) -> list[dict]:
        """Every position any accepted order affects.

        ``claim_id`` narrows it to one claimed segment, which is how a player
        that just reconnected finds the positions its claim number must take
        off the local playlist.
        """
        with self.db.read() as conn:
            if claim_id is not None:
                _claim_row(conn, claim_id)
            out: list[dict] = []
            for row in conn.execute("SELECT id FROM stop_orders ORDER BY id"):
                out.extend(
                    p.model_dump()
                    for p in self._stop_positions(conn, row["id"])
                    if claim_id is None or p.claim_id == claim_id
                )
            return out

    def list_pending_stop_positions(self, claim_id: int | None = None) -> list[dict]:
        """Every position still waiting for the player to confirm the stop."""
        with self.db.read() as conn:
            if claim_id is not None:
                _claim_row(conn, claim_id)
            out: list[dict] = []
            for row in conn.execute("SELECT id FROM stop_orders ORDER BY id"):
                for position in self._stop_positions(conn, row["id"]):
                    if position.state != "pending_player":
                        continue
                    if claim_id is not None and position.claim_id != claim_id:
                        continue
                    out.append(position.model_dump())
            return out

    def confirm_stop(self, stop_order_id: int, payload: StopConfirmIn,
                     actor: str = "player") -> dict:
        """Record the player's per-position "never aired, off the playlist".

        Only positions of the given claim that this order actually affects can
        be confirmed.  A confirmation is idempotent; confirming the same
        position via several overlapping orders still releases its pending
        occupancy once.  It cannot be accepted once a report has already given
        that position an effective fact - a stop confirmation never overrides
        a recorded broadcast.  A confirmation itself creates no play and no
        share.
        """
        with self.db.tx() as conn:
            order = _stop_order_row(conn, stop_order_id)
            claim = _claim_row(conn, payload.claim_id)
            episode_ids = set(_stop_order_episodes(conn, stop_order_id))
            slot_episode = _episode_of_slot(conn, claim["slot_id"])
            if slot_episode not in episode_ids:
                raise ServiceError(
                    409, "stop_order_does_not_apply",
                    f"stop order {stop_order_id} does not affect episode "
                    f"{slot_episode!r}",
                )
            items = {i["position"]: i for i in _claim_items(conn, payload.claim_id)}
            unknown = sorted(set(payload.positions) - set(items))
            if unknown:
                raise ServiceError(
                    422, "unknown_position",
                    f"claim {payload.claim_id} has no item at positions {unknown}",
                )
            wrong = sorted(
                p for p in payload.positions
                if items[p]["creative_id"] != order["creative_id"]
            )
            if wrong:
                raise ServiceError(
                    422, "creative_not_withdrawn",
                    f"positions {wrong} do not hold the withdrawn creative "
                    f"{order['creative_id']!r}",
                )

            created: list[int] = []
            already: list[int] = []
            for position in payload.positions:
                existing = conn.execute(
                    "SELECT 1 FROM stop_confirmations WHERE claim_id = ? "
                    "AND claim_item_position = ?",
                    (payload.claim_id, position),
                ).fetchone()
                if existing is not None:
                    already.append(position)
                    continue
                fact = conn.execute(
                    "SELECT * FROM effective_facts WHERE claim_id = ? AND position = ?",
                    (payload.claim_id, position),
                ).fetchone()
                if fact is not None:
                    raise ServiceError(
                        409, "position_already_reported",
                        f"claim {payload.claim_id} position {position} already has "
                        "an effective broadcast outcome; a stop confirmation "
                        "never overrides it",
                        {"position": position, "outcome": fact["outcome"]},
                    )
                if claim["returned_at"] is not None:
                    # The whole segment was already returned or reported: its
                    # positions are no longer awaiting confirmation and follow
                    # the existing return/report rules untouched.
                    raise ServiceError(
                        409, "claim_already_settled",
                        f"claim {payload.claim_id} was already returned/reported; "
                        "its positions are no longer pending confirmation",
                    )
                cursor = conn.execute(
                    "INSERT INTO stop_confirmations(stop_order_id, claim_id, "
                    "slot_id, claim_item_position, creative_id, contract_id, "
                    "episode_id, confirmation_key, confirmed_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (stop_order_id, payload.claim_id, claim["slot_id"], position,
                     order["creative_id"], items[position]["contract_id"],
                     slot_episode, payload.confirmation_id, utcnow()),
                )
                created.append(cursor.lastrowid)

            self.db.audit(
                conn, actor, "stop_confirm", "stop_order", str(stop_order_id),
                {"claim_id": payload.claim_id, "positions": payload.positions,
                 "already_confirmed": already,
                 "confirmation_id": payload.confirmation_id},
            )
            # If every not-yet-reported position of this claim is now confirmed
            # stopped, the claim's remaining obligation is settled.  The slot
            # itself stays locked: one confirmed position never frees it and a
            # whole-segment return follows the existing return rule.
            self._refresh_claim_after_stop(conn, payload.claim_id)
            recalled = sum(
                self._release_occupancy(conn, confirmation_id, actor)
                for confirmation_id in created
            )
            result_positions = [
                p.model_dump() for p in self._stop_positions(conn, stop_order_id)
                if p.claim_id == payload.claim_id
                and p.claim_item_position in payload.positions
            ]
            return {
                "stop_order_id": stop_order_id,
                "claim_id": payload.claim_id,
                "confirmation_id": payload.confirmation_id,
                "confirmed": payload.positions,
                "already_confirmed": already,
                "released_occupancy": recalled,
                "positions": result_positions,
            }

    def _refresh_claim_after_stop(self, conn: sqlite3.Connection,
                                  claim_id: int) -> None:
        """A fully stop-confirmed claim has nothing left awaiting a report.

        The claim still holds the slot (its items were never broadcast but
        the segment is not returned); marking it ``closed`` records that the
        player is done with it.  A later report for the same claim is still
        recorded - that is how "the player aired it before seeing the order"
        is captured - but it can only mark the confirmed positions as not
        played.
        """
        rows = _claim_items(conn, claim_id)
        if not rows:
            return
        unreported = [
            row for row in rows
            if conn.execute(
                "SELECT 1 FROM effective_facts WHERE claim_id = ? AND position = ?",
                (claim_id, row["position"]),
            ).fetchone() is None
            and conn.execute(
                "SELECT 1 FROM stop_confirmations WHERE claim_id = ? "
                "AND claim_item_position = ?",
                (claim_id, row["position"]),
            ).fetchone() is None
        ]
        if unreported:
            return
        conn.execute(
            "UPDATE claims SET status = 'closed' WHERE id = ? AND status = 'claimed'",
            (claim_id,),
        )

    def _release_occupancy(self, conn: sqlite3.Connection, confirmation_id: int,
                           actor: str) -> int:
        """Release the stopped position's pending-play occupancy exactly once.

        The stop confirmation frees the *demand* - the contract may place it
        elsewhere - but it does not free the break's capacity: the whole
        segment stays locked so no other material can be sold into those
        seconds.  Several orders hitting one position release it once (the
        ``released`` flag plus the uniqueness of (claim, position)).
        """
        row = conn.execute(
            "SELECT * FROM stop_confirmations WHERE id = ?", (confirmation_id,)
        ).fetchone()
        if row is None or row["released"] == 1:
            return 0
        conn.execute(
            "UPDATE stop_confirmations SET released = 1 WHERE id = ?",
            (confirmation_id,),
        )
        self.db.audit(
            conn, actor, "release_occupancy", "claim", str(row["claim_id"]),
            {"confirmation_id": confirmation_id,
             "position": row["claim_item_position"],
             "contract_id": row["contract_id"]},
        )
        return 1 if row["contract_id"] is not None else 0

    # -- recall / make-good ----------------------------------------------

    def recall(self, stop_order_id: int | None = None,
               actor: str = "operator") -> dict:
        """Place the demand freed by confirmed stops, or report why not.

        ``stop_order_id=None`` sweeps every order (the operator equivalent of
        "reconcile all open make-goods").

        Re-plans through the ordinary planner: original contract priorities,
        episode windows, per-episode caps, capacity and exclusivity all stay
        in force, and withdrawn (creative, issue) pairs are fenced off, so a
        recalled play may use any *other* compliant creative of the same
        contract.  Live claims stay untouched; only free breaks are used.  The
        call is idempotent: a position that already found a home is not placed
        twice, and one that could not be placed is retried on every call.
        """
        with self.db.tx() as conn:
            if stop_order_id is None:
                ids = [row["id"] for row in
                       conn.execute("SELECT id FROM stop_orders ORDER BY id")]
            else:
                _stop_order_row(conn, stop_order_id)
                ids = [stop_order_id]
            pending = [row for oid in ids
                       for row in self._pending_recalls(conn, oid)]
            if not pending:
                return {"stop_order_id": stop_order_id, "plan_id": None,
                        "recalled": [], "revised": False}
            if not _slot_rows(conn, free_only=True):
                # Nothing free to plan into: report it instead of churning a
                # new plan revision; a later call retries once a break frees.
                return {
                    "stop_order_id": stop_order_id, "plan_id": None,
                    "recalled": [{"confirmation_id": row["id"],
                                  "stop_order_id": row["stop_order_id"],
                                  "contract_id": row["contract_id"],
                                  "outcome": "unplaceable",
                                  "reason": "no_free_break"}
                                 for row in pending],
                    "revised": False,
                }

            plan = self._create_plan_locked(conn, actor)
            plan_id = plan.plan_id
            plan_items = _plan_items(conn, plan_id)
            eps = _episode_positions(conn)
            contract_rows = {row["id"]: row for row in _contract_rows(conn)}
            claimed_slots = {
                row["slot_id"] for row in conn.execute(
                    "SELECT slot_id FROM claims WHERE active = 1")
            }
            taken: set[tuple[str, int]] = set()
            recalled: list[dict] = []
            for row in sorted(
                pending,
                key=lambda r: (
                    -contract_rows[r["contract_id"]]["priority"]
                    if r["contract_id"] in contract_rows else 0,
                    eps.get(r["episode_id"], 0), r["id"],
                ),
            ):
                choice = self._pick_recall_item(
                    conn, plan_items, row, eps, contract_rows, claimed_slots,
                    taken, set(_stop_pairs(conn)),
                )
                if choice is None:
                    reason = (
                        "contract_missing" if row["contract_id"] not in contract_rows
                        else "no_compliant_break"
                    )
                    # Distinguish "the contract has already met its target
                    # again" (e.g. another make-good or a late play arrived)
                    # from "no break fits".
                    if row["contract_id"] in contract_rows:
                        accounting = _contract_accounting(conn)
                        spec = next(
                            (c for c in _contract_specs(conn, accounting)
                             if c.id == row["contract_id"]), None)
                        if spec is not None and spec.remaining_total <= 0:
                            reason = "demand_already_met"
                    self._record_recall(conn, row, plan_id, "unplaceable",
                                        {"reason": reason})
                    recalled.append({"confirmation_id": row["id"],
                                     "stop_order_id": row["stop_order_id"],
                                     "outcome": "unplaceable",
                                     "reason": reason, "plan_id": plan_id})
                    continue
                item, choice_episode = choice
                taken.add((item["slot_id"], item["position"]))
                self._record_recall(
                    conn, row, plan_id, "planned",
                    {"slot_id": item["slot_id"],
                     "creative_id": item["creative_id"],
                     "position": item["position"],
                     "episode_id": choice_episode},
                )
                recalled.append({
                    "confirmation_id": row["id"],
                    "stop_order_id": row["stop_order_id"],
                    "outcome": "planned",
                    "contract_id": row["contract_id"],
                    "slot_id": item["slot_id"],
                    "creative_id": item["creative_id"],
                    "plan_id": plan_id,
                })
            self.db.audit(
                conn, actor, "recall_run", "stop_order", str(stop_order_id),
                {"plan_id": plan_id,
                 "planned": sum(1 for r in recalled if r["outcome"] == "planned"),
                 "unplaceable": sum(1 for r in recalled
                                     if r["outcome"] == "unplaceable")},
            )
            return {"stop_order_id": stop_order_id, "plan_id": plan_id,
                    "recalled": recalled,
                    "revised": any(r["outcome"] == "planned" for r in recalled)}

    def _pending_recalls(self, conn: sqlite3.Connection,
                         stop_order_id: int) -> list[sqlite3.Row]:
        return list(conn.execute(
            "SELECT sc.* FROM stop_confirmations sc "
            "WHERE sc.stop_order_id = ? AND sc.released = 1 "
            "AND NOT EXISTS (SELECT 1 FROM recall_placements rp "
            "                WHERE rp.confirmation_id = sc.id "
            "                AND rp.outcome = 'planned') "
            "AND NOT EXISTS (SELECT 1 FROM effective_facts ef "
            "                WHERE ef.claim_id = sc.claim_id "
            "                  AND ef.position = sc.claim_item_position "
            "                  AND ef.counts = 1) "
            "ORDER BY sc.id",
            (stop_order_id,),
        ))

    def _pick_recall_item(self, conn: sqlite3.Connection,
                         plan_items: list[sqlite3.Row],
                         confirmation: sqlite3.Row, eps: dict[str, int],
                         contract_rows: dict[str, sqlite3.Row],
                         claimed_slots: set[str],
                         taken: set[tuple[str, int]],
                         withdrawn: set[tuple[str, str]]):
        """Choose the plan placement that carries the recalled play.

        The fresh plan already satisfies every rule; this only matches one
        unspoken-for placement of the stopped position's contract to the
        position, preferring the issue it was withdrawn from, then the
        earliest issue in the contract's window.
        """
        contract_id = confirmation["contract_id"]
        contract = contract_rows.get(contract_id)
        if contract is None:
            return None
        # The confirmed position's own issue may have exhausted its cap for
        # this contract; the make-good is still the same contractual demand,
        # so it may land in any issue the contract covers.
        allowed = set(json.loads(contract["episode_ids"]))
        creative_ids = set(json.loads(contract["creative_ids"]))
        slot_episode = {
            row["id"]: row["episode_id"]
            for row in conn.execute("SELECT id, episode_id FROM slots")
        }
        candidates = []
        for item in plan_items:
            if item["contract_id"] != contract_id:
                continue
            if (item["slot_id"], item["position"]) in taken:
                continue
            if item["slot_id"] in claimed_slots:
                continue
            episode_id = slot_episode.get(item["slot_id"])
            if episode_id not in allowed:
                continue
            if creative_ids and item["creative_id"] not in creative_ids:
                continue
            if (item["creative_id"], episode_id) in withdrawn:
                continue
            candidates.append((item, episode_id))
        if not candidates:
            return None

        def rank(pair):
            item, episode_id = pair
            return (
                0 if episode_id == confirmation["episode_id"] else 1,
                eps.get(episode_id, 0), item["creative_id"], item["slot_id"],
                item["position"],
            )

        item, _episode_id = min(candidates, key=rank)
        return item, slot_episode[item["slot_id"]]

    def _record_recall(self, conn: sqlite3.Connection, confirmation: sqlite3.Row,
                       plan_id: int | None, outcome: str, detail: dict) -> None:
        conn.execute(
            "INSERT INTO recall_placements(confirmation_id, stop_order_id, "
            "contract_id, episode_id, slot_id, creative_id, plan_id, outcome, "
            "detail, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (confirmation["id"], confirmation["stop_order_id"],
             confirmation["contract_id"], confirmation["episode_id"],
             detail.get("slot_id"), detail.get("creative_id"), plan_id,
             outcome, _json(detail), utcnow()),
        )
        self.db.audit(
            conn, "system", "recall", "stop_confirm", str(confirmation["id"]),
            {"outcome": outcome, **detail},
        )

    # -- status ----------------------------------------------------------

    def status(self) -> dict:
        """Commitment view: required vs effective plays, reservations, the
        latest plan's still-live placements, and the remaining gap."""
        with self.db.read() as conn:
            accounting = _contract_accounting(conn)
            contract_rows = _contract_rows(conn)
            latest = conn.execute(
                "SELECT * FROM plans ORDER BY revision DESC LIMIT 1"
            ).fetchone()
            planned: dict[str, int] = {}
            if latest is not None:
                slots = {row["id"]: row for row in _slot_rows(conn, free_only=False)}
                for item in _plan_items(conn, latest["id"]):
                    if item["contract_id"] is None:
                        continue
                    slot = slots.get(item["slot_id"])
                    if slot is None:
                        continue
                    # only count placements in slots nobody has claimed yet
                    live = conn.execute(
                        "SELECT 1 FROM claims WHERE slot_id = ? AND active = 1",
                        (item["slot_id"],),
                    ).fetchone() is None
                    if not live:
                        continue
                    planned[item["contract_id"]] = planned.get(item["contract_id"], 0) + 1

            free_slots = _slot_specs(_slot_rows(conn, free_only=True))
            creatives = _creative_specs(conn)
            contracts = _contract_specs(conn, accounting)
            spec_by_id = {c.id: c for c in contracts}
            out = []
            for row in contract_rows:
                entry = accounting[row["id"]]
                spec = spec_by_id[row["id"]]
                alone = (
                    max_additional_for_contract(free_slots, spec, creatives)
                    if spec.remaining_total > 0
                    else 0
                )
                reachable = entry["played"] + entry["pending"] + alone
                projected = entry["played"] + entry["pending"] + planned.get(row["id"], 0)
                out.append(
                    {
                        "contract_id": row["id"],
                        "client_id": row["client_id"],
                        "priority": row["priority"],
                        "required_plays": row["required_plays"],
                        "played_plays": entry["played"],
                        "reserved_plays": entry["pending"],
                        "planned_plays": planned.get(row["id"], 0),
                        "projected_plays": projected,
                        "gap": max(0, row["required_plays"] - projected),
                        "attainable_max": reachable,
                        "impossible": reachable < row["required_plays"],
                        "per_episode_cap": row["per_episode_cap"],
                        "episode_ids": json.loads(row["episode_ids"]),
                    }
                )
            return {
                "plan_id": latest["id"] if latest is not None else None,
                "plan_revision": latest["revision"] if latest is not None else None,
                "contracts": out,
                "total_gap": sum(item["gap"] for item in out),
            }

    # -- audit -----------------------------------------------------------

    def list_audit(self, entity: str | None = None,
                   entity_id: str | None = None) -> list[dict]:
        with self.db.read() as conn:
            sql = "SELECT * FROM audit_log"
            clauses = []
            args: list[Any] = []
            if entity is not None:
                clauses.append("entity = ?")
                args.append(entity)
            if entity_id is not None:
                clauses.append("entity_id = ?")
                args.append(entity_id)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY id"
            out = []
            for row in conn.execute(sql, args):
                item = dict(row)
                item["detail"] = json.loads(item["detail"])
                out.append(item)
            return out

    def list_reports(self, claim_id: int) -> list[dict]:
        with self.db.read() as conn:
            _claim_row(conn, claim_id)
            rows = conn.execute(
                "SELECT * FROM reports WHERE claim_id = ? ORDER BY id", (claim_id,)
            )
            out = []
            for row in rows:
                item = dict(row)
                item["payload"] = json.loads(item["payload"])
                out.append(item)
            return out
