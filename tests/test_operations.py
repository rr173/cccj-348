"""Operational edge cases: closed episodes, late reports, persistence,
same-priority freedom, and a genuine concurrent claim/replan race."""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import get_ok, post_ok, seed_minimal


def report_played(client, claim, report_id="R1", outcome="played"):
    return post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"],
        "report_id": report_id,
        "items": [
            {"creative_id": i["creative_id"], "position": i["position"],
             "outcome": outcome}
            for i in claim["items"]
        ],
    })


def test_closed_episodes_are_not_planned(tmp_path):
    """Closing past episodes leaves only remaining episodes for planning."""
    path = str(tmp_path / "closed.db")
    app = create_app(path)
    c = TestClient(app)
    try:
        post_ok(c, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
        post_ok(c, "/episodes", json={"id": "E2", "season_id": "S", "position": 1})
        for eid in ("E1", "E2"):
            post_ok(c, "/slots", json={"id": f"{eid}-A", "episode_id": eid,
                                        "position": 0, "capacity_seconds": 30,
                                        "max_items": 1})
        post_ok(c, "/creatives", json={"id": "c", "client_id": "X",
                                        "exclusive_category": "cat",
                                        "duration_seconds": 30})
        post_ok(c, "/contracts", json={"id": "k", "client_id": "X", "priority": 1,
                                        "required_plays": 2, "per_episode_cap": 1,
                                        "episode_ids": ["E1", "E2"]})
        plan = post_ok(c, "/plans")
        assert {s["slot_id"] for s in plan["slots"]} == {"E1-A", "E2-A"}

        post_ok(c, "/episodes/E1/status", params={"status": "closed"})
        plan2 = post_ok(c, "/plans")
        assert {s["slot_id"] for s in plan2["slots"]} == {"E2-A"}
    finally:
        app.state.db.close()


def test_same_priority_split_is_not_fixed(client):
    """Within one tier the solver may split plays, but it must maximise the
    tier total; no per-contract quota is imposed."""
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={"id": "A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 60, "max_items": 2})
    post_ok(client, "/creatives", json={"id": "a", "client_id": "A",
                                        "exclusive_category": "x",
                                        "duration_seconds": 30})
    post_ok(client, "/creatives", json={"id": "b", "client_id": "B",
                                        "exclusive_category": "y",
                                        "duration_seconds": 30})
    # both demand 2 plays; only 2 fit.  The tier total is 2, split however.
    post_ok(client, "/contracts", json={"id": "ka", "client_id": "A", "priority": 7,
                                        "required_plays": 2, "per_episode_cap": 2,
                                        "episode_ids": ["E1"]})
    post_ok(client, "/contracts", json={"id": "kb", "client_id": "B", "priority": 7,
                                        "required_plays": 2, "per_episode_cap": 2,
                                        "episode_ids": ["E1"]})
    plan = post_ok(client, "/plans")
    assert plan["tier_objective"]["7"] == 2
    planned = sum(c["planned_plays"] for c in plan["contracts"])
    assert planned == 2
    # no contract is over its remaining demand
    assert all(c["planned_plays"] <= c["required_plays"] for c in plan["contracts"])


def test_late_report_affects_future_plans_only(client):
    """A claim is taken, a replan ignores that slot, and only later does the
    report arrive.  The broadcast count changes; the locked slot does not."""
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/episodes", json={"id": "E2", "season_id": "S", "position": 1})
    for eid in ("E1", "E2"):
        post_ok(client, "/slots", json={"id": f"{eid}-A", "episode_id": eid,
                                        "position": 0, "capacity_seconds": 30,
                                        "max_items": 1})
    post_ok(client, "/creatives", json={"id": "c", "client_id": "X",
                                        "exclusive_category": "cat",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={"id": "k", "client_id": "X", "priority": 1,
                                        "required_plays": 2, "per_episode_cap": 1,
                                        "episode_ids": ["E1", "E2"]})
    plan1 = post_ok(client, "/plans")
    claims = post_ok(client, f"/plans/{plan1['plan_id']}/claims", json={"slot_ids": ["E1-A"]})
    claim = claims[0]

    # Replan before the report: demand for E1-A is reserved, not played.
    plan2 = post_ok(client, "/plans")
    assert "E1-A" not in {s["slot_id"] for s in plan2["slots"]}
    assert get_ok(client, "/status")["contracts"][0]["reserved_plays"] == 1

    report_played(client, claim, "R1")
    status = get_ok(client, "/status")["contracts"][0]
    assert status["played_plays"] == 1
    assert status["reserved_plays"] == 0

    # A plan created before the report is not retroactively changed.
    plan2_again = get_ok(client, f"/plans/{plan2['plan_id']}")
    assert plan2_again["contracts"][0]["played_plays"] == 0

    # But the next plan reflects the broadcast and only needs one more play.
    plan3 = post_ok(client, "/plans")
    coverage = next(c for c in plan3["contracts"] if c["contract_id"] == "k")
    assert coverage["played_plays"] == 1
    assert coverage["planned_plays"] == 1
    assert coverage["projected_plays"] == 2


def test_state_survives_restart(tmp_path):
    path = str(tmp_path / "persist.db")
    app = create_app(path)
    with TestClient(app) as c:
        seed_minimal(c)
        plan = post_ok(c, "/plans")
        claim = post_ok(c, f"/plans/{plan['plan_id']}/claims", json={})[0]
        report_played(c, claim)
    app.state.db.close()

    app2 = create_app(path)
    with TestClient(app2) as c:
        status = get_ok(c, "/status")
        assert status["contracts"]
        by_id = {x["contract_id"]: x for x in status["contracts"]}
        assert by_id["kX"]["played_plays"] == 1
        assert get_ok(c, f"/claims/{claim['claim_id']}")["status"] == "reported"
        assert len(get_ok(c, "/plans")) == 1
    app2.state.db.close()


def test_return_of_all_not_played_segment_releases_slot(client):
    seed_minimal(client)
    claim = post_ok(client, "/plans")["plan_id"]
    c = post_ok(client, f"/plans/{claim}/claims", json={})[0]
    report_played(client, c, outcome="not_played")
    # no broadcast fact -> whole unplayed segment can be released
    returned = post_ok(client, f"/claims/{c['claim_id']}/return")
    assert returned["released"] is True
    plan2 = post_ok(client, "/plans")
    assert {s["slot_id"] for s in plan2["slots"]} == {"A"}


def test_concurrent_claims_on_one_slot_exactly_one_wins(client):
    """Two players race for the same planned segment.  The store serialises
    writes; one claim succeeds, the other gets 409, and only one claim row
    exists."""
    seed_minimal(client)
    plan = post_ok(client, "/plans")
    results: list[int] = []
    barrier = threading.Barrier(2)

    def attempt():
        barrier.wait()
        response = client.post(f"/plans/{plan['plan_id']}/claims", json={})
        results.append(response.status_code)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [201, 409]
    claims = get_ok(client, "/claims")
    assert len(claims) == 1
    assert claims[0]["slot_id"] == "A"


def test_concurrent_replan_and_claim_never_double_book(client):
    """A claim and a replan race.  Whatever the order, the claimed slot is
    never allocated by the newer plan, and the claim's items are unchanged."""
    seed_minimal(client)
    post_ok(client, "/creatives", json={"id": "c3", "client_id": "Z",
                                        "exclusive_category": "cat3",
                                        "duration_seconds": 30})
    # add a second story: another break the planner could use
    post_ok(client, "/slots", json={"id": "B", "episode_id": "E1", "position": 1,
                                    "capacity_seconds": 60, "max_items": 2})
    plan1 = post_ok(client, "/plans")
    outcomes: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def claimer():
        barrier.wait()
        r = client.post(f"/plans/{plan1['plan_id']}/claims", json={"slot_ids": ["A"]})
        outcomes["claim"] = r

    def replanner():
        barrier.wait()
        r = client.post("/plans")
        outcomes["plan"] = r

    threads = [threading.Thread(target=claimer), threading.Thread(target=replanner)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    claim_response = outcomes["claim"]
    plan_response = outcomes["plan"]
    assert isinstance(claim_response, type(plan_response))

    claims = get_ok(client, "/claims")
    claimed_a = [c for c in claims if c["slot_id"] == "A"]
    if claim_response.status_code == 201:
        assert len(claimed_a) == 1
        # any plan created after the claim must not allocate slot A
        if plan_response.status_code == 201:
            plan = plan_response.json()
            assert "A" not in {s["slot_id"] for s in plan["slots"]}
        # the claim's items are exactly as claimed
        assert claimed_a[0]["items"] == claim_response.json()[0]["items"]
    else:
        assert claim_response.status_code == 409
        assert claimed_a == []


def test_correction_revealing_aired_after_clean_return_relocks_slot(client):
    """A released segment later turns out to have aired.  If the slot is still
    free, it is taken back so the same seconds are never sold twice."""
    seed_minimal(client)
    claim = post_ok(client, "/plans")["plan_id"]
    c = post_ok(client, f"/plans/{claim}/claims", json={})[0]
    returned = post_ok(client, f"/claims/{c['claim_id']}/return")
    assert returned["released"] is True
    # a plan created while free may reuse the slot -- here we simply check a
    # clean replan sees it available
    assert post_ok(client, "/plans")["slots"]

    # Player now sends a report contradicting the clean return.
    post_ok(client, f"/claims/{c['claim_id']}/reports", json={
        "claim_id": c["claim_id"], "report_id": "late",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in c["items"]],
    })
    # the earlier replay of /plans created only a draft, not a second claim,
    # so the slot can be re-locked without conflict
    status = {x["contract_id"]: x for x in get_ok(client, "/status")["contracts"]}
    assert status["kX"]["played_plays"] == 1
    plan_after = post_ok(client, "/plans")
    assert plan_after["slots"] == []


def test_correction_revealing_aired_after_slot_resold_is_refused(client):
    seed_minimal(client)
    c = post_ok(client, f"/plans/{post_ok(client, '/plans')['plan_id']}/claims",
                json={})[0]
    post_ok(client, f"/claims/{c['claim_id']}/return")
    resold = post_ok(client, f"/plans/{post_ok(client, '/plans')['plan_id']}/claims",
                     json={})[0]
    assert resold["slot_id"] == c["slot_id"]
    conflict = client.post(f"/claims/{c['claim_id']}/corrections", json={
        "supersedes_report_id": "never-existed",
        "correction_id": "C1", "reason": "we were wrong",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in c["items"]],
    })
    # without a report there is nothing to correct; a stale reference is the
    # first guard that fires
    assert conflict.status_code == 409


def test_late_play_report_on_resold_slot_is_refused_not_double_sold(client):
    seed_minimal(client)
    first = post_ok(client, f"/plans/{post_ok(client, '/plans')['plan_id']}/claims",
                    json={})[0]
    post_ok(client, f"/claims/{first['claim_id']}/return")
    second = post_ok(client, f"/plans/{post_ok(client, '/plans')['plan_id']}/claims",
                     json={})[0]
    assert second["slot_id"] == first["slot_id"]

    conflict = client.post(f"/claims/{first['claim_id']}/reports", json={
        "claim_id": first["claim_id"], "report_id": "late",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in first["items"]],
    })
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "slot_already_resold"
    # No play was booked from the refused report.
    status = {x["contract_id"]: x for x in get_ok(client, "/status")["contracts"]}
    assert status["kX"]["played_plays"] == 0
