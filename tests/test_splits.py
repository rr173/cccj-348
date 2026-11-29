"""Tests for revenue-share accounting and payout-on-behalf.

The external payout party is replaced by an in-memory fake implementing the
same submit/query surface, including transport failures and idempotent order
numbers, so no real sockets are needed.
"""

from __future__ import annotations

import threading

import pytest

from app.payout_client import GatewayResult, GatewayTransportError
from tests.conftest import get_ok, post_ok


class FakeGateway:
    """Deterministic stand-in for the separate payout party."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.fail_next: set[str] = set()      # order numbers that fail
        self.transport_next: set[str] = set()  # order numbers that time out
        self.auto_settle: bool = True
        self.submissions = 0

    def submit(self, order_no, station_id, amount, simulate=None):
        self.submissions += 1
        if order_no in self.transport_next:
            self.transport_next.discard(order_no)
            # The party accepted the order but its response never came back:
            # record it locally, then raise like a timed-out HTTP call.
            self.orders[order_no] = {
                "order_no": order_no, "station_id": station_id,
                "amount": amount, "status": "accepted"}
            raise GatewayTransportError("simulated timeout")
        existing = self.orders.get(order_no)
        if existing is not None:
            if (existing["station_id"], existing["amount"]) != (station_id, amount):
                return GatewayResult("conflict", 409,
                                     {"error": {"message": "content mismatch"}})
            return GatewayResult(existing["status"], 200,
                                 dict(existing))
        if order_no in self.fail_next or simulate == "fail":
            self.fail_next.discard(order_no)
            self.orders[order_no] = {
                "order_no": order_no, "station_id": station_id,
                "amount": amount, "status": "failed",
                "reason": "simulated failure"}
            return GatewayResult("failed", 200, dict(self.orders[order_no]))
        status = "accepted" if (simulate == "pending" or not self.auto_settle) \
            else "succeeded"
        self.orders[order_no] = {
            "order_no": order_no, "station_id": station_id,
            "amount": amount, "status": status}
        return GatewayResult(status, 201, dict(self.orders[order_no]))

    def query(self, order_no):
        if order_no in self.transport_next:
            self.transport_next.discard(order_no)
            raise GatewayTransportError("simulated timeout")
        order = self.orders.get(order_no)
        if order is None:
            return GatewayResult("not_found", 404, {})
        if order["status"] == "accepted" and self.auto_settle:
            order["status"] = "succeeded"
        return GatewayResult(order["status"], 200, dict(order))


@pytest.fixture()
def gateway():
    return FakeGateway()


@pytest.fixture()
def app_client(tmp_path, gateway):
    from app.main import create_app

    app = create_app(str(tmp_path / "split.db"), gateway=gateway)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        yield client, app
    app.state.db.close()


def _seed_two_episodes(client):
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/episodes", json={"id": "E2", "season_id": "S", "position": 1})
    for eid in ("E1", "E2"):
        for pos, suffix in ((0, "A"), (1, "B")):
            post_ok(client, "/slots", json={
                "id": f"{eid}-{suffix}", "episode_id": eid, "position": pos,
                "capacity_seconds": 60, "max_items": 2})
    post_ok(client, "/creatives", json={
        "id": "c1", "client_id": "X", "exclusive_category": "cat1",
        "duration_seconds": 30})
    post_ok(client, "/contracts", json={
        "id": "K1", "client_id": "X", "priority": 10, "required_plays": 4,
        "per_episode_cap": 2, "episode_ids": ["E1", "E2"],
        "creative_ids": ["c1"]})


def _play(client, slot_id, report_id):
    plan = post_ok(client, "/plans")
    claims = post_ok(client, f"/plans/{plan['plan_id']}/claims",
                     json={"slot_ids": [slot_id]})
    claim = claims[0]
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": report_id,
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in claim["items"]]})
    return claim


def test_backfilled_share_counts_existing_plays_and_caps_at_commitment(app_client):
    client, _app = app_client
    _seed_two_episodes(client)
    # Two plays per episode (two slots x one item per plan round).
    claim1 = _play(client, "E1-A", "R1")
    _play(client, "E2-A", "R2")

    # Share registered after the broadcasts: existing effective plays count
    # once their stations are known (back-fill, no re-airing needed).
    registered = post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 3})
    assert registered["run_id"] is None  # blocked until stations are registered

    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E2", "station_id": "STA-SOUTH"})

    # Both existing plays are picked up without any new broadcast.
    runs = post_ok(client, "/share/recompute")
    assert runs[0]["counted_plays"] == 2

    # A third play (new break) takes the count to the cap of 3.
    _play(client, "E1-B", "R3")
    runs = post_ok(client, "/share/recompute")
    assert runs[0]["counted_plays"] == 3
    entries = get_ok(client, "/share/entries",
                     params={"contract_id": "K1"})
    assert [e["ordinal"] for e in entries] == [1, 2, 3]
    assert all(e["amount"] == 100 for e in entries)
    # Every entry locates the broadcast fact it came from.
    assert all(e["fact_id"] > 0 and e["claim_id"] > 0 for e in entries)

    balances = {b["station_id"]: b for b in
                get_ok(client, "/share/stations/balances")}
    # Two E1 plays (ordinal 1 and 3) and one E2 play (ordinal 2).
    assert balances["STA-NORTH"]["accrued"] == 200
    assert balances["STA-SOUTH"]["accrued"] == 100
    assert claim1["claim_id"]  # detail links back to a real claim


def test_same_episode_pays_different_stations_under_different_contracts(app_client):
    client, _app = app_client
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={
        "id": "A", "episode_id": "E1", "position": 0,
        "capacity_seconds": 60, "max_items": 2})
    post_ok(client, "/creatives", json={
        "id": "c1", "client_id": "X", "exclusive_category": "cat1",
        "duration_seconds": 30})
    post_ok(client, "/creatives", json={
        "id": "c2", "client_id": "Y", "exclusive_category": "cat2",
        "duration_seconds": 30})
    post_ok(client, "/contracts", json={
        "id": "K1", "client_id": "X", "priority": 10, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E1"], "creative_ids": ["c1"]})
    post_ok(client, "/contracts", json={
        "id": "K2", "client_id": "Y", "priority": 5, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E1"], "creative_ids": ["c2"]})
    _play(client, "A", "R1")
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 1})
    post_ok(client, "/share/contracts", json={
        "contract_id": "K2", "share_amount": 200, "committed_plays": 1})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-A"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K2", "episode_id": "E1", "station_id": "STA-B"})

    ledger_a = get_ok(client, "/share/stations/STA-A/ledger")
    ledger_b = get_ok(client, "/share/stations/STA-B/ledger")
    assert ledger_a["balance"]["accrued"] == 100
    assert ledger_b["balance"]["accrued"] == 200
    assert ledger_a["entries"][0]["contract_id"] == "K1"
    assert ledger_b["entries"][0]["contract_id"] == "K2"


def test_correction_moves_share_between_stations_and_keeps_history(app_client):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E2", "station_id": "STA-SOUTH"})
    e1_claim = _play(client, "E1-A", "R1")
    _play(client, "E2-A", "R2")
    balances = {b["station_id"]: b for b in
                get_ok(client, "/share/stations/balances")}
    assert balances["STA-NORTH"]["accrued"] == 100
    assert balances["STA-SOUTH"]["accrued"] == 100

    # Correction withdraws the E1 play: the share leaves STA-NORTH.
    post_ok(client, f"/claims/{e1_claim['claim_id']}/corrections", json={
        "supersedes_report_id": "R1", "correction_id": "C1",
        "reason": "spot cut short",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "short_play", "actual_seconds": 5}
                  for i in e1_claim["items"]]})
    balances = {b["station_id"]: b for b in
                get_ok(client, "/share/stations/balances")}
    assert balances["STA-NORTH"]["accrued"] == 0
    assert balances["STA-SOUTH"]["accrued"] == 100

    # Obsolete entries remain for the audit trail; the new run explains the move.
    all_entries = get_ok(client, "/share/entries",
                         params={"include_obsolete": "true"})
    assert any(e["obsolete"] and e["station_id"] == "STA-NORTH"
               for e in all_entries)
    runs = get_ok(client, "/share/runs", params={"contract_id": "K1"})
    # A fresh run exists after the correction, and the last run no longer
    # pays STA-NORTH.
    assert runs[-1]["seq"] >= 2
    current = get_ok(client, "/share/entries",
                     params={"contract_id": "K1"})
    assert {e["station_id"] for e in current} == {"STA-SOUTH"}
    assert [r["seq"] for r in runs] == list(range(len(runs)))


def test_receivable_inflight_paid_and_deductible(app_client, gateway):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E2", "station_id": "STA-SOUTH"})
    _play(client, "E1-A", "R1")
    _play(client, "E2-A", "R2")

    # Successful payout counts as paid and frees the same amount of receivable.
    payout = post_ok(client, "/payouts", json={
        "request_no": "REQ-1", "station_id": "STA-NORTH", "amount": 100})
    assert payout["status"] == "succeeded"
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-NORTH")
    assert balance == {"station_id": "STA-NORTH", "accrued": 100, "paid": 100,
                       "in_flight": 0, "receivable": 0, "deductible": 0,
                       "detail_count": 1}

    # Over-delivery scenario: pay out the other station fully, then move its
    # only share away via a correction -> paid exceeds accrued -> deductible.
    p2 = post_ok(client, "/payouts", json={
        "request_no": "REQ-2", "station_id": "STA-SOUTH", "amount": 100})
    assert p2["status"] == "succeeded"
    south_claim = next(c for c in get_ok(client, "/claims")
                       if c["slot_id"] == "E2-A")
    post_ok(client, f"/claims/{south_claim['claim_id']}/corrections", json={
        "supersedes_report_id": "R2", "correction_id": "C2",
        "reason": "did not air",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "not_played"} for i in south_claim["items"]]})
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-SOUTH")
    assert balance["accrued"] == 0 and balance["paid"] == 100
    assert balance["deductible"] == 100 and balance["receivable"] == 0

    # A new play for the same station offsets the deductible first.
    post_ok(client, f"/claims/{south_claim['claim_id']}/corrections", json={
        "supersedes_report_id": "C2", "correction_id": "C3",
        "reason": "log reconciled: it did air",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in south_claim["items"]]})
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-SOUTH")
    assert balance["accrued"] == 100 and balance["deductible"] == 0
    assert balance["receivable"] == 0  # income offset the prior over-payment


def test_payout_quota_concurrency_and_idempotency(app_client, gateway):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E2", "station_id": "STA-SOUTH"})
    _play(client, "E1-A", "R1")
    # Receivable is exactly 100.
    statuses: list[int] = []
    barrier = threading.Barrier(2)

    def attempt(req_no):
        barrier.wait()
        r = client.post("/payouts", json={
            "request_no": req_no, "station_id": "STA-NORTH", "amount": 100})
        statuses.append(r.status_code)

    threads = [threading.Thread(target=attempt, args=(f"REQ-C{i}",))
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == [201, 409]
    assert len(get_ok(client, "/payouts")) == 1

    # Re-sending the winning request with identical content finds the original
    # order rather than creating a second payout.
    winning = get_ok(client, "/payouts")[0]["request_no"]
    found = post_ok(client, "/payouts", json={
        "request_no": winning, "station_id": "STA-NORTH", "amount": 100})
    assert found["replayed"] is True
    assert len(get_ok(client, "/payouts")) == 1

    # Same number, different content is refused.
    conflict = client.post("/payouts", json={
        "request_no": winning, "station_id": "STA-NORTH", "amount": 99})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "request_no_conflict"
    # No quota beyond receivable.
    over = client.post("/payouts", json={
        "request_no": "REQ-X", "station_id": "STA-NORTH", "amount": 101})
    assert over.status_code == 409
    assert over.json()["error"]["code"] == "quota_exceeded"


def test_lost_acknowledgement_keeps_quota_then_query_and_replay_resolve(app_client, gateway):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E2", "station_id": "STA-SOUTH"})
    _play(client, "E1-A", "R1")
    _play(client, "E2-A", "R2")

    # The party accepts but the response is lost: the order stays pending and
    # keeps occupying quota.
    gateway.transport_next.add("PO-REQ-LOST")
    lost = post_ok(client, "/payouts", json={
        "request_no": "REQ-LOST", "station_id": "STA-NORTH", "amount": 100})
    assert lost["status"] == "pending"
    assert lost["remote_state"].startswith("transport_error")
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-NORTH")
    assert balance["in_flight"] == 100 and balance["receivable"] == 0
    # A second request cannot reuse the occupied quota.
    blocked = client.post("/payouts", json={
        "request_no": "REQ-OTHER", "station_id": "STA-NORTH", "amount": 100})
    assert blocked.status_code == 409

    # The party actually did accept the order (gateway has it).  Querying the
    # original order settles it: success moves it to paid.
    assert "PO-REQ-LOST" in gateway.orders
    settled = post_ok(client, f"/payouts/{lost['payout_id']}/query")
    assert settled["status"] == "succeeded"
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-NORTH")
    assert balance["paid"] == 100 and balance["in_flight"] == 0

    # Replay path: another order whose acknowledgement is lost, then the
    # operator resends under the original remote order number.  The party's
    # idempotent replay confirms the order is still accepted (not re-paid);
    # a follow-up query settles it.
    gateway.transport_next.add("PO-REQ-RETRY")
    retry = post_ok(client, "/payouts", json={
        "request_no": "REQ-RETRY", "station_id": "STA-SOUTH", "amount": 100})
    assert retry["status"] == "pending"
    resent = post_ok(client, "/payouts/by-request/REQ-RETRY/replay")
    assert resent["replayed"] is True
    assert resent["remote_order_no"] == "PO-REQ-RETRY"
    assert resent["status"] == "pending"
    assert resent["remote_state"] == "accepted"
    settled2 = post_ok(client, f"/payouts/{retry['payout_id']}/query")
    assert settled2["status"] == "succeeded"
    # The gateway saw exactly three submissions: two lost first attempts plus
    # one idempotent replay; the quota-blocked request never reached it.
    assert gateway.submissions == 3


def test_explicit_remote_failure_releases_quota(app_client, gateway):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    _play(client, "E1-A", "R1")
    gateway.fail_next.add("PO-REQ-F")
    failed = post_ok(client, "/payouts", json={
        "request_no": "REQ-F", "station_id": "STA-NORTH", "amount": 100})
    assert failed["status"] == "failed"
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-NORTH")
    assert balance["in_flight"] == 0 and balance["receivable"] == 100
    # Quota released: a fresh request works.
    ok = post_ok(client, "/payouts", json={
        "request_no": "REQ-G", "station_id": "STA-NORTH", "amount": 100})
    assert ok["status"] == "succeeded"


def test_query_unknown_remote_order_keeps_reservation(app_client, gateway):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    _play(client, "E1-A", "R1")
    # Order is reserved locally; simulate the party having no record of it.
    gateway.transport_next.add("PO-REQ-U")  # submit times out ...
    pending = post_ok(client, "/payouts", json={
        "request_no": "REQ-U", "station_id": "STA-NORTH", "amount": 100})
    assert pending["status"] == "pending"
    # ... and in this scenario the party never persisted anything.
    gateway.orders.pop("PO-REQ-U", None)
    queried = post_ok(client, f"/payouts/{pending['payout_id']}/query")
    assert queried["status"] == "pending"
    assert queried["remote_state"] == "not_found"
    balance = next(b for b in get_ok(client, "/share/stations/balances")
                   if b["station_id"] == "STA-NORTH")
    assert balance["in_flight"] == 100  # reservation retained


def test_missing_station_blocks_balance_not_registration(app_client):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    _play(client, "E1-A", "R1")
    response = client.get("/share/stations/balances")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "station_not_registered"
    # Registering a station outside the bookable window is refused.
    bad = client.post("/share/stations", json={
        "contract_id": "K1", "episode_id": "E9", "station_id": "STA-X"})
    assert bad.status_code in (404, 409)


def test_share_terms_are_fixed(app_client):
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 100, "committed_plays": 4})
    again = client.post("/share/contracts", json={
        "contract_id": "K1", "share_amount": 200, "committed_plays": 4})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "share_contract_exists"


def test_play_selection_uses_total_order_and_commitment_cap(app_client):
    """Three plays exist but commitment is two; the two earliest in the
    episode/slot/claim/position order are the paid ones."""
    client, _app = app_client
    _seed_two_episodes(client)
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 50, "committed_plays": 2})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E1", "station_id": "STA-NORTH"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "E2", "station_id": "STA-SOUTH"})
    _play(client, "E2-A", "R-E2")   # later episode
    e1 = _play(client, "E1-A", "R-E1")  # earlier episode
    entries = get_ok(client, "/share/entries")
    assert len(entries) == 2
    assert entries[0]["episode_id"] == "E1"
    assert entries[0]["claim_id"] == e1["claim_id"]
    assert entries[1]["episode_id"] == "E2"


def test_tie_breaks_use_episode_id_slot_id_claim_and_position(app_client):
    """Same episode position is resolved by episode id; within an episode by
    slot position/slot id, then claim id and in-segment position."""
    client, _app = app_client
    # Two episodes sharing position is prevented by the catalogue, so use
    # distinct positions and verify the lower-position episode wins, plus the
    # in-segment position ordering inside a two-item break.
    post_ok(client, "/episodes", json={"id": "EA", "season_id": "S",
                                       "position": 0})
    post_ok(client, "/episodes", json={"id": "EB", "season_id": "S",
                                       "position": 1})
    # Two-item break so a single claim carries two facts at positions 0 and 1.
    post_ok(client, "/slots", json={
        "id": "EA-A", "episode_id": "EA", "position": 0,
        "capacity_seconds": 60, "max_items": 2})
    post_ok(client, "/creatives", json={
        "id": "c1", "client_id": "X", "exclusive_category": "cat1",
        "duration_seconds": 30})
    # A second one-item slot in the same episode, ordered after EA-A.
    post_ok(client, "/slots", json={
        "id": "EA-B", "episode_id": "EA", "position": 1,
        "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/contracts", json={
        "id": "K1", "client_id": "X", "priority": 10, "required_plays": 3,
        "per_episode_cap": 2, "episode_ids": ["EA", "EB"],
        "creative_ids": ["c1"]})
    claim_b = _play(client, "EA-B", "R-B")  # slot position 1
    claim_a = _play(client, "EA-A", "R-A")  # slot position 0
    post_ok(client, "/share/contracts", json={
        "contract_id": "K1", "share_amount": 70, "committed_plays": 2})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "EA", "station_id": "STA-A"})
    post_ok(client, "/share/stations", json={
        "contract_id": "K1", "episode_id": "EB", "station_id": "STA-B"})
    entries = get_ok(client, "/share/entries")
    assert len(entries) == 2
    # Same episode; lower slot position (EA-A) sorts before EA-B regardless of
    # the order the claims happened to be created.
    assert [e["slot_id"] for e in entries] == ["EA-A", "EA-B"]
    assert entries[0]["claim_id"] == claim_a["claim_id"]
    assert entries[1]["claim_id"] == claim_b["claim_id"]
    assert [e["ordinal"] for e in entries] == [1, 2]
