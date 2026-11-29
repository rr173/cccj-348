"""SQLite persistence.

A single connection guarded by a lock is enough for this workload and keeps
the claim/replan race test deterministic.  Every mutating endpoint runs its
read-modify-write inside ``db.tx()``; the service layer additionally holds an
application-level lock so that a claim and a replan cannot interleave.

Tables are append-only where history matters:

* ``playback_events`` records every reported item of every report, including
  superseded ones (audit trail).
* ``audit_log`` records operator actions.
* ``plans`` are revised; old unclaimed revisions are retained and marked
  ``superseded``.
* ``claims`` are never deleted; a return flips ``status``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    season_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed'))
);

CREATE TABLE IF NOT EXISTS slots (
    id TEXT PRIMARY KEY,
    episode_id TEXT NOT NULL REFERENCES episodes(id),
    position INTEGER NOT NULL,
    capacity_seconds INTEGER NOT NULL,
    max_items INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS creatives (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    exclusive_category TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    required_plays INTEGER NOT NULL,
    per_episode_cap INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    episode_ids TEXT NOT NULL,      -- JSON list
    creative_ids TEXT NOT NULL      -- JSON list, empty = any creative of client
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revision INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('draft','claimed','superseded')),
    algorithm TEXT NOT NULL,
    objective_value INTEGER NOT NULL,
    tier_objective TEXT NOT NULL,   -- JSON {priority: objective}
    coverage TEXT NOT NULL,         -- JSON list of ContractCoverageOut
    total_gap INTEGER NOT NULL,
    impossible_contracts TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    claimed_at TEXT,
    superseded_by INTEGER
);

CREATE TABLE IF NOT EXISTS plan_items (
    plan_id INTEGER NOT NULL REFERENCES plans(id),
    slot_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    creative_id TEXT NOT NULL,
    contract_id TEXT,
    duration_seconds INTEGER NOT NULL,
    PRIMARY KEY (plan_id, slot_id, position)
);

CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL REFERENCES plans(id),
    plan_revision INTEGER NOT NULL,
    slot_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('claimed','reported','closed','released')),
    -- 1 while the segment is locked to the player: live claims and claims
    -- that ended with at least one real broadcast fact.  A clean whole-
    -- segment return flips it to 0 so the slot can be replanned.
    active INTEGER NOT NULL DEFAULT 1,
    claimed_at TEXT NOT NULL,
    returned_at TEXT,
    returned_clean INTEGER NOT NULL DEFAULT 0,
    placed_seconds INTEGER NOT NULL,
    capacity_seconds INTEGER NOT NULL
);

-- At most one live claim per slot; released claims stay for audit.
CREATE UNIQUE INDEX IF NOT EXISTS ux_claims_live_slot
    ON claims(slot_id) WHERE active = 1;

CREATE TABLE IF NOT EXISTS claim_items (
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    position INTEGER NOT NULL,
    creative_id TEXT NOT NULL,
    contract_id TEXT,
    duration_seconds INTEGER NOT NULL,
    PRIMARY KEY (claim_id, position)
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    report_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('report','correction')),
    supersedes_report_id TEXT,
    superseded_by_report_id TEXT,
    reason TEXT,
    payload TEXT NOT NULL,
    received_at TEXT NOT NULL,
    UNIQUE (claim_id, report_key)
);

-- Every reported item of every (non-superseded) report, with the report that
-- superseded it if any.  Rows are never deleted or overwritten.
CREATE TABLE IF NOT EXISTS playback_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    report_id TEXT NOT NULL,
    creative_id TEXT NOT NULL,
    contract_id TEXT,
    position INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    counts INTEGER NOT NULL,
    actual_seconds INTEGER,
    recorded_at TEXT NOT NULL,
    superseded_by_report TEXT
);

CREATE INDEX IF NOT EXISTS ix_events_claim ON playback_events(claim_id);
CREATE INDEX IF NOT EXISTS ix_events_contract ON playback_events(contract_id);

-- One row per (claim, position) holding the currently valid broadcast fact,
-- so "already played" is a trivial query while the full history stays in
-- playback_events.
CREATE TABLE IF NOT EXISTS effective_facts (
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    position INTEGER NOT NULL,
    fact_id INTEGER NOT NULL REFERENCES playback_events(id),
    outcome TEXT NOT NULL,
    counts INTEGER NOT NULL,
    PRIMARY KEY (claim_id, position)
);

-- ---------------------------------------------------------------------------
-- Stop / withdrawal orders ("撤播单")
-- ---------------------------------------------------------------------------

-- One operator withdrawal order, idempotent on ``request_no``.  The payload
-- hash detects the same number with different content.  ``status`` stays
-- ``accepted``: a withdrawal is a standing instruction, not a workflow.
CREATE TABLE IF NOT EXISTS stop_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_no TEXT NOT NULL UNIQUE,
    creative_id TEXT NOT NULL REFERENCES creatives(id),
    episode_ids TEXT NOT NULL,          -- JSON list, the affected issues
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('accepted')),
    accepted_at TEXT NOT NULL
);

-- Affected issue of a stop order.
CREATE TABLE IF NOT EXISTS stop_order_episodes (
    stop_order_id INTEGER NOT NULL REFERENCES stop_orders(id),
    episode_id TEXT NOT NULL REFERENCES episodes(id),
    PRIMARY KEY (stop_order_id, episode_id)
);

-- One row per player-confirmed position: the item was never broadcast and
-- has been taken off the local playlist.  ``slot_id``/``claim_id`` make the
-- "still waiting for the player" query cheap; ``claim_item_position`` is the
-- position inside the claimed segment.  ``released`` flips once when the
-- stop confirmation released the position's pending-play occupancy.
CREATE TABLE IF NOT EXISTS stop_confirmations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stop_order_id INTEGER NOT NULL REFERENCES stop_orders(id),
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    slot_id TEXT NOT NULL,
    claim_item_position INTEGER NOT NULL,
    creative_id TEXT NOT NULL,
    contract_id TEXT,
    episode_id TEXT NOT NULL,
    confirmation_key TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    released INTEGER NOT NULL DEFAULT 0,
    UNIQUE (claim_id, claim_item_position)
);

CREATE INDEX IF NOT EXISTS ix_stop_conf_claim ON stop_confirmations(claim_id);

-- Where a recalled play was finally placed (or why it could not be).  Kept
-- for the final outcome of each position and for the audit trail.
CREATE TABLE IF NOT EXISTS recall_placements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    confirmation_id INTEGER NOT NULL REFERENCES stop_confirmations(id),
    stop_order_id INTEGER NOT NULL REFERENCES stop_orders(id),
    contract_id TEXT,
    episode_id TEXT NOT NULL,
    slot_id TEXT,
    creative_id TEXT,
    plan_id INTEGER,
    outcome TEXT NOT NULL CHECK (outcome IN ('planned','unplaceable')),
    detail TEXT NOT NULL DEFAULT '{}',
    decided_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    detail TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Network revenue share ("affiliate split") and payout-on-behalf
-- ---------------------------------------------------------------------------

-- One registered contract carries one share per fully played broadcast.
-- The share is fixed at registration; back-filling a contract simply adds a
-- row here and the next recomputation picks up its existing real plays.
CREATE TABLE IF NOT EXISTS share_contracts (
    contract_id TEXT PRIMARY KEY REFERENCES contracts(id),
    share_amount INTEGER NOT NULL CHECK (share_amount > 0), -- integer cents
    committed_plays INTEGER NOT NULL CHECK (committed_plays > 0),
    registered_at TEXT NOT NULL
);

-- Receiving station per (contract, episode).  The same episode can pay a
-- different station under different contracts.  A contract can only register
-- stations for episodes inside its own bookable window.
CREATE TABLE IF NOT EXISTS share_stations (
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    episode_id TEXT NOT NULL REFERENCES episodes(id),
    station_id TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    PRIMARY KEY (contract_id, episode_id)
);

-- Current revenue-share computation per contract.  ``seq`` starts at 0 and
-- bumps on every recompute (late report, correction, registration, ...);
-- station balances are always derived from rows whose seq is current.
CREATE TABLE IF NOT EXISTS share_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    seq INTEGER NOT NULL,
    reason TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    signature TEXT NOT NULL,
    UNIQUE (contract_id, seq)
);

-- One counted play of the current run.  Rows are immutable history: when a
-- recomputation moves money between stations the old run's rows stay (with an
-- obsolete flag) and a new run's rows explain the new balances.  Each row can
-- be traced all the way to the effective broadcast fact it came from.
CREATE TABLE IF NOT EXISTS share_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES share_runs(id),
    contract_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,           -- 1-based position among selected plays
    station_id TEXT NOT NULL,
    amount INTEGER NOT NULL,            -- cents, equals the contract's share
    claim_id INTEGER NOT NULL,
    fact_id INTEGER NOT NULL REFERENCES playback_events(id),
    episode_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    slot_position INTEGER NOT NULL,
    claim_item_position INTEGER NOT NULL,
    episode_position INTEGER NOT NULL,
    obsolete INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS ix_share_entries_run ON share_entries(run_id);
CREATE INDEX IF NOT EXISTS ix_share_entries_station ON share_entries(station_id, obsolete);

-- Payout-on-behalf requests.  ``request_no`` is the operator's idempotency key
-- and ``remote_order_no`` is the key understood by the simulated payout party.
-- Lifecycle: pending -> succeeded / failed; a failed/unknown remote outcome
-- keeps the order pending and its quota occupied until explicitly resolved.
CREATE TABLE IF NOT EXISTS payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_no TEXT NOT NULL UNIQUE,
    remote_order_no TEXT NOT NULL UNIQUE,
    station_id TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL CHECK (status IN ('pending','succeeded','failed')),
    idempotency_hash TEXT NOT NULL,     -- detects same request_no, other content
    created_at TEXT NOT NULL,
    decided_at TEXT,
    last_error TEXT
);

CREATE INDEX IF NOT EXISTS ix_payouts_station ON payouts(station_id, status);

-- Every interaction with the simulated payout party, including retries after
-- a lost acknowledgement, so reconciliation can show what was sent and when.
CREATE TABLE IF NOT EXISTS payout_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payout_id INTEGER NOT NULL REFERENCES payouts(id),
    at TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- submit / query / resolve
    outcome TEXT NOT NULL,              -- accepted / succeeded / failed / unknown / error
    detail TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Advertiser billing ("广告主账单") and payment application ("回款核销")
-- ---------------------------------------------------------------------------

-- The billing month (YYYY-MM) an issue's plays are attributed to.  Registered
-- once by operations and fixed afterwards; a play without both this and its
-- contract's unit price is held back from billing.
CREATE TABLE IF NOT EXISTS episode_billing_months (
    episode_id TEXT PRIMARY KEY REFERENCES episodes(id),
    billing_month TEXT NOT NULL,
    registered_at TEXT NOT NULL
);

-- Fixed integer-cent unit price per full play of a contract.  Every full play
-- is charged at this price, including plays beyond the contracted commitment.
-- Registered once and fixed afterwards.
CREATE TABLE IF NOT EXISTS contract_prices (
    contract_id TEXT PRIMARY KEY REFERENCES contracts(id),
    unit_price INTEGER NOT NULL CHECK (unit_price > 0),
    registered_at TEXT NOT NULL
);

-- One network-wide close per natural month, in an unbroken monthly sequence.
-- A row is written even when the month has no fee changes (an "empty close").
CREATE TABLE IF NOT EXISTS billing_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    billing_month TEXT NOT NULL UNIQUE,
    seq INTEGER NOT NULL UNIQUE,        -- 0-based, unbroken
    closed_at TEXT NOT NULL,
    bill_count INTEGER NOT NULL DEFAULT 0,
    line_count INTEGER NOT NULL DEFAULT 0
);

-- One bill per advertiser per close; only advertisers with fee changes get a
-- bill.  Bills and their lines are immutable history: a later reversal never
-- rewrites a bill, it adds a new line pointing back at the original.
CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_id INTEGER NOT NULL REFERENCES billing_periods(id),
    client_id TEXT NOT NULL,           -- advertiser, taken from the contract
    billing_month TEXT NOT NULL,       -- close month ("开单月")
    total_amount INTEGER NOT NULL,     -- signed sum of lines, preserved forever
    created_at TEXT NOT NULL,
    UNIQUE (period_id, client_id)
);

CREATE TABLE IF NOT EXISTS bill_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id INTEGER NOT NULL REFERENCES bills(id),
    line_no INTEGER NOT NULL,          -- 1-based inside the bill
    client_id TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('charge','reversal')),
    -- Signed: a charge is positive cents, its full reversal is the negative
    -- of the referenced charge's amount.
    amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','reversed')),
    billing_month TEXT NOT NULL,       -- the play's original attribution month
    claim_id INTEGER NOT NULL,         -- original 领取号
    claim_item_position INTEGER NOT NULL,  -- original 段内位置
    episode_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    slot_position INTEGER NOT NULL,
    -- The effective fact (and the player report behind it) this line was
    -- booked from, so every line locates the evidence it was based on.
    fact_id INTEGER NOT NULL,
    report_id TEXT NOT NULL,
    -- Reversal lines name the bill and line number they reverse in full.
    reversed_bill_id INTEGER,
    reversed_line_no INTEGER,
    UNIQUE (bill_id, line_no)
);

CREATE INDEX IF NOT EXISTS ix_bill_lines_play
    ON bill_lines(claim_id, claim_item_position);
CREATE INDEX IF NOT EXISTS ix_bill_lines_client
    ON bill_lines(client_id, status);

-- One row per play ever billed, keyed by its permanent identity (original
-- claim number + in-segment position).  It remembers the last billing action
-- so a close can tell a real fee change (full <-> short/not) from a mere
-- report-id replacement that leaves the full-play state untouched.
CREATE TABLE IF NOT EXISTS billing_play_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL,
    claim_item_position INTEGER NOT NULL,
    client_id TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    slot_position INTEGER NOT NULL,
    last_kind TEXT NOT NULL CHECK (last_kind IN ('charge','reversal')),
    last_line_id INTEGER NOT NULL,
    last_fact_id INTEGER NOT NULL,
    last_report_id TEXT NOT NULL,
    last_outcome TEXT NOT NULL,
    last_billing_month TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (claim_id, claim_item_position)
);

-- An advertiser payment registered by operations; ``serial_no`` is the unique
-- idempotency key and the hash detects the same number with other content.
-- Payments may arrive before any bill exists; unallocated money is prepayment.
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial_no TEXT NOT NULL UNIQUE,
    client_id TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    idempotency_hash TEXT NOT NULL,
    received_at TEXT NOT NULL
);

-- The full application/release trail of one payment.  An ``apply`` row puts
-- money on a charge line; a ``release`` row returns money of a named earlier
-- application to the payment's available balance when that line is reversed.
-- Rows are append-only, so every payment can be traced through every move.
CREATE TABLE IF NOT EXISTS payment_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id INTEGER NOT NULL REFERENCES payments(id),
    bill_line_id INTEGER NOT NULL REFERENCES bill_lines(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    kind TEXT NOT NULL CHECK (kind IN ('apply','release')),
    -- For release rows: the apply row whose money is being returned.
    released_allocation_id INTEGER,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_pay_alloc_payment ON payment_allocations(payment_id);
CREATE INDEX IF NOT EXISTS ix_pay_alloc_line ON payment_allocations(bill_line_id);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction.  Reentrant via the RLock."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    # -- helpers ---------------------------------------------------------

    def audit(self, conn: sqlite3.Connection, actor: str, action: str,
              entity: str, entity_id: str, detail: dict[str, Any] | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_log(at, actor, action, entity, entity_id, detail) "
            "VALUES (?,?,?,?,?,?)",
            (utcnow(), actor, action, entity, entity_id, json.dumps(detail or {})),
        )
