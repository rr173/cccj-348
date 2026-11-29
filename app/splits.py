"""Revenue-share accounting and payout-on-behalf.

Two concerns live here:

1. **Revenue share.**  A registered share contract pays a fixed integer-cent
   amount for each of its first ``committed_plays`` *currently effective full
   plays*.  The counted plays are chosen by one total order:

       episode position, episode id, slot position, slot id, claim id,
       in-segment position

   Each counted play pays the station registered for *its* episode under
   *its* contract, so the same episode can pay different stations under
   different contracts, and a correction can move a share from one station to
   another.  Recomputation is append-only: every run keeps its entries; an
   older run's entries are flagged ``obsolete`` rather than deleted.

2. **Payout on behalf.**  Payout requests reserve quota inside a serialised
   database transaction *before* the (separate) payout party is called over
   HTTP.  A timeout, a lost acknowledgement or an "unknown" remote outcome
   therefore leaves a ``pending`` order in place, still occupying quota.  Only
   an explicit remote failure releases it; only an explicit remote success
   counts as paid.

All money fields are integer cents.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from .db import Database, utcnow
from .models import PayoutIn, ShareContractIn, ShareStationIn
from .payout_client import GatewayTransportError, PayoutGateway

# Ordering keys for play selection, as a SQL fragment reused everywhere.
_PLAY_ORDER = (
    "e.position, e.id, s.position, s.id, c.id, ev.position"
)


class SplitError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail


def _hash(value: Any) -> str:
    blob = json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


class SplitService:
    def __init__(self, database: Database, gateway: PayoutGateway | Any) -> None:
        self.db = database
        self.gateway = gateway

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register_share_contract(self, payload: ShareContractIn,
                                actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            contract = conn.execute(
                "SELECT * FROM contracts WHERE id = ?", (payload.contract_id,)
            ).fetchone()
            if contract is None:
                raise SplitError(404, "contract_not_found",
                                 f"unknown contract {payload.contract_id!r}")
            existing = conn.execute(
                "SELECT * FROM share_contracts WHERE contract_id = ?",
                (payload.contract_id,),
            ).fetchone()
            if existing is not None:
                raise SplitError(
                    409, "share_contract_exists",
                    f"share terms for {payload.contract_id!r} are fixed at "
                    f"{existing['share_amount']} cents x "
                    f"{existing['committed_plays']} plays and cannot change",
                )
            conn.execute(
                "INSERT INTO share_contracts(contract_id, share_amount, "
                "committed_plays, registered_at) VALUES (?,?,?,?)",
                (payload.contract_id, payload.share_amount,
                 payload.committed_plays, utcnow()),
            )
            self.db.audit(conn, actor, "register_share", "share_contract",
                          payload.contract_id, payload.model_dump())
            # Back-fill: existing effective plays are picked up immediately.
            # If stations are not registered yet, balances stay blocked until
            # they are (see ensure_fresh / station_balances).
            run = self._try_recompute(conn, payload.contract_id,
                                      "share_registered")
            return {
                "contract_id": payload.contract_id,
                "share_amount": payload.share_amount,
                "committed_plays": payload.committed_plays,
                "run_id": run["run_id"],
                "seq": run["seq"],
                "counted_plays": run["counted_plays"],
            }

    def register_station(self, payload: ShareStationIn,
                         actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            share = conn.execute(
                "SELECT * FROM share_contracts WHERE contract_id = ?",
                (payload.contract_id,),
            ).fetchone()
            if share is None:
                raise SplitError(
                    409, "share_contract_not_registered",
                    f"register the share terms for {payload.contract_id!r} first",
                )
            contract = conn.execute(
                "SELECT * FROM contracts WHERE id = ?", (payload.contract_id,)
            ).fetchone()
            bookable = set(json.loads(contract["episode_ids"]))
            if payload.episode_id not in bookable:
                raise SplitError(
                    409, "episode_not_bookable",
                    f"episode {payload.episode_id!r} is outside contract "
                    f"{payload.contract_id!r}'s bookable window "
                    f"{sorted(bookable)}",
                )
            if conn.execute(
                "SELECT 1 FROM episodes WHERE id = ?", (payload.episode_id,)
            ).fetchone() is None:
                raise SplitError(404, "episode_not_found",
                                 f"unknown episode {payload.episode_id!r}")
            existing = conn.execute(
                "SELECT * FROM share_stations WHERE contract_id = ? AND episode_id = ?",
                (payload.contract_id, payload.episode_id),
            ).fetchone()
            if existing is not None:
                raise SplitError(
                    409, "station_registered",
                    f"{payload.contract_id!r} / {payload.episode_id!r} already "
                    f"pays station {existing['station_id']!r}; share directions "
                    "are fixed once registered",
                )
            conn.execute(
                "INSERT INTO share_stations(contract_id, episode_id, station_id, "
                "registered_at) VALUES (?,?,?,?)",
                (payload.contract_id, payload.episode_id, payload.station_id,
                 utcnow()),
            )
            self.db.audit(conn, actor, "register_station", "share_station",
                          f"{payload.contract_id}:{payload.episode_id}",
                          payload.model_dump())
            run = self._try_recompute(conn, payload.contract_id,
                                      "station_registered")
            return {
                "contract_id": payload.contract_id,
                "episode_id": payload.episode_id,
                "station_id": payload.station_id,
                "run_id": run["run_id"],
                "seq": run["seq"],
                "counted_plays": run["counted_plays"],
            }

    def _try_recompute(self, conn: sqlite3.Connection, contract_id: str,
                       reason: str) -> dict:
        """Recompute, but tolerate a not-yet-registered station: registration
        endpoints must still succeed; balance reads enforce completeness."""
        try:
            return self._recompute_locked(conn, contract_id,
                                          reason=reason, force=True)
        except SplitError as exc:
            if exc.code != "station_not_registered":
                raise
            latest = conn.execute(
                "SELECT * FROM share_runs WHERE contract_id = ? "
                "ORDER BY seq DESC LIMIT 1",
                (contract_id,),
            ).fetchone()
            if latest is None:
                return {"run_id": None, "seq": None, "counted_plays": 0,
                        "unchanged": False, "blocked": exc.detail}
            return {"run_id": latest["id"], "seq": latest["seq"],
                    "counted_plays": conn.execute(
                        "SELECT COUNT(*) AS n FROM share_entries "
                        "WHERE run_id = ?", (latest["id"],)).fetchone()["n"],
                    "unchanged": True, "blocked": exc.detail}

    # ------------------------------------------------------------------
    # Recomputation
    # ------------------------------------------------------------------

    def _eligible_plays(self, conn: sqlite3.Connection,
                        contract_id: str) -> list[sqlite3.Row]:
        """Currently effective full plays attributed to the contract, in the
        contractual total order."""
        return list(conn.execute(
            f"""
            SELECT ev.id AS fact_id, ev.claim_id, ev.position AS item_position,
                   c.id AS claim_id, s.id AS slot_id, s.position AS slot_position,
                   s.episode_id, e.position AS episode_position, e.id AS episode_id
            FROM effective_facts ef
            JOIN playback_events ev ON ev.id = ef.fact_id
            JOIN claim_items ci ON ci.claim_id = ef.claim_id
                                     AND ci.position = ef.position
            JOIN claims c ON c.id = ef.claim_id
            JOIN slots s ON s.id = c.slot_id
            JOIN episodes e ON e.id = s.episode_id
            WHERE ef.counts = 1 AND ci.contract_id = ?
            ORDER BY {_PLAY_ORDER}
            """,
            (contract_id,),
        ))

    def _current_signature(self, conn: sqlite3.Connection,
                           contract_id: str) -> tuple[str, list[sqlite3.Row],
                                                       sqlite3.Row]:
        share = conn.execute(
            "SELECT * FROM share_contracts WHERE contract_id = ?",
            (contract_id,),
        ).fetchone()
        if share is None:
            raise SplitError(404, "share_contract_not_registered",
                             f"no share terms for contract {contract_id!r}")
        stations = conn.execute(
            "SELECT episode_id, station_id FROM share_stations "
            "WHERE contract_id = ? ORDER BY episode_id",
            (contract_id,),
        ).fetchall()
        plays = self._eligible_plays(conn, contract_id)
        selected = plays[: share["committed_plays"]]
        missing = sorted(
            {row["episode_id"] for row in selected}
            - {row["episode_id"] for row in stations}
        )
        if missing:
            raise SplitError(
                409, "station_not_registered",
                f"counted plays of contract {contract_id!r} air in episodes "
                f"with no receiving station: {missing}; register the stations "
                "before balances can be computed",
                {"contract_id": contract_id, "episodes": missing},
            )
        signature = _hash({
            "share_amount": share["share_amount"],
            "committed_plays": share["committed_plays"],
            "stations": [(r["episode_id"], r["station_id"]) for r in stations],
            "selected_facts": [
                [r["fact_id"], r["claim_id"], r["item_position"],
                 r["episode_id"], r["slot_id"], r["slot_position"],
                 r["episode_position"]]
                for r in selected
            ],
        })
        return signature, selected, share

    def _recompute_locked(self, conn: sqlite3.Connection, contract_id: str,
                          reason: str, force: bool) -> dict:
        """Must run inside a write transaction."""
        signature, selected, share = self._current_signature(conn, contract_id)
        latest = conn.execute(
            "SELECT * FROM share_runs WHERE contract_id = ? "
            "ORDER BY seq DESC LIMIT 1",
            (contract_id,),
        ).fetchone()
        if latest is not None and not force and latest["signature"] == signature:
            return {"run_id": latest["id"], "seq": latest["seq"],
                    "counted_plays": conn.execute(
                        "SELECT COUNT(*) AS n FROM share_entries "
                        "WHERE run_id = ?", (latest["id"],)).fetchone()["n"],
                    "unchanged": True}

        station_by_episode = {
            row["episode_id"]: row["station_id"]
            for row in conn.execute(
                "SELECT episode_id, station_id FROM share_stations "
                "WHERE contract_id = ?", (contract_id,))
        }
        seq = (latest["seq"] + 1) if latest is not None else 0
        cursor = conn.execute(
            "INSERT INTO share_runs(contract_id, seq, reason, computed_at, "
            "signature) VALUES (?,?,?,?,?)",
            (contract_id, seq, reason, utcnow(), signature),
        )
        run_id = cursor.lastrowid
        # History is append-only: previous entries stay but leave the balance
        # view via obsolete = 1.
        conn.execute(
            "UPDATE share_entries SET obsolete = 1 WHERE contract_id = ? "
            "AND obsolete = 0",
            (contract_id,),
        )
        for ordinal, row in enumerate(selected, start=1):
            conn.execute(
                "INSERT INTO share_entries(run_id, contract_id, seq, ordinal, "
                "station_id, amount, claim_id, fact_id, episode_id, slot_id, "
                "slot_position, claim_item_position, episode_position) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, contract_id, seq, ordinal,
                 station_by_episode[row["episode_id"]], share["share_amount"],
                 row["claim_id"], row["fact_id"], row["episode_id"],
                 row["slot_id"], row["slot_position"], row["item_position"],
                 row["episode_position"]),
            )
        self.db.audit(conn, "system", "recompute_share", "share_contract",
                      contract_id,
                      {"run_id": run_id, "seq": seq, "reason": reason,
                       "counted_plays": len(selected)})
        return {"run_id": run_id, "seq": seq,
                "counted_plays": len(selected), "unchanged": False}

    def ensure_fresh(self, reason: str = "auto") -> list[dict]:
        """Recompute every registered share contract whose inputs changed.

        Called before balances are read or quota is reserved, so late reports
        and corrections always flow through even though those endpoints know
        nothing about billing.
        """
        with self.db.tx() as conn:
            ids = [row["contract_id"]
                   for row in conn.execute(
                       "SELECT contract_id FROM share_contracts ORDER BY contract_id")]
            return [self._recompute_locked(conn, cid, reason=reason, force=False)
                    for cid in ids]

    def recompute(self, contract_id: str | None = None,
                  actor: str = "operator") -> list[dict]:
        with self.db.tx() as conn:
            if contract_id is not None:
                if conn.execute(
                    "SELECT 1 FROM share_contracts WHERE contract_id = ?",
                    (contract_id,),
                ).fetchone() is None:
                    raise SplitError(404, "share_contract_not_registered",
                                     f"no share terms for contract {contract_id!r}")
                targets = [contract_id]
            else:
                targets = [row["contract_id"] for row in conn.execute(
                    "SELECT contract_id FROM share_contracts ORDER BY contract_id")]
            results = []
            for cid in targets:
                run = self._recompute_locked(conn, cid, reason="manual",
                                             force=True)
                self.db.audit(conn, actor, "manual_recompute", "share_contract",
                              cid, {"run_id": run["run_id"], "seq": run["seq"]})
                results.append({"contract_id": cid, **run})
            return results

    # ------------------------------------------------------------------
    # Balances and ledger
    # ------------------------------------------------------------------

    def station_balances(self) -> list[dict]:
        self.ensure_fresh(reason="balance_read")
        with self.db.read() as conn:
            # Include stations whose entries are now obsolete and stations
            # that only ever had payouts, so an operator never sees a station
            # disappear just because its income was corrected away.
            stations = {
                row["station_id"]
                for row in conn.execute(
                    "SELECT DISTINCT station_id FROM share_entries"
                )
            }
            stations.update(
                row["station_id"] for row in conn.execute(
                    "SELECT DISTINCT station_id FROM payouts")
            )
            out = []
            for station_id in sorted(stations):
                out.append(self._balance_locked(conn, station_id))
            return out

    def _balance_locked(self, conn: sqlite3.Connection,
                        station_id: str) -> dict:
        accrued = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS n FROM share_entries "
            "WHERE station_id = ? AND obsolete = 0",
            (station_id,),
        ).fetchone()["n"]
        paid = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS n FROM payouts "
            "WHERE station_id = ? AND status = 'succeeded'",
            (station_id,),
        ).fetchone()["n"]
        in_flight = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS n FROM payouts "
            "WHERE station_id = ? AND status = 'pending'",
            (station_id,),
        ).fetchone()["n"]
        detail_count = conn.execute(
            "SELECT COUNT(*) AS n FROM share_entries "
            "WHERE station_id = ? AND obsolete = 0",
            (station_id,),
        ).fetchone()["n"]
        return {
            "station_id": station_id,
            "accrued": accrued,
            "paid": paid,
            "in_flight": in_flight,
            "receivable": max(0, accrued - paid - in_flight),
            "deductible": max(0, paid - accrued),
            "detail_count": detail_count,
        }

    def station_ledger(self, station_id: str,
                       include_obsolete: bool = False) -> dict:
        self.ensure_fresh(reason="ledger_read")
        with self.db.read() as conn:
            balance = self._balance_locked(conn, station_id)
            sql = """
                SELECT se.*, sr.reason AS run_reason, sr.computed_at AS run_at
                FROM share_entries se
                JOIN share_runs sr ON sr.id = se.run_id
                WHERE se.station_id = ?
            """
            if not include_obsolete:
                sql += " AND se.obsolete = 0"
            sql += " ORDER BY se.contract_id, se.ordinal, se.seq"
            details = [
                {
                    "entry_id": row["id"],
                    "contract_id": row["contract_id"],
                    "seq": row["seq"],
                    "ordinal": row["ordinal"],
                    "station_id": row["station_id"],
                    "amount": row["amount"],
                    "episode_id": row["episode_id"],
                    "slot_id": row["slot_id"],
                    "slot_position": row["slot_position"],
                    "claim_id": row["claim_id"],
                    "fact_id": row["fact_id"],
                    "claim_item_position": row["claim_item_position"],
                    "obsolete": bool(row["obsolete"]),
                    "run_reason": row["run_reason"],
                    "run_at": row["run_at"],
                }
                for row in conn.execute(sql, (station_id,))
            ]
            return {"balance": balance, "entries": details}

    def list_entries(self, contract_id: str | None = None,
                     station_id: str | None = None,
                     include_obsolete: bool = False) -> list[dict]:
        self.ensure_fresh(reason="entries_read")
        with self.db.read() as conn:
            sql = "SELECT * FROM share_entries WHERE 1 = 1"
            args: list[Any] = []
            if not include_obsolete:
                sql += " AND obsolete = 0"
            if contract_id is not None:
                sql += " AND contract_id = ?"
                args.append(contract_id)
            if station_id is not None:
                sql += " AND station_id = ?"
                args.append(station_id)
            sql += " ORDER BY contract_id, seq, ordinal"
            return [dict(row) | {"obsolete": bool(row["obsolete"])}
                    for row in conn.execute(sql, args)]

    def list_runs(self, contract_id: str | None = None) -> list[dict]:
        with self.db.read() as conn:
            sql = "SELECT * FROM share_runs"
            args: list[Any] = []
            if contract_id is not None:
                sql += " WHERE contract_id = ?"
                args.append(contract_id)
            sql += " ORDER BY contract_id, seq"
            rows = [dict(row) for row in conn.execute(sql, args)]
            for row in rows:
                row.pop("signature", None)
                row["counted_plays"] = conn.execute(
                    "SELECT COUNT(*) AS n FROM share_entries WHERE run_id = ?",
                    (row["id"],),
                ).fetchone()["n"]
            return rows

    # ------------------------------------------------------------------
    # Payouts
    # ------------------------------------------------------------------

    @staticmethod
    def _remote_order_no(request_no: str) -> str:
        # Deterministic so every retry of one request carries the same order
        # number the payout party already knows.
        return f"PO-{request_no}"

    def _payout_out(self, conn: sqlite3.Connection,
                    row: sqlite3.Row, replayed: bool = False,
                    remote_state: str | None = None) -> dict:
        events = [
            {"event_id": r["id"], "at": r["at"], "kind": r["kind"],
             "outcome": r["outcome"], "detail": json.loads(r["detail"])}
            for r in conn.execute(
                "SELECT * FROM payout_events WHERE payout_id = ? ORDER BY id",
                (row["id"],))
        ]
        return {
            "payout_id": row["id"],
            "request_no": row["request_no"],
            "remote_order_no": row["remote_order_no"],
            "station_id": row["station_id"],
            "amount": row["amount"],
            "status": row["status"],
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
            "last_error": row["last_error"],
            "remote_state": remote_state,
            "replayed": replayed,
            "events": events,
        }

    def _record_event(self, conn: sqlite3.Connection, payout_id: int,
                      kind: str, outcome: str, detail: dict) -> None:
        conn.execute(
            "INSERT INTO payout_events(payout_id, at, kind, outcome, detail) "
            "VALUES (?,?,?,?,?)",
            (payout_id, utcnow(), kind, outcome, json.dumps(detail, default=str)),
        )

    def request_payout(self, payload: PayoutIn,
                       actor: str = "operator",
                       simulate: str | None = None) -> dict:
        # Phase 1: serialised quota reservation.  The gateway is never called
        # while holding the write lock.
        with self.db.tx() as conn:
            self._recompute_all_locked(conn, reason="payout_request")
            existing = conn.execute(
                "SELECT * FROM payouts WHERE request_no = ?",
                (payload.request_no,),
            ).fetchone()
            if existing is not None:
                # Same key + same content: find the original order, no new
                # gateway call and no second reservation.  Use the explicit
                # replay endpoint to resend it after a lost acknowledgement.
                return self._handle_replay_locked(conn, existing, payload)
            balance = self._balance_locked(conn, payload.station_id)
            if payload.amount > balance["receivable"]:
                raise SplitError(
                    409, "quota_exceeded",
                    f"request {payload.amount} exceeds receivable "
                    f"{balance['receivable']} for station "
                    f"{payload.station_id!r}",
                    balance,
                )
            order_no = self._remote_order_no(payload.request_no)
            cursor = conn.execute(
                "INSERT INTO payouts(request_no, remote_order_no, station_id, "
                "amount, status, idempotency_hash, created_at) "
                "VALUES (?,?,?,?, 'pending', ?, ?)",
                (payload.request_no, order_no, payload.station_id,
                 payload.amount, _hash(
                     {"station_id": payload.station_id, "amount": payload.amount}),
                 utcnow()),
            )
            payout_id = cursor.lastrowid
            self._record_event(conn, payout_id, "submit", "created",
                               {"request_no": payload.request_no,
                                "remote_order_no": order_no})
            self.db.audit(conn, actor, "payout_request", "payout",
                          str(payout_id), payload.model_dump())
            row = conn.execute("SELECT * FROM payouts WHERE id = ?",
                               (payout_id,)).fetchone()
            reserved = dict(row)

        # Phase 2: call the separate payout party without a DB transaction.
        result, transport_error = self._gateway_submit(
            reserved["remote_order_no"], reserved["station_id"],
            reserved["amount"], simulate,
        )

        # Phase 3: persist whatever we learned.  Unknown answers leave the
        # order pending and its quota occupied.
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM payouts WHERE id = ?",
                               (reserved["id"],)).fetchone()
            self._apply_gateway_result(conn, row, result, transport_error,
                                       kind="submit")
            return self._payout_out(
                conn,
                conn.execute("SELECT * FROM payouts WHERE id = ?",
                             (reserved["id"],)).fetchone(),
                remote_state=(transport_error or result.status),
            )

    def _recompute_all_locked(self, conn: sqlite3.Connection, reason: str) -> None:
        ids = [r["contract_id"] for r in conn.execute(
            "SELECT contract_id FROM share_contracts ORDER BY contract_id")]
        for cid in ids:
            self._recompute_locked(conn, cid, reason=reason, force=False)

    def _handle_replay_locked(self, conn: sqlite3.Connection,
                              existing: sqlite3.Row,
                              payload: PayoutIn) -> dict:
        expected = _hash({"station_id": payload.station_id,
                          "amount": payload.amount})
        if existing["idempotency_hash"] != expected:
            raise SplitError(
                409, "request_no_conflict",
                f"request_no {payload.request_no!r} already exists with "
                f"different content "
                f"(station={existing['station_id']!r}, amount={existing['amount']})",
                {"existing": {"station_id": existing["station_id"],
                              "amount": existing["amount"]}},
            )
        # Same key, same content: return the original order.  The gateway
        # call happens via the explicit replay endpoint after commit.
        return self._payout_out(conn, existing, replayed=True)

    def _gateway_submit(self, order_no: str, station_id: str, amount: int,
                        simulate: str | None):
        try:
            result = self.gateway.submit(order_no, station_id, amount, simulate)
            return result, None
        except GatewayTransportError as exc:
            return None, f"transport_error: {exc}"

    def _apply_gateway_result(self, conn: sqlite3.Connection,
                              row: sqlite3.Row, result, transport_error: str | None,
                              kind: str) -> None:
        payout_id = row["id"]
        if transport_error is not None:
            # Lost response / timeout / restart before save: keep occupying.
            conn.execute(
                "UPDATE payouts SET last_error = ? WHERE id = ?",
                (transport_error, payout_id),
            )
            self._record_event(conn, payout_id, kind, "unknown",
                               {"error": transport_error})
            return
        if result.status == "succeeded":
            self._mark(conn, payout_id, "succeeded")
            self._record_event(conn, payout_id, kind, "succeeded",
                               result.payload)
        elif result.status == "failed":
            self._mark(conn, payout_id, "failed")
            self._record_event(conn, payout_id, kind, "failed",
                               result.payload)
            conn.execute(
                "UPDATE payouts SET last_error = ? WHERE id = ?",
                (result.payload.get("reason") or result.error or "remote failed",
                 payout_id),
            )
        elif result.status == "accepted":
            conn.execute(
                "UPDATE payouts SET last_error = NULL WHERE id = ?",
                (payout_id,),
            )
            self._record_event(conn, payout_id, kind, "accepted",
                               result.payload)
        elif result.status == "not_found":
            # The brief: if the party cannot find the order, keep the local
            # reservation; the operator retries with the original order no.
            conn.execute(
                "UPDATE payouts SET last_error = ? WHERE id = ?",
                ("remote order not found; quota retained", payout_id),
            )
            self._record_event(conn, payout_id, kind, "not_found",
                               result.payload)
        else:
            conn.execute(
                "UPDATE payouts SET last_error = ? WHERE id = ?",
                (result.error or "unexpected gateway response", payout_id),
            )
            self._record_event(conn, payout_id, kind, "unknown",
                               result.payload)

    @staticmethod
    def _mark(conn: sqlite3.Connection, payout_id: int, status: str) -> None:
        conn.execute(
            "UPDATE payouts SET status = ?, decided_at = ?, last_error = NULL "
            "WHERE id = ?",
            (status, utcnow(), payout_id),
        )

    def query_payout(self, payout_id: int,
                     actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM payouts WHERE id = ?",
                               (payout_id,)).fetchone()
            if row is None:
                raise SplitError(404, "payout_not_found",
                                 f"unknown payout {payout_id}")
            if row["status"] != "pending":
                return self._payout_out(conn, row,
                                        remote_state=row["status"])
            order_no = row["remote_order_no"]

        try:
            result = self.gateway.query(order_no)
            transport_error = None
        except GatewayTransportError as exc:
            result, transport_error = None, f"transport_error: {exc}"

        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM payouts WHERE id = ?",
                               (payout_id,)).fetchone()
            self._apply_gateway_result(conn, row, result, transport_error,
                                       kind="query")
            self.db.audit(conn, actor, "payout_query", "payout",
                          str(payout_id),
                          {"result": transport_error or result.status})
            return self._payout_out(
                conn,
                conn.execute("SELECT * FROM payouts WHERE id = ?",
                             (payout_id,)).fetchone(),
                remote_state=(transport_error or result.status),
            )

    def replay_payout(self, request_no: str,
                      actor: str = "operator",
                      simulate: str | None = None) -> dict:
        """Resend an existing order under its original remote order number."""
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT * FROM payouts WHERE request_no = ?", (request_no,)
            ).fetchone()
            if row is None:
                raise SplitError(404, "payout_not_found",
                                 f"unknown request_no {request_no!r}")
            snapshot = dict(row)

        result, transport_error = self._gateway_submit(
            snapshot["remote_order_no"], snapshot["station_id"],
            snapshot["amount"], simulate,
        )
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM payouts WHERE id = ?",
                               (snapshot["id"],)).fetchone()
            self._apply_gateway_result(conn, row, result, transport_error,
                                       kind="replay")
            self.db.audit(conn, actor, "payout_replay", "payout",
                          str(snapshot["id"]),
                          {"remote_order_no": snapshot["remote_order_no"],
                           "result": transport_error or result.status})
            return self._payout_out(
                conn,
                conn.execute("SELECT * FROM payouts WHERE id = ?",
                             (snapshot["id"],)).fetchone(),
                replayed=True,
                remote_state=(transport_error or result.status),
            )

    def get_payout(self, payout_id: int) -> dict:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM payouts WHERE id = ?",
                               (payout_id,)).fetchone()
            if row is None:
                raise SplitError(404, "payout_not_found",
                                 f"unknown payout {payout_id}")
            return self._payout_out(conn, row, remote_state=row["status"])

    def get_payout_by_request(self, request_no: str) -> dict:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM payouts WHERE request_no = ?", (request_no,)
            ).fetchone()
            if row is None:
                raise SplitError(404, "payout_not_found",
                                 f"unknown request_no {request_no!r}")
            return self._payout_out(conn, row, remote_state=row["status"])

    def list_payouts(self, station_id: str | None = None,
                     status: str | None = None) -> list[dict]:
        with self.db.read() as conn:
            sql = "SELECT * FROM payouts"
            clauses = []
            args: list[Any] = []
            if station_id is not None:
                clauses.append("station_id = ?")
                args.append(station_id)
            if status is not None:
                clauses.append("status = ?")
                args.append(status)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY id"
            return [self._payout_out(conn, row, remote_state=row["status"])
                    for row in conn.execute(sql, args)]
