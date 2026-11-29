"""Advertiser billing, monthly close and payment application.

The network bills advertisers once a natural month and applies incoming
payments against the resulting charge lines.  Everything here is driven by
the *effective* broadcast facts maintained by :mod:`app.service`; reports and
corrections never touch billing directly, their fee effects land at the next
monthly close.

Billing rules
-------------
* A play is billable only when it is a currently effective **full play** and
  both registrations exist: its issue's attribution month (``YYYY-MM``) and
  its contract's fixed unit price (positive integer cents).  Missing either
  registration holds the play back; a later registration is picked up by the
  next close.
* Every full play is charged at the contract unit price, including plays
  beyond the contracted commitment.  The advertiser is the contract's client.
* A play keeps one permanent identity: the original claim number plus its
  in-segment position.  A later correction that turns the play into a short
  play or a non-play fully reverses the earlier charge; correcting it back to
  a full play charges it again.  Replacing only the report id while the full
  play state is unchanged creates no fee change.

Close rules
-----------
* The whole network closes one month at a time.  The first close starts at
  the earliest registered billing month; afterwards closes follow the
  calendar, one natural month at a time, and empty months are allowed.
* A close bills every full play that is effective at close time, attributed
  to a month no later than the close month, and not yet booked; and reverses
  every still-valid charge whose play stopped being a full play.
* Bills and their lines are immutable.  A reversal is a new, negative line in
  a new bill that names the bill and line number it reverses; the original
  bill keeps every original line and its original total forever.
* Lines inside a bill are numbered ascending by original attribution month,
  claim number and in-segment position, and each line records the exact
  effective fact (and player report) it was booked from.

Payments
--------
* Operations registers each payment with a unique serial number and a
  positive integer-cent amount.  Re-sending the same serial with the same
  content returns the original record; different content is refused.
* After each payment registration and after each close, every client's
  unallocated money is applied to its earliest open charge line in order of
  bill month and in-bill line number; payments are spent in arrival order.
* Reversing a charge line releases the money previously applied to it back to
  the original payments' available balances and re-runs the same sweep;
  allocations on every other line are untouched.  Money with no debt left is
  held as prepayment.

All mutating endpoints run inside the serialised database transaction, so
concurrent closes, payments and report corrections are equivalent to some
serial ordering, and every document survives a restart.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from .db import Database, utcnow
from .models import (
    BillingCloseIn,
    ContractPriceIn,
    EpisodeBillingMonthIn,
    PaymentIn,
)


class BillingError(Exception):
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


def add_month(month: str, delta: int) -> str:
    """Calendar arithmetic on ``YYYY-MM`` keys."""
    year, mon = (int(part) for part in month.split("-"))
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


class BillingService:
    def __init__(self, database: Database) -> None:
        self.db = database

    # ------------------------------------------------------------------
    # Registrations (fixed once set)
    # ------------------------------------------------------------------

    def register_episode_month(self, episode_id: str,
                               payload: EpisodeBillingMonthIn,
                               actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM episodes WHERE id = ?",
                            (episode_id,)).fetchone() is None:
                raise BillingError(404, "episode_not_found",
                                   f"unknown episode {episode_id!r}")
            existing = conn.execute(
                "SELECT * FROM episode_billing_months WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
            if existing is not None:
                if existing["billing_month"] == payload.billing_month:
                    return {"episode_id": episode_id,
                            "billing_month": existing["billing_month"],
                            "registered_at": existing["registered_at"],
                            "replayed": True}
                raise BillingError(
                    409, "billing_month_conflict",
                    f"episode {episode_id!r} is already attributed to "
                    f"{existing['billing_month']!r}; attribution months are fixed",
                    {"episode_id": episode_id,
                     "existing": existing["billing_month"],
                     "requested": payload.billing_month},
                )
            conn.execute(
                "INSERT INTO episode_billing_months(episode_id, billing_month, "
                "registered_at) VALUES (?,?,?)",
                (episode_id, payload.billing_month, utcnow()),
            )
            self.db.audit(conn, actor, "register_billing_month", "episode",
                          episode_id, payload.model_dump())
            return {"episode_id": episode_id,
                    "billing_month": payload.billing_month,
                    "registered_at": utcnow(), "replayed": False}

    def register_contract_price(self, contract_id: str,
                                payload: ContractPriceIn,
                                actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM contracts WHERE id = ?",
                            (contract_id,)).fetchone() is None:
                raise BillingError(404, "contract_not_found",
                                   f"unknown contract {contract_id!r}")
            existing = conn.execute(
                "SELECT * FROM contract_prices WHERE contract_id = ?",
                (contract_id,),
            ).fetchone()
            if existing is not None:
                if existing["unit_price"] == payload.unit_price:
                    return {"contract_id": contract_id,
                            "unit_price": existing["unit_price"],
                            "registered_at": existing["registered_at"],
                            "replayed": True}
                raise BillingError(
                    409, "contract_price_conflict",
                    f"contract {contract_id!r} already has a fixed unit price "
                    f"of {existing['unit_price']} cents",
                    {"contract_id": contract_id,
                     "existing": existing["unit_price"],
                     "requested": payload.unit_price},
                )
            conn.execute(
                "INSERT INTO contract_prices(contract_id, unit_price, "
                "registered_at) VALUES (?,?,?)",
                (contract_id, payload.unit_price, utcnow()),
            )
            self.db.audit(conn, actor, "register_contract_price", "contract",
                          contract_id, payload.model_dump())
            return {"contract_id": contract_id,
                    "unit_price": payload.unit_price,
                    "registered_at": utcnow(), "replayed": False}

    # ------------------------------------------------------------------
    # Monthly close
    # ------------------------------------------------------------------

    def close_month(self, payload: BillingCloseIn | None = None,
                    actor: str = "operator") -> dict:
        requested = payload.billing_month if payload is not None else None
        with self.db.tx() as conn:
            latest = conn.execute(
                "SELECT * FROM billing_periods ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if latest is not None:
                if requested is not None:
                    closed = conn.execute(
                        "SELECT * FROM billing_periods WHERE billing_month = ?",
                        (requested,),
                    ).fetchone()
                    if closed is not None:
                        # Re-running a closed month returns the original result.
                        return self._period_out(conn, closed, replayed=True)
                    expected = add_month(latest["billing_month"], 1)
                    if requested != expected:
                        raise BillingError(
                            409, "close_out_of_order",
                            f"the next closeable month is {expected!r}, not "
                            f"{requested!r}; months close one natural month at a time",
                            {"expected": expected, "requested": requested},
                        )
                    target = requested
                else:
                    target = add_month(latest["billing_month"], 1)
            else:
                earliest = conn.execute(
                    "SELECT MIN(billing_month) AS m FROM episode_billing_months"
                ).fetchone()["m"]
                if earliest is None:
                    raise BillingError(
                        409, "no_billing_month_registered",
                        "register an issue attribution month before the first close",
                    )
                if requested is not None and requested != earliest:
                    raise BillingError(
                        409, "first_close_month_mismatch",
                        f"the first close must start at the earliest registered "
                        f"billing month {earliest!r}, not {requested!r}",
                        {"earliest": earliest, "requested": requested},
                    )
                target = earliest

            changes = self._collect_changes(conn, target)
            seq = latest["seq"] + 1 if latest is not None else 0
            cursor = conn.execute(
                "INSERT INTO billing_periods(billing_month, seq, closed_at, "
                "bill_count, line_count) VALUES (?,?,?,0,0)",
                (target, seq, utcnow()),
            )
            period_id = cursor.lastrowid
            affected_clients = set()
            line_count = 0
            for client_id, client_changes in sorted(changes.items()):
                bill_id, n_lines = self._write_bill(
                    conn, period_id, target, client_id, client_changes)
                line_count += n_lines
                affected_clients.add(client_id)
            conn.execute(
                "UPDATE billing_periods SET bill_count = ?, line_count = ? "
                "WHERE id = ?",
                (len(changes), line_count, period_id),
            )
            # Reversals release the money on the reversed lines; then every
            # affected advertiser's available money is re-applied in order.
            for client_id in sorted(affected_clients):
                self._sweep_client_locked(conn, client_id,
                                          reason=f"close {target}")
            self.db.audit(conn, actor, "billing_close", "billing_period",
                          str(period_id),
                          {"billing_month": target, "seq": seq,
                           "bill_count": len(changes), "line_count": line_count})
            period = conn.execute(
                "SELECT * FROM billing_periods WHERE id = ?", (period_id,)
            ).fetchone()
            return self._period_out(conn, period, replayed=False)

    def _candidate_plays(self, conn: sqlite3.Connection,
                         month: str) -> list[sqlite3.Row]:
        """Full plays effective at close time, both registrations present,
        attributed to a month no later than the close month."""
        return list(conn.execute(
            """
            SELECT ef.claim_id, ef.position AS claim_item_position,
                   ev.id AS fact_id, ev.report_id,
                   ci.contract_id, co.client_id, cp.unit_price,
                   ebm.billing_month,
                   c.slot_id, s.position AS slot_position, s.episode_id
            FROM effective_facts ef
            JOIN playback_events ev ON ev.id = ef.fact_id
            JOIN claim_items ci ON ci.claim_id = ef.claim_id
                                     AND ci.position = ef.position
            JOIN contracts co ON co.id = ci.contract_id
            JOIN claims c ON c.id = ef.claim_id
            JOIN slots s ON s.id = c.slot_id
            JOIN episode_billing_months ebm ON ebm.episode_id = s.episode_id
            JOIN contract_prices cp ON cp.contract_id = ci.contract_id
            WHERE ef.counts = 1 AND ebm.billing_month <= ?
            ORDER BY ebm.billing_month, ef.claim_id, ef.position
            """,
            (month,),
        ))

    def _collect_changes(self, conn: sqlite3.Connection,
                         month: str) -> dict[str, list[dict]]:
        """Group this close's fee changes by advertiser.

        ``charge``  - a billable full play never booked, or booked again after
                      its earlier charge was reversed;
        ``reversal`` - a still-valid charge whose play is no longer a full play.
        """
        candidates = self._candidate_plays(conn, month)
        candidate_keys = {
            (row["claim_id"], row["claim_item_position"]): row
            for row in candidates
        }
        states = {
            (row["claim_id"], row["claim_item_position"]): row
            for row in conn.execute("SELECT * FROM billing_play_states")
        }
        current_facts = {
            (row["claim_id"], row["position"]): row
            for row in conn.execute(
                """
                SELECT ef.claim_id, ef.position, ev.id AS fact_id,
                       ev.report_id, ef.outcome
                FROM effective_facts ef
                JOIN playback_events ev ON ev.id = ef.fact_id
                WHERE ef.claim_id IN (
                    SELECT DISTINCT claim_id FROM billing_play_states)
                """
            )
        }
        changes: dict[str, list[dict]] = {}

        def add(client_id: str, change: dict) -> None:
            changes.setdefault(client_id, []).append(change)

        for row in candidates:
            key = (row["claim_id"], row["claim_item_position"])
            state = states.get(key)
            if state is not None and state["last_kind"] == "charge":
                # Still a full play and already charged: no fee change.  A
                # different report id alone must not produce anything.
                continue
            add(row["client_id"], {
                "kind": "charge",
                "contract_id": row["contract_id"],
                "amount": row["unit_price"],
                "billing_month": row["billing_month"],
                "claim_id": row["claim_id"],
                "claim_item_position": row["claim_item_position"],
                "episode_id": row["episode_id"],
                "slot_id": row["slot_id"],
                "slot_position": row["slot_position"],
                "fact_id": row["fact_id"],
                "report_id": row["report_id"],
            })

        for key, state in states.items():
            if state["last_kind"] != "charge":
                continue
            if key in candidate_keys:
                continue  # still a full play: the charge stands
            fact = current_facts.get(key)
            original = conn.execute(
                "SELECT * FROM bill_lines WHERE id = ?",
                (state["last_line_id"],),
            ).fetchone()
            add(state["client_id"], {
                "kind": "reversal",
                "contract_id": state["contract_id"],
                "amount": -original["amount"],
                "billing_month": state["last_billing_month"],
                "claim_id": state["claim_id"],
                "claim_item_position": state["claim_item_position"],
                "episode_id": state["episode_id"],
                "slot_id": state["slot_id"],
                "slot_position": state["slot_position"],
                "fact_id": fact["fact_id"] if fact is not None else state["last_fact_id"],
                "report_id": fact["report_id"] if fact is not None else state["last_report_id"],
                "reversed_bill_id": original["bill_id"],
                "reversed_line_no": original["line_no"],
            })

        for client_changes in changes.values():
            client_changes.sort(key=lambda ch: (
                ch["billing_month"], ch["claim_id"], ch["claim_item_position"]))
        return changes

    def _write_bill(self, conn: sqlite3.Connection, period_id: int,
                    month: str, client_id: str,
                    client_changes: list[dict]) -> tuple[int, int]:
        total = sum(change["amount"] for change in client_changes)
        cursor = conn.execute(
            "INSERT INTO bills(period_id, client_id, billing_month, "
            "total_amount, created_at) VALUES (?,?,?,?,?)",
            (period_id, client_id, month, total, utcnow()),
        )
        bill_id = cursor.lastrowid
        for line_no, change in enumerate(client_changes, start=1):
            line_cursor = conn.execute(
                """
                INSERT INTO bill_lines(bill_id, line_no, client_id, contract_id,
                    kind, amount, status, billing_month, claim_id,
                    claim_item_position, episode_id, slot_id, slot_position,
                    fact_id, report_id, reversed_bill_id, reversed_line_no)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (bill_id, line_no, client_id, change["contract_id"],
                 change["kind"], change["amount"],
                 "active", change["billing_month"], change["claim_id"],
                 change["claim_item_position"], change["episode_id"],
                 change["slot_id"], change["slot_position"],
                 change["fact_id"], change["report_id"],
                 change.get("reversed_bill_id"),
                 change.get("reversed_line_no")),
            )
            line_id = line_cursor.lastrowid
            conn.execute(
                """
                INSERT INTO billing_play_states(claim_id, claim_item_position,
                    client_id, contract_id, episode_id, slot_id, slot_position,
                    last_kind, last_line_id, last_fact_id, last_report_id,
                    last_outcome, last_billing_month, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(claim_id, claim_item_position) DO UPDATE SET
                    last_kind = excluded.last_kind,
                    last_line_id = excluded.last_line_id,
                    last_fact_id = excluded.last_fact_id,
                    last_report_id = excluded.last_report_id,
                    last_outcome = excluded.last_outcome,
                    last_billing_month = excluded.last_billing_month,
                    updated_at = excluded.updated_at
                """,
                (change["claim_id"], change["claim_item_position"], client_id,
                 change["contract_id"], change["episode_id"],
                 change["slot_id"], change["slot_position"],
                 change["kind"], line_id, change["fact_id"],
                 change["report_id"],
                 "played" if change["kind"] == "charge" else "not_full",
                 change["billing_month"], utcnow()),
            )
            if change["kind"] == "reversal":
                self._apply_reversal_locked(conn, change, line_id)
        return bill_id, len(client_changes)

    def _apply_reversal_locked(self, conn: sqlite3.Connection,
                               change: dict, reversal_line_id: int) -> None:
        """Mark the referenced charge reversed and release everything still
        applied to it back to the original payments' available balances."""
        original_line_id = self._line_id(
            conn, change["reversed_bill_id"], change["reversed_line_no"])
        conn.execute(
            "UPDATE bill_lines SET status = 'reversed' WHERE id = ?",
            (original_line_id,),
        )
        already_released = {
            row["released_allocation_id"]
            for row in conn.execute(
                "SELECT released_allocation_id FROM payment_allocations "
                "WHERE released_allocation_id IS NOT NULL")
        }
        applies = conn.execute(
            "SELECT * FROM payment_allocations WHERE bill_line_id = ? "
            "AND kind = 'apply' ORDER BY id",
            (original_line_id,),
        ).fetchall()
        for apply_row in applies:
            if apply_row["id"] in already_released:
                continue
            conn.execute(
                "INSERT INTO payment_allocations(payment_id, bill_line_id, "
                "amount, kind, released_allocation_id, reason, created_at) "
                "VALUES (?,?,?, 'release', ?, ?, ?)",
                (apply_row["payment_id"], reversal_line_id, apply_row["amount"],
                 apply_row["id"],
                 f"reversed by bill line {reversal_line_id}", utcnow()),
            )

    @staticmethod
    def _line_id(conn: sqlite3.Connection, bill_id: int,
                 line_no: int) -> int:
        return conn.execute(
            "SELECT id FROM bill_lines WHERE bill_id = ? AND line_no = ?",
            (bill_id, line_no),
        ).fetchone()["id"]

    # ------------------------------------------------------------------
    # Payment application sweep
    # ------------------------------------------------------------------

    def _payment_available(self, conn: sqlite3.Connection,
                           payment_row: sqlite3.Row) -> int:
        used = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN kind = 'apply' THEN amount "
            "ELSE -amount END), 0) AS n FROM payment_allocations "
            "WHERE payment_id = ?",
            (payment_row["id"],),
        ).fetchone()["n"]
        return payment_row["amount"] - used

    def _sweep_client_locked(self, conn: sqlite3.Connection,
                             client_id: str, reason: str) -> list[dict]:
        """Apply available money to the earliest open charge lines.

        Lines order: bill (close) month, then in-bill line number.  Payments
        are spent in service-arrival (id) order.  Existing allocations are
        never moved; the sweep only tops lines up.
        """
        payments = conn.execute(
            "SELECT * FROM payments WHERE client_id = ? ORDER BY id",
            (client_id,),
        ).fetchall()
        available = {p["id"]: self._payment_available(conn, p) for p in payments}
        open_lines = conn.execute(
            f"""
            SELECT bl.*, b.billing_month AS bill_month
            FROM bill_lines bl JOIN bills b ON b.id = bl.bill_id
            WHERE bl.client_id = ? AND bl.kind = 'charge'
              AND bl.status = 'active'
            ORDER BY b.billing_month, bl.line_no, bl.id
            """,
            (client_id,),
        ).fetchall()
        moves: list[dict] = []
        for line in open_lines:
            allocated = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN kind = 'apply' THEN amount "
                "ELSE -amount END), 0) AS n FROM payment_allocations "
                "WHERE bill_line_id = ?",
                (line["id"],),
            ).fetchone()["n"]
            remaining = line["amount"] - allocated
            for payment in payments:
                if remaining <= 0:
                    break
                avail = available[payment["id"]]
                if avail <= 0:
                    continue
                take = min(avail, remaining)
                conn.execute(
                    "INSERT INTO payment_allocations(payment_id, bill_line_id, "
                    "amount, kind, reason, created_at) "
                    "VALUES (?,?,?, 'apply', ?, ?)",
                    (payment["id"], line["id"], take, reason, utcnow()),
                )
                available[payment["id"]] -= take
                remaining -= take
                moves.append({"payment_id": payment["id"],
                              "bill_line_id": line["id"], "amount": take})
        return moves

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------

    def register_payment(self, payload: PaymentIn,
                         actor: str = "operator") -> dict:
        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT * FROM payments WHERE serial_no = ?",
                (payload.serial_no,),
            ).fetchone()
            if existing is not None:
                expected = _hash({"client_id": payload.client_id,
                                  "amount": payload.amount})
                if existing["idempotency_hash"] != expected:
                    raise BillingError(
                        409, "payment_serial_conflict",
                        f"serial {payload.serial_no!r} already exists with "
                        f"different content (client={existing['client_id']!r}, "
                        f"amount={existing['amount']})",
                        {"existing": {"client_id": existing["client_id"],
                                      "amount": existing["amount"]}},
                    )
                return self._payment_out(conn, existing, replayed=True)
            cursor = conn.execute(
                "INSERT INTO payments(serial_no, client_id, amount, "
                "idempotency_hash, received_at) VALUES (?,?,?,?,?)",
                (payload.serial_no, payload.client_id, payload.amount,
                 _hash({"client_id": payload.client_id,
                        "amount": payload.amount}), utcnow()),
            )
            payment_id = cursor.lastrowid
            self.db.audit(conn, actor, "register_payment", "payment",
                          str(payment_id), payload.model_dump())
            # The payment may precede every bill: with no open lines its money
            # simply stays on the payment as prepayment.
            self._sweep_client_locked(conn, payload.client_id,
                                      reason=f"payment {payload.serial_no}")
            row = conn.execute("SELECT * FROM payments WHERE id = ?",
                               (payment_id,)).fetchone()
            return self._payment_out(conn, row, replayed=False)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def _line_out(self, conn: sqlite3.Connection,
                  row: sqlite3.Row) -> dict:
        return {
            "line_id": row["id"],
            "bill_id": row["bill_id"],
            "line_no": row["line_no"],
            "client_id": row["client_id"],
            "contract_id": row["contract_id"],
            "kind": row["kind"],
            "amount": row["amount"],
            "status": row["status"],
            "billing_month": row["billing_month"],
            "claim_id": row["claim_id"],
            "claim_item_position": row["claim_item_position"],
            "episode_id": row["episode_id"],
            "slot_id": row["slot_id"],
            "slot_position": row["slot_position"],
            "fact_id": row["fact_id"],
            "report_id": row["report_id"],
            "reversed_bill_id": row["reversed_bill_id"],
            "reversed_line_no": row["reversed_line_no"],
        }

    def _bill_out(self, conn: sqlite3.Connection,
                  row: sqlite3.Row) -> dict:
        lines = [
            self._line_out(conn, line)
            for line in conn.execute(
                "SELECT * FROM bill_lines WHERE bill_id = ? ORDER BY line_no",
                (row["id"],))
        ]
        return {
            "bill_id": row["id"],
            "period_id": row["period_id"],
            "client_id": row["client_id"],
            "billing_month": row["billing_month"],
            "total_amount": row["total_amount"],
            "created_at": row["created_at"],
            "lines": lines,
        }

    def _period_out(self, conn: sqlite3.Connection,
                    row: sqlite3.Row, replayed: bool) -> dict:
        bills = [
            self._bill_out(conn, bill_row)
            for bill_row in conn.execute(
                "SELECT * FROM bills WHERE period_id = ? "
                "ORDER BY client_id, id", (row["id"],))
        ]
        return {
            "period_id": row["id"],
            "billing_month": row["billing_month"],
            "seq": row["seq"],
            "closed_at": row["closed_at"],
            "bill_count": row["bill_count"],
            "line_count": row["line_count"],
            "replayed": replayed,
            "bills": bills,
        }

    def list_periods(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM billing_periods ORDER BY seq").fetchall()
            return [self._period_out(conn, row, replayed=False) for row in rows]

    def list_bills(self, billing_month: str | None = None,
                   client_id: str | None = None) -> list[dict]:
        with self.db.read() as conn:
            sql = "SELECT b.* FROM bills b JOIN billing_periods p ON p.id = b.period_id"
            clauses: list[str] = []
            args: list[Any] = []
            if billing_month is not None:
                clauses.append("b.billing_month = ?")
                args.append(billing_month)
            if client_id is not None:
                clauses.append("b.client_id = ?")
                args.append(client_id)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY p.seq, b.client_id, b.id"
            return [self._bill_out(conn, row)
                    for row in conn.execute(sql, args)]

    def get_bill(self, bill_id: int) -> dict:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM bills WHERE id = ?",
                               (bill_id,)).fetchone()
            if row is None:
                raise BillingError(404, "bill_not_found",
                                   f"unknown bill {bill_id}")
            return self._bill_out(conn, row)

    def client_balance(self, client_id: str) -> dict:
        with self.db.read() as conn:
            payments = conn.execute(
                "SELECT * FROM payments WHERE client_id = ? ORDER BY id",
                (client_id,),
            ).fetchall()
            open_lines = conn.execute(
                """
                SELECT bl.id, bl.amount,
                    COALESCE(SUM(CASE WHEN pa.kind = 'apply' THEN pa.amount
                                      ELSE -pa.amount END), 0) AS allocated
                FROM bill_lines bl
                LEFT JOIN payment_allocations pa ON pa.bill_line_id = bl.id
                WHERE bl.client_id = ? AND bl.kind = 'charge'
                  AND bl.status = 'active'
                GROUP BY bl.id
                """,
                (client_id,),
            ).fetchall()
            outstanding = sum(
                max(0, line["amount"] - line["allocated"]) for line in open_lines
            )
            prepayment = sum(
                max(0, self._payment_available(conn, payment))
                for payment in payments
            )
            if not payments and not open_lines and conn.execute(
                "SELECT 1 FROM contracts WHERE client_id = ? LIMIT 1",
                (client_id,),
            ).fetchone() is None:
                raise BillingError(404, "client_not_found",
                                   f"unknown client {client_id!r}")
            return {
                "client_id": client_id,
                "outstanding": outstanding,
                "prepayment": prepayment,
                "open_line_count": len(open_lines),
                "payment_count": len(payments),
            }

    def _allocation_out(self, conn: sqlite3.Connection,
                        row: sqlite3.Row) -> dict:
        line = conn.execute(
            "SELECT bl.*, b.billing_month AS bill_month FROM bill_lines bl "
            "JOIN bills b ON b.id = bl.bill_id WHERE bl.id = ?",
            (row["bill_line_id"],),
        ).fetchone()
        return {
            "allocation_id": row["id"],
            "kind": row["kind"],
            "amount": row["amount"],
            "payment_id": row["payment_id"],
            "bill_id": line["bill_id"],
            "bill_month": line["bill_month"],
            "line_no": line["line_no"],
            "reversed_line": row["kind"] == "reversal",
            "released_allocation_id": row["released_allocation_id"],
            "reason": row["reason"],
            "created_at": row["created_at"],
        }

    def _payment_out(self, conn: sqlite3.Connection,
                     row: sqlite3.Row, replayed: bool) -> dict:
        allocations = [
            self._allocation_out(conn, alloc_row)
            for alloc_row in conn.execute(
                "SELECT * FROM payment_allocations WHERE payment_id = ? "
                "ORDER BY id", (row["id"],))
        ]
        return {
            "payment_id": row["id"],
            "serial_no": row["serial_no"],
            "client_id": row["client_id"],
            "amount": row["amount"],
            "received_at": row["received_at"],
            "replayed": replayed,
            "available_balance": self._payment_available(conn, row),
            "allocations": allocations,
        }

    def list_payments(self, client_id: str | None = None) -> list[dict]:
        with self.db.read() as conn:
            sql = "SELECT * FROM payments"
            args: list[Any] = []
            if client_id is not None:
                sql += " WHERE client_id = ?"
                args.append(client_id)
            sql += " ORDER BY id"
            return [self._payment_out(conn, row, replayed=False)
                    for row in conn.execute(sql, args)]

    def get_payment(self, payment_id: int) -> dict:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM payments WHERE id = ?",
                               (payment_id,)).fetchone()
            if row is None:
                raise BillingError(404, "payment_not_found",
                                   f"unknown payment {payment_id}")
            return self._payment_out(conn, row, replayed=False)

    def get_payment_by_serial(self, serial_no: str) -> dict:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM payments WHERE serial_no = ?",
                               (serial_no,)).fetchone()
            if row is None:
                raise BillingError(404, "payment_not_found",
                                   f"unknown payment serial {serial_no!r}")
            return self._payment_out(conn, row, replayed=False)
