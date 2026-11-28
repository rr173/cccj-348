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

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    detail TEXT NOT NULL
);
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
