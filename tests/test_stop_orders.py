"""Stop / withdrawal orders ("撤播单") - HTTP behaviour tests.

Shared fixtures: a fresh service per test (``client``) and helpers defined here.
"""

from __future__ import annotations

from tests.conftest import get_ok, post_ok


def stop_order(client, request_no, creative_id, episode_ids):
    return client.post("/stop-orders", json={
        "request_no": request_no,
        "creative_id": creative_id,
        "episode_ids": episode_ids,
    })


def status_by_contract(client):
    return {c["contract_id"]: c for c in get_ok(client, "/status")["contracts"]}


def seed_two_breaks(client):
    """One episode with a mixed 2-item break and a second single-item break.

    ``H`` (client H, autos) and ``L`` (client L, travel) share break A.
    ``L2`` is a second compliant creative of client L, *different category*
    (news) so it may legally follow L into a later break.
    """
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/episodes", json={"id": "E2", "season_id": "S", "position": 1})
    post_ok(client, "/episodes", json={"id": "E3", "season_id": "S", "position": 2})
    post_ok(client, "/slots", json={"id": "E1-A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 60, "max_items": 2})
    post_ok(client, "/slots", json={"id": "E2-A", "episode_id": "E2", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1})
    # Spare capacity in a later issue: where the recalled play can land.
    post_ok(client, "/slots", json={"id": "E3-A", "episode_id": "E3", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/creatives", json={"id": "H1", "client_id": "H",
                                        "exclusive_category": "autos",
                                        "duration_seconds": 30})
    post_ok(client, "/creatives", json={"id": "L1", "client_id": "L",
                                        "exclusive_category": "travel",
                                        "duration_seconds": 30})
    post_ok(client, "/creatives", json={"id": "L2", "client_id": "L",
                                        "exclusive_category": "news",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={
        "id": "KH", "client_id": "H", "priority": 100, "required_plays": 2,
        "per_episode_cap": 1, "episode_ids": ["E1", "E2"], "creative_ids": ["H1"],
    })
    post_ok(client, "/contracts", json={
        "id": "KL", "client_id": "L", "priority": 10, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E1", "E2", "E3"],
        "creative_ids": ["L1", "L2"],
    })


def test_stop_order_is_idempotent_and_content_is_immutable(client):
    seed_two_breaks(client)
    first = stop_order(client, "SO-1", "L1", ["E1", "E2"])
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["stop_order_id"] == 1 and body["replayed"] is False
    assert body["episode_ids"] == ["E1", "E2"]

    again = stop_order(client, "SO-1", "L1", ["E2", "E1"])  # same content
    assert again.status_code == 201
    assert again.json()["stop_order_id"] == 1
    assert again.json()["replayed"] is True

    conflict = stop_order(client, "SO-1", "L1", ["E1"])     # changed issues
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "stop_order_conflict"

    conflict2 = stop_order(client, "SO-1", "L2", ["E1", "E2"])
    assert conflict2.status_code == 409
    assert conflict2.json()["error"]["code"] == "stop_order_conflict"

    unknown = stop_order(client, "SO-2", "nope", ["E1"])
    assert unknown.status_code == 404


def test_claim_is_refused_when_any_segment_still_contains_withdrawn(client):
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    # The plan is built *before* the order so it still carries L1; only the
    # claim of the old, now-withdrawn material is what must be refused.
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    all_slots = [s["slot_id"] for s in plan["slots"]]
    assert len(all_slots) >= 2
    refused = client.post(f"/plans/{plan['plan_id']}/claims",
                          json={"slot_ids": all_slots})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "slot_withdrawn"
    assert "slots" in refused.json()["error"]["detail"]
    # The batch is all-or-nothing: not one claim was written.
    assert get_ok(client, "/claims") == []

    # Claiming the single segment that holds no withdrawn item still works.
    safe = next(s["slot_id"] for s in plan["slots"]
                if not any(i["creative_id"] == "L1" for i in s["items"]))
    ok = post_ok(client, f"/plans/{plan['plan_id']}/claims",
                 json={"slot_ids": [safe]})
    assert ok[0]["slot_id"] == safe


def test_confirmation_releases_occupancy_demand_and_replans(client):
    """The full story: mixed segment, one position stopped, the other aired."""
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    claims = post_ok(client, f"/plans/{plan['plan_id']}/claims", json={})
    mixed = next(c for c in claims
                 if {i["creative_id"] for i in c["items"]} >= {"H1", "L1"})
    h_pos = next(i["position"] for i in mixed["items"] if i["creative_id"] == "H1")
    l_pos = next(i["position"] for i in mixed["items"] if i["creative_id"] == "L1")

    # L1 is withdrawn from E1 *after* the segment was claimed.
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    # Before release: L1's pending occupancy is still reserved.
    assert status_by_contract(client)["KL"]["reserved_plays"] == 1
    pending = get_ok(client, "/stop-orders/pending-positions")
    assert any(p["claim_id"] == mixed["claim_id"]
               and p["claim_item_position"] == l_pos for p in pending)

    # The player confirms the L1 position: never aired, off the playlist.
    confirmed = post_ok(
        client, "/stop-orders/1/confirmations",
        json={"claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
              "positions": [l_pos]},
    )
    assert confirmed["released_occupancy"] == 1
    st = status_by_contract(client)
    # L1's demand is no longer reserved: it may now be made up elsewhere.
    assert st["KL"]["reserved_plays"] == 0
    # H1 is untouched and still reserved; the break itself stays locked.
    assert st["KH"]["reserved_plays"] == 2
    positions = get_ok(client, "/stop-orders/1/positions")
    assert len(positions) == 1
    assert positions[0]["state"] == "confirmed"

    # The other position still reports as played, in the same break.
    post_ok(client, f"/claims/{mixed['claim_id']}/reports", json={
        "claim_id": mixed["claim_id"], "report_id": "R-1",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played" if i["position"] == h_pos else "not_played"}
                  for i in mixed["items"]],
    })
    st = status_by_contract(client)
    assert st["KH"]["played_plays"] == 1
    assert st["KL"]["played_plays"] == 0  # a stop produces no play

    # Recall places KL's freed play via ordinary planning, on the *other*
    # compliant creative L2, in a different issue.
    recall = post_ok(client, "/stop-orders/1/recall")
    assert recall["recalled"][0]["outcome"] == "planned"
    placed = recall["recalled"][0]
    assert placed["creative_id"] == "L2"  # L1 is withdrawn from E1
    status = get_ok(client, f"/plans/{recall['plan_id']}")
    items = [i for s in status["slots"] for i in s["items"]
             if i["contract_id"] == "KL"]
    assert items and items[0]["creative_id"] == "L2"
    # No plan placement ever puts L1 into the withdrawn issue again.
    assert not any(i["creative_id"] == "L1"
                   for s in status["slots"] if s["episode_id"] == "E1"
                   for i in s["items"])


def test_confirm_idempotent_and_multiple_orders_release_once(client):
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    mixed = next(c for c in post_ok(client, f"/plans/{plan['plan_id']}/claims",
                                    json={})
                 if any(i["creative_id"] == "L1" for i in c["items"]))
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-2", "creative_id": "L1", "episode_ids": ["E1"],
    })
    first = post_ok(client, "/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    assert first["released_occupancy"] == 1

    # Same confirmation resent: no second release.
    again = post_ok(client, "/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    assert again["released_occupancy"] == 0
    assert again["already_confirmed"] == [l_pos]

    # A second order hitting the same position is a duplicate, not a new
    # release and not an error.
    other = post_ok(client, "/stop-orders/2/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-2",
        "positions": [l_pos],
    })
    assert other["released_occupancy"] == 0
    assert status_by_contract(client)["KL"]["reserved_plays"] == 0


def test_stop_after_broadcast_report_keeps_report_truth(client):
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    mixed = next(c for c in post_ok(client, f"/plans/{plan['plan_id']}/claims",
                                    json={})
                 if any(i["creative_id"] == "L1" for i in c["items"]))
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    # Player saw it air before the order was delivered.
    post_ok(client, f"/claims/{mixed['claim_id']}/reports", json={
        "claim_id": mixed["claim_id"], "report_id": "R-1",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played" if i["position"] == l_pos else "not_played"}
                  for i in mixed["items"]],
    })
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    refused = client.post("/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "position_already_reported"
    assert status_by_contract(client)["KL"]["played_plays"] == 1

    # The report is authoritative in the position view too.
    positions = get_ok(client, "/stop-orders/1/positions")
    assert positions[0]["state"] == "aired"
    assert positions[0]["outcome"] == "played"


def test_late_report_after_stop_confirmation_is_pinned_to_not_played(client):
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    mixed = next(c for c in post_ok(client, f"/plans/{plan['plan_id']}/claims",
                                    json={})
                 if any(i["creative_id"] == "L1" for i in c["items"]))
    h_pos = next(i["position"] for i in mixed["items"] if i["creative_id"] == "H1")
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    post_ok(client, "/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    # The player now sends a whole-segment report.  The stopped position can
    # only be recorded as not_played; the other position is processed alone.
    result = post_ok(client, f"/claims/{mixed['claim_id']}/reports", json={
        "claim_id": mixed["claim_id"], "report_id": "R-1",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"}
                  for i in mixed["items"]],
    })
    facts = {f["position"]: f for f in result["facts"]}
    assert facts[h_pos]["counts"] == 1
    assert facts[l_pos]["counts"] == 0
    assert facts[l_pos]["outcome"] == "not_played"
    st = status_by_contract(client)
    assert st["KH"]["played_plays"] == 1
    assert st["KL"]["played_plays"] == 0
    # The confirmation itself produced no play and no share: the only KL fact
    # is the pinned not_played record.
    kl_facts = get_ok(client, "/facts", params={"contract_id": "KL"})
    assert [f["outcome"] for f in kl_facts] == ["not_played"]
    assert all(f["counts"] is False for f in kl_facts)


def test_recall_keeps_priorities_and_other_positions_untouched(client):
    """Mixed segment: one stopped, the other keeps its claim and order."""
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    claims = post_ok(client, f"/plans/{plan['plan_id']}/claims", json={})
    mixed = next(c for c in claims
                 if {i["creative_id"] for i in c["items"]} >= {"H1", "L1"})
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    before_items = list(mixed["items"])
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    post_ok(client, "/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    recall = post_ok(client, "/stop-orders/1/recall")
    assert recall["recalled"][0]["outcome"] == "planned"

    after = get_ok(client, f"/claims/{mixed['claim_id']}")
    # The claim keeps its identity, order and the other position.
    assert after["claim_id"] == mixed["claim_id"]
    assert after["items"] == before_items
    # The break it holds cannot be claimed again.
    assert after["slot_id"] == mixed["slot_id"]
    holding = next(c for c in get_ok(client, "/claims")
                   if c["claim_id"] != mixed["claim_id"])
    assert holding["slot_id"] != mixed["slot_id"]


def test_restart_keeps_orders_confirmations_and_pending_positions(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    path = str(tmp_path / "stop.db")
    app = create_app(path)
    with TestClient(app) as c:
        seed_two_breaks(c)
        plan = post_ok(c, "/plans")
        mixed = next(cl for cl in post_ok(c, f"/plans/{plan['plan_id']}/claims",
                                          json={})
                     if any(i["creative_id"] == "L1" for i in cl["items"]))
        post_ok(c, "/stop-orders", json={
            "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
        })
    app.state.db.close()

    app2 = create_app(path)
    with TestClient(app2) as c:
        # The original order and its still-unreported position survive.
        order = get_ok(c, "/stop-orders/1")
        assert order["request_no"] == "SO-1" and order["status"] == "accepted"
        pending = get_ok(c, "/stop-orders/pending-positions")
        assert any(p["claim_id"] == mixed["claim_id"] for p in pending)
        l_pos = next(i["position"] for i in mixed["items"]
                     if i["creative_id"] == "L1")
        post_ok(c, "/stop-orders/1/confirmations", json={
            "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
            "positions": [l_pos],
        })
        recall = post_ok(c, "/stop-orders/1/recall")
        assert recall["recalled"][0]["outcome"] == "planned"
    app2.state.db.close()


def test_concurrent_confirmation_and_report_follow_the_winner(client):
    """A confirmation and a whole-segment report race.

    Reports are validated and written under the same serialised transaction
    as confirmations, so exactly one order wins: either the report is first
    and the confirmation is refused with ``position_already_reported``, or
    the confirmation is first and the report pins that position to
    ``not_played``.  Both outcomes are internally consistent.
    """
    import threading

    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    mixed = next(c for c in post_ok(client, f"/plans/{plan['plan_id']}/claims",
                                    json={})
                 if any(i["creative_id"] == "L1" for i in c["items"]))
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    outcomes: dict[str, int] = {}
    barrier = threading.Barrier(2)

    def reporter():
        barrier.wait()
        r = client.post(f"/claims/{mixed['claim_id']}/reports", json={
            "claim_id": mixed["claim_id"], "report_id": "R-RACE",
            "items": [{"creative_id": i["creative_id"],
                       "position": i["position"], "outcome": "played"}
                      for i in mixed["items"]],
        })
        outcomes["report"] = r.status_code

    def confirmer():
        barrier.wait()
        r = client.post("/stop-orders/1/confirmations", json={
            "claim_id": mixed["claim_id"], "confirmation_id": "PC-RACE",
            "positions": [l_pos],
        })
        outcomes["confirm"] = r.status_code

    threads = [threading.Thread(target=reporter),
               threading.Thread(target=confirmer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    facts = get_ok(client, "/facts", params={"claim_id": mixed["claim_id"]})
    by_pos = {f["position"]: f for f in facts}
    if outcomes["confirm"] == 201:
        # The confirmation got in first: the whole-segment report is still
        # accepted but may only record the stopped position as not played.
        assert outcomes["report"] == 201
        assert by_pos[l_pos]["outcome"] == "not_played"
    else:
        # The report got in first: the confirmation was refused and the
        # broadcast fact stays a full play.
        assert outcomes["confirm"] == 409
        assert outcomes["report"] == 201
        assert by_pos[l_pos]["outcome"] == "played"
    st = status_by_contract(client)
    assert st["KH"]["played_plays"] == 1
    # The stop itself never creates a KL play: KL counts only if the
    # player's report won the race and reported it as played.
    expected_kl = 1 if by_pos[l_pos]["outcome"] == "played" else 0
    assert st["KL"]["played_plays"] == expected_kl


def test_confirmation_does_not_unlock_the_break_itself(client):
    """A single stop confirmation releases demand, never the ad break."""
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    mixed = next(c for c in post_ok(client, f"/plans/{plan['plan_id']}/claims",
                                    json={})
                 if {i["creative_id"] for i in c["items"]} >= {"H1", "L1"})
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    post_ok(client, "/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    # The claim is still live and holds its slot: no replan may sell the
    # segment's seconds to anyone else.
    live = [c for c in get_ok(client, "/claims")
            if c["slot_id"] == mixed["slot_id"]]
    assert len(live) == 1 and live[0]["claim_id"] == mixed["claim_id"]
    replan = post_ok(client, "/plans")
    assert mixed["slot_id"] not in {s["slot_id"] for s in replan["slots"]}
    # The whole segment was never broadcast, so a whole-segment return still
    # follows the existing rule and releases the slot.  The confirmation
    # alone was what did *not* unlock it (checked above).
    returned = post_ok(client, f"/claims/{mixed['claim_id']}/return")
    assert returned["released"] is True
    assert status_by_contract(client)["KL"]["reserved_plays"] == 0
    # Positions the player never confirmed are no longer awaiting anything.
    pending = get_ok(client, "/stop-orders/pending-positions")
    assert pending == []


def test_correction_after_stop_confirmation_stays_not_played(client):
    seed_two_breaks(client)
    plan = post_ok(client, "/plans")
    mixed = next(c for c in post_ok(client, f"/plans/{plan['plan_id']}/claims",
                                    json={})
                 if {i["creative_id"] for i in c["items"]} >= {"H1", "L1"})
    h_pos = next(i["position"] for i in mixed["items"] if i["creative_id"] == "H1")
    l_pos = next(i["position"] for i in mixed["items"]
                 if i["creative_id"] == "L1")
    post_ok(client, "/stop-orders", json={
        "request_no": "SO-1", "creative_id": "L1", "episode_ids": ["E1"],
    })
    post_ok(client, "/stop-orders/1/confirmations", json={
        "claim_id": mixed["claim_id"], "confirmation_id": "PC-1",
        "positions": [l_pos],
    })
    post_ok(client, f"/claims/{mixed['claim_id']}/reports", json={
        "claim_id": mixed["claim_id"], "report_id": "R-1",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "not_played"} for i in mixed["items"]],
    })
    # A correction may still add the other position's real play, but the
    # confirmed position can never be turned into one.
    post_ok(client, f"/claims/{mixed['claim_id']}/corrections", json={
        "supersedes_report_id": "R-1", "correction_id": "C-1",
        "reason": "master control log",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played" if i["position"] == h_pos else "played"}
                  for i in mixed["items"]],
    })
    facts = {f["position"]: f
             for f in get_ok(client, "/facts",
                             params={"claim_id": mixed["claim_id"]})}
    assert facts[h_pos]["counts"] is True
    assert facts[l_pos]["counts"] is False
    assert facts[l_pos]["outcome"] == "not_played"
    assert status_by_contract(client)["KL"]["played_plays"] == 0
