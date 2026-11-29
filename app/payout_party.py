"""Simulated external payout party (a *separate* service).

This process deliberately knows nothing about the ad-break service.  It keeps
its own SQLite database and speaks a tiny HTTP contract:

* ``POST /orders``            submit (or idempotently replay) an order
* ``GET  /orders/{order_no}`` ask for acceptance and the final result
* ``GET  /health``

Rules modelled on the brief:

* An order is accepted under its unique ``order_no``.  Re-submitting the same
  order number with the same content never changes anything and never pays
  twice; the same number with different content is refused.
* An accepted order is first ``accepted`` (in progress) and then settles to a
  final result, ``succeeded`` or ``failed``.  Settlement can be forced with
  the ``simulate`` field so the demo stays deterministic; otherwise it settles
  successfully when the result is first queried.
* Querying an unknown number returns 404.  The caller must keep its own
  reservation in that case.

Run it on its own port with its own database, e.g.::

    PAYOUT_DB=./data/payout.db python -m uvicorn \
        app.payout_party:create_app --factory --port 8100
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Iterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .db import utcnow

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS orders (
    order_no TEXT PRIMARY KEY,
    station_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('accepted','succeeded','failed')),
    reason TEXT,
    -- 0 for orders deliberately held open (simulate=pending): polling must
    -- not settle them, mirroring a payout that the party is still processing.
    auto_settle INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


class PayoutPartyError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_no: str = Field(min_length=1)
    station_id: str = Field(min_length=1)
    amount: int = Field(gt=0)
    # Test/demo hook: force the eventual result.  "pending" leaves the order
    # accepted-but-unsettled so lost-acknowledgement scenarios can be replayed.
    simulate: str | None = Field(default=None)

    @field_validator("simulate")
    @classmethod
    def _known_simulate(cls, value: str | None) -> str | None:
        if value is not None and value not in {"succeed", "fail", "pending"}:
            raise ValueError("simulate must be one of succeed, fail, pending")
        return value


class PayoutPartyDB:
    def __init__(self, path: str) -> None:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        columns = {
            row["name"] for row in self._conn.execute(
                "PRAGMA table_info(orders)")
        }
        if "auto_settle" not in columns:
            # Existing databases predate the held-open flag; their accepted
            # orders keep the original poll-settles behaviour.
            self._conn.execute(
                "ALTER TABLE orders ADD COLUMN auto_settle INTEGER NOT NULL "
                "DEFAULT 1")

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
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


def _content_hash(payload: OrderIn) -> str:
    body = json.dumps(
        {"order_no": payload.order_no, "station_id": payload.station_id,
         "amount": payload.amount},
        separators=(",", ":"), sort_keys=True,
    )
    # stdlib only; this is an idempotency fingerprint, not a security boundary.
    import hashlib

    return hashlib.sha256(body.encode()).hexdigest()


def _order_out(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "order_no": row["order_no"],
        "station_id": row["station_id"],
        "amount": row["amount"],
        "status": row["status"],
        "reason": row["reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("PAYOUT_DB", "./data/payout.db")
    database = PayoutPartyDB(path)

    @asynccontextmanager
    async def lifespan(_application: FastAPI):
        yield
        database.close()

    app = FastAPI(
        title="Simulated payout party",
        version="1.0.0",
        description="Separate mock service that accepts payout orders by a "
                    "unique order number. No real money moves.",
        lifespan=lifespan,
    )
    app.state.db = database

    @app.exception_handler(PayoutPartyError)
    async def _error(_request: Request, exc: PayoutPartyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.post("/orders", status_code=201)
    def submit_order(payload: OrderIn) -> dict:
        content_hash = _content_hash(payload)
        with database.tx() as conn:
            existing = conn.execute(
                "SELECT * FROM orders WHERE order_no = ?", (payload.order_no,)
            ).fetchone()
            now = utcnow()
            if existing is not None:
                if existing["content_hash"] != content_hash:
                    raise PayoutPartyError(
                        409, "order_no_conflict",
                        f"order {payload.order_no!r} already exists with "
                        "different content",
                    )
                # Idempotent replay: nothing changes, the order is not re-paid.
                conn.execute(
                    "INSERT INTO order_events(order_no, at, kind, detail) "
                    "VALUES (?,?,?,?)",
                    (payload.order_no, now, "replay",
                     json.dumps({"status": existing["status"]})),
                )
                out = _order_out(existing)
                out["replayed"] = True
                return out

            forced = {
                "succeed": "succeeded",
                "fail": "failed",
                "pending": "accepted",
                None: "accepted",
            }[payload.simulate]
            reason = "simulated failure" if forced == "failed" else None
            # auto_settle=1 means a later poll may settle the order.  Only an
            # explicit simulate="pending" holds it open (auto_settle=0).
            auto_settle = 0 if payload.simulate == "pending" else 1
            conn.execute(
                "INSERT INTO orders(order_no, station_id, amount, content_hash, "
                "status, reason, auto_settle, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (payload.order_no, payload.station_id, payload.amount,
                 content_hash, forced, reason, auto_settle, now, now),
            )
            conn.execute(
                "INSERT INTO order_events(order_no, at, kind, detail) "
                "VALUES (?,?,?,?)",
                (payload.order_no, now, "accept",
                 json.dumps({"simulate": payload.simulate})),
            )
            row = conn.execute(
                "SELECT * FROM orders WHERE order_no = ?", (payload.order_no,)
            ).fetchone()
            out = _order_out(row)
            out["replayed"] = False
            return out

    @app.get("/orders/{order_no}")
    def get_order(order_no: str) -> dict:
        with database.tx() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE order_no = ?", (order_no,)
            ).fetchone()
            if row is None:
                raise PayoutPartyError(
                    404, "order_not_found", f"unknown order {order_no!r}"
                )
            now = utcnow()
            if row["status"] == "accepted" and row["auto_settle"] == 1:
                # Default mock behaviour: the first poll settles the order
                # successfully.  A held-open ("pending") or already-decided
                # order is returned unchanged.
                conn.execute(
                    "UPDATE orders SET status = 'succeeded', updated_at = ? "
                    "WHERE order_no = ? AND status = 'accepted'",
                    (now, order_no),
                )
                conn.execute(
                    "INSERT INTO order_events(order_no, at, kind, detail) "
                    "VALUES (?,?,?,?)",
                    (order_no, now, "settle", json.dumps({"status": "succeeded"})),
                )
                row = conn.execute(
                    "SELECT * FROM orders WHERE order_no = ?", (order_no,)
                ).fetchone()
            conn.execute(
                "INSERT INTO order_events(order_no, at, kind, detail) "
                "VALUES (?,?,?,?)",
                (order_no, now, "query", json.dumps({"status": row["status"]})),
            )
            return _order_out(row)

    @app.post("/orders/{order_no}/settle")
    def settle_order(order_no: str, simulate: str = "succeed") -> dict:
        """Test/demo hook: hand down a final result for a held-open order.

        A real payout party settles asynchronously on its own; this endpoint
        stands in for that asynchronous decision so lost-acknowledgement
        recovery can be demonstrated deterministically.  An already-decided
        order is returned unchanged, so it can never be paid twice.
        """
        if simulate not in {"succeed", "fail"}:
            raise PayoutPartyError(
                422, "bad_simulate",
                "settle simulate must be 'succeed' or 'fail'",
            )
        new_status = "succeeded" if simulate == "succeed" else "failed"
        with database.tx() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE order_no = ?", (order_no,)
            ).fetchone()
            if row is None:
                raise PayoutPartyError(
                    404, "order_not_found", f"unknown order {order_no!r}"
                )
            now = utcnow()
            if row["status"] == "accepted":
                conn.execute(
                    "UPDATE orders SET status = ?, auto_settle = 0, "
                    "reason = ?, updated_at = ? WHERE order_no = ?",
                    (new_status,
                     None if new_status == "succeeded" else "simulated failure",
                     now, order_no),
                )
                conn.execute(
                    "INSERT INTO order_events(order_no, at, kind, detail) "
                    "VALUES (?,?,?,?)",
                    (order_no, now, "settle",
                     json.dumps({"status": new_status})),
                )
                row = conn.execute(
                    "SELECT * FROM orders WHERE order_no = ?", (order_no,)
                ).fetchone()
            return _order_out(row)

    @app.get("/orders/{order_no}/events")
    def order_events(order_no: str) -> list[dict]:
        with database.read() as conn:
            row = conn.execute(
                "SELECT 1 FROM orders WHERE order_no = ?", (order_no,)
            ).fetchone()
            if row is None:
                raise PayoutPartyError(
                    404, "order_not_found", f"unknown order {order_no!r}"
                )
            rows = conn.execute(
                "SELECT * FROM order_events WHERE order_no = ? ORDER BY id",
                (order_no,),
            )
            return [
                {"event_id": r["id"], "at": r["at"], "kind": r["kind"],
                 "detail": json.loads(r["detail"])}
                for r in rows
            ]

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "service": "payout-party"}

    return app
