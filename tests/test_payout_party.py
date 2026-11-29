"""Tests for the separate simulated payout party service."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.payout_party import create_app


@pytest.fixture()
def party(tmp_path):
    app = create_app(str(tmp_path / "party.db"))
    with TestClient(app) as client:
        yield client
    app.state.db.close()


def test_order_is_accepted_once_and_idempotent_on_replay(party):
    body = {"order_no": "O1", "station_id": "STA", "amount": 100}
    first = party.post("/orders", json=body)
    assert first.status_code == 201
    assert first.json()["status"] == "accepted"
    assert first.json()["replayed"] is False

    # Same number, same content: no second payment, replayed flag.
    second = party.post("/orders", json=body)
    assert second.status_code == 201
    assert second.json()["replayed"] is True
    assert second.json()["status"] == "accepted"

    # Same number, different content: refused.
    conflict = party.post("/orders", json={**body, "amount": 200})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "order_no_conflict"


def test_query_settles_an_accepted_order(party):
    party.post("/orders", json={"order_no": "O2", "station_id": "S",
                                "amount": 50})
    response = party.get("/orders/O2")
    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    # Settled state is stable on repeat queries.
    again = party.get("/orders/O2")
    assert again.json()["status"] == "succeeded"


def test_forced_failure_and_unknown_number(party):
    failed = party.post("/orders", json={
        "order_no": "O3", "station_id": "S", "amount": 10,
        "simulate": "fail"})
    assert failed.json()["status"] == "failed"
    assert party.get("/orders/O3").json()["status"] == "failed"

    missing = party.get("/orders/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "order_not_found"


def test_pending_order_stays_accepted(party):
    party.post("/orders", json={
        "order_no": "O4", "station_id": "S", "amount": 10,
        "simulate": "pending"})
    # Querying does not settle a deliberately-pending order.
    assert party.get("/orders/O4").json()["status"] == "accepted"


def test_settle_hook_decides_a_held_open_order_once(party):
    party.post("/orders", json={
        "order_no": "O6", "station_id": "S", "amount": 10,
        "simulate": "pending"})
    decided = party.post("/orders/O6/settle?simulate=succeed")
    assert decided.json()["status"] == "succeeded"
    # A second settle cannot move or re-pay a decided order.
    again = party.post("/orders/O6/settle?simulate=fail")
    assert again.json()["status"] == "succeeded"
    assert party.get("/orders/O6").json()["status"] == "succeeded"
    # An unknown number cannot be settled.
    assert party.post("/orders/nope/settle").status_code == 404


def test_persistence_across_restart(tmp_path):
    path = str(tmp_path / "p.db")
    app = create_app(path)
    with TestClient(app) as c:
        c.post("/orders", json={"order_no": "O9", "station_id": "S",
                                "amount": 7})
    app.state.db.close()

    app2 = create_app(path)
    with TestClient(app2) as c:
        assert c.get("/orders/O9").json()["order_no"] == "O9"
        # Replaying after restart is still idempotent.
        replay = c.post("/orders", json={"order_no": "O9",
                                         "station_id": "S", "amount": 7})
        assert replay.json()["replayed"] is True
    app2.state.db.close()


def test_event_trail_records_every_call(party):
    body = {"order_no": "O5", "station_id": "S", "amount": 1}
    party.post("/orders", json=body)
    party.post("/orders", json=body)  # replay
    party.get("/orders/O5")
    events = party.get("/orders/O5/events").json()
    kinds = [e["kind"] for e in events]
    assert kinds == ["accept", "replay", "settle", "query"]
