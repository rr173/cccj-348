"""HTTP-level behaviour tests: settlement by actual broadcast, locking,
corrections, idempotency, replan competition and honest gaps."""

from __future__ import annotations

from tests.conftest import get_ok, post_ok, seed_minimal


def report_items(claim, outcome="played", **overrides):
    items = []
    for item in claim["items"]:
        entry = {
            "creative_id": item["creative_id"],
            "position": item["position"],
            "outcome": outcome,
        }
        entry.update(overrides.get(item["position"], {}))
        items.append(entry)
    return items


def claim_all(client, plan_id):
    return post_ok(client, f"/plans/{plan_id}/claims", json={})


def status_by_contract(client):
    response = client.get("/status")
    assert response.status_code == 200, response.text
    return {c["contract_id"]: c for c in response.json()["contracts"]}


# ---------------------------------------------------------------------------
# Catalogue guards
# ---------------------------------------------------------------------------


def test_catalogue_limits_and_validation(client):
    for i in range(6):
        post_ok(client, "/episodes", json={"id": f"E{i}", "season_id": "S", "position": i})
    assert client.post("/episodes", json={"id": "E6", "season_id": "S", "position": 6}).status_code == 409

    for i in range(3):
        post_ok(client, "/slots", json={"id": f"E0-{i}", "episode_id": "E0", "position": i,
                                        "capacity_seconds": 30, "max_items": 1})
    extra_slot = client.post("/slots", json={"id": "E0-3", "episode_id": "E0", "position": 3,
                                             "capacity_seconds": 30, "max_items": 1})
    assert extra_slot.status_code == 409 and extra_slot.json()["error"]["code"] == "slot_limit"

    post_ok(client, "/creatives", json={"id": "c", "client_id": "X",
                                        "exclusive_category": "cat", "duration_seconds": 15})
    mismatch = client.post("/contracts", json={
        "id": "bad", "client_id": "Y", "priority": 1, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E0"], "creative_ids": ["c"],
    })
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "creative_client_mismatch"

    for i in range(10):
        post_ok(client, "/contracts", json={
            "id": f"k{i}", "client_id": "X", "priority": i, "required_plays": 1,
            "per_episode_cap": 1, "episode_ids": ["E0"], "creative_ids": ["c"],
        })
    over = client.post("/contracts", json={
        "id": "k10", "client_id": "X", "priority": 5, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E0"], "creative_ids": ["c"],
    })
    assert over.status_code == 409 and over.json()["error"]["code"] == "contract_limit"


def test_unknown_ids_rejected(client):
    assert client.post("/slots", json={"id": "s", "episode_id": "nope", "position": 0,
                                       "capacity_seconds": 10, "max_items": 1}).status_code == 409
    assert client.get("/plans/999").status_code == 404
    assert client.get("/claims/999").status_code == 404


# ---------------------------------------------------------------------------
# Schedule != broadcast
# ---------------------------------------------------------------------------


def test_planned_but_unreported_is_not_a_play(client):
    seed_minimal(client)
    plan = post_ok(client, "/plans")
    assert plan["objective_value"] == 2
    status = status_by_contract(client)
    assert status["kX"]["played_plays"] == 0
    assert status["kX"]["planned_plays"] == 1

    claims = claim_all(client, plan["plan_id"])
    status = status_by_contract(client)
    # claimed but not reported: reserved, still not played
    assert status["kX"]["played_plays"] == 0
    assert status["kX"]["reserved_plays"] == 1

    claim = next(c for c in claims if any(i["contract_id"] == "kX" for i in c["items"]))
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1",
        "items": report_items(claim),
    })
    status = status_by_contract(client)
    assert status["kX"]["played_plays"] == 1
    assert status["kX"]["reserved_plays"] == 0


def test_claiming_locks_slot_and_plan_leaves_it_out(client):
    seed_minimal(client)
    plan1 = post_ok(client, "/plans")
    claims = claim_all(client, plan1["plan_id"])
    assert len(claims) == 1

    plan2 = post_ok(client, "/plans")
    # the only slot was taken; nothing free remains
    assert plan2["slots"] == []
    assert plan2["objective_value"] == 0
    assert post_ok(client, "/plans")["slots"] == []


def test_claiming_an_already_claimed_slot_is_refused(client):
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={"id": "A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/slots", json={"id": "B", "episode_id": "E1", "position": 1,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/creatives", json={"id": "c", "client_id": "X",
                                        "exclusive_category": "cat",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={"id": "k", "client_id": "X", "priority": 1,
                                        "required_plays": 2, "per_episode_cap": 2,
                                        "episode_ids": ["E1"]})
    plan = post_ok(client, "/plans")
    assert len(plan["slots"]) == 2
    post_ok(client, f"/plans/{plan['plan_id']}/claims", json={"slot_ids": ["A"]})
    conflict = client.post(f"/plans/{plan['plan_id']}/claims", json={"slot_ids": ["A"]})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "slot_locked"


def test_claimed_items_drive_per_episode_and_exclusivity_reservations(client):
    """A pending claim next to a free slot must reserve its client/category."""
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={"id": "A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/slots", json={"id": "B", "episode_id": "E1", "position": 1,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/creatives", json={"id": "c1", "client_id": "X",
                                        "exclusive_category": "cat",
                                        "duration_seconds": 30})
    post_ok(client, "/creatives", json={"id": "c2", "client_id": "X",
                                        "exclusive_category": "other",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={"id": "k", "client_id": "X", "priority": 1,
                                        "required_plays": 2, "per_episode_cap": 2,
                                        "episode_ids": ["E1"]})
    plan = post_ok(client, "/plans")
    assert len(plan["slots"]) == 2
    claim_all(client, plan["plan_id"])

    # Both slots are now claimed, but nothing has aired.  Re-planning must not
    # resell the demand these claims might still deliver.
    plan2 = post_ok(client, "/plans")
    assert plan2["objective_value"] == 0
    coverage = next(c for c in plan2["contracts"] if c["contract_id"] == "k")
    assert coverage["reserved_plays"] == 2
    assert coverage["required_gap"] == 0


# ---------------------------------------------------------------------------
# Reporting rules
# ---------------------------------------------------------------------------


def test_report_must_cover_every_item_and_match_creative(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    partial = client.post(f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1",
        "items": [{"creative_id": claim["items"][0]["creative_id"], "position": 0,
                   "outcome": "played"}],
    })
    assert partial.status_code == 422
    assert partial.json()["error"]["code"] == "incomplete_report"

    wrong = client.post(f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R2",
        "items": [{"creative_id": "nope", "position": i["position"], "outcome": "played"}
                  for i in claim["items"]],
    })
    assert wrong.status_code == 422
    assert wrong.json()["error"]["code"] == "creative_mismatch"


def test_duplicate_report_items_are_counted_once(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    items = report_items(claim)
    items.append(dict(items[0]))  # exact duplicate line
    result = post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1", "items": items,
    })
    assert len(result["facts"]) == len(claim["items"])
    status = status_by_contract(client)
    assert sum(c["played_plays"] for c in status.values()) == len(claim["items"])


def test_same_report_id_replay_is_idempotent(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    body = {"claim_id": claim["claim_id"], "report_id": "R1",
            "items": report_items(claim)}
    first = post_ok(client, f"/claims/{claim['claim_id']}/reports", json=body)
    second = post_ok(client, f"/claims/{claim['claim_id']}/reports", json=body)
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    status = status_by_contract(client)
    assert status["kX"]["played_plays"] == 1


def test_second_report_for_same_claim_is_rejected(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    body = {"claim_id": claim["claim_id"], "report_id": "R1", "items": report_items(claim)}
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json=body)
    again = client.post(f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R2", "items": report_items(claim),
    })
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "claim_not_open"


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------


def test_correction_requires_reference_and_latest_report(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1", "items": report_items(claim),
    })
    bad = client.post(f"/claims/{claim['claim_id']}/corrections", json={
        "supersedes_report_id": "does-not-exist", "correction_id": "C1",
        "reason": "typo", "items": report_items(claim),
    })
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "stale_correction"


def test_short_play_restores_demand_but_keeps_capacity_consumed(client):
    seed_minimal(client)
    plan = post_ok(client, "/plans")
    claim = claim_all(client, plan["plan_id"])[0]
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1", "items": report_items(claim),
    })
    assert status_by_contract(client)["kX"]["played_plays"] == 1

    target = next(i for i in claim["items"] if i["contract_id"] == "kX")
    corrected = []
    for item in claim["items"]:
        if item["position"] == target["position"]:
            corrected.append({"creative_id": item["creative_id"],
                              "position": item["position"], "outcome": "short_play",
                              "actual_seconds": 11})
        else:
            corrected.append({"creative_id": item["creative_id"],
                              "position": item["position"], "outcome": "played"})
    post_ok(client, f"/claims/{claim['claim_id']}/corrections", json={
        "supersedes_report_id": "R1", "correction_id": "C1",
        "reason": "master log", "items": corrected,
    })
    status = status_by_contract(client)
    assert status["kX"]["played_plays"] == 0
    assert status["kX"]["gap"] == 1

    # The segment can never be released or topped up: it aired.
    returned = post_ok(client, f"/claims/{claim['claim_id']}/return")
    assert returned["released"] is False
    # And no plan may use the slot again.
    plan2 = post_ok(client, "/plans")
    assert plan2["slots"] == []

    # The short play is still recorded with its aired seconds for audit.
    facts = get_ok(client, "/facts", params={"contract_id": "kX"})
    assert facts[0]["outcome"] == "short_play"
    assert facts[0]["actual_seconds"] == 11
    assert facts[0]["counts"] is False


def test_correction_of_short_back_to_played_is_possible_and_audited(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1",
        "items": report_items(claim, outcome="short_play"),
    })
    assert sum(c["played_plays"] for c in status_by_contract(client).values()) == 0
    post_ok(client, f"/claims/{claim['claim_id']}/corrections", json={
        "supersedes_report_id": "R1", "correction_id": "C1", "reason": "log was wrong",
        "items": report_items(claim, outcome="played"),
    })
    assert sum(c["played_plays"] for c in status_by_contract(client).values()) == 2
    audit = get_ok(client, "/audit", params={"entity": "claim",
                                             "entity_id": str(claim["claim_id"])})
    assert [entry["action"] for entry in audit] == ["claim", "report", "correct"]
    reports = get_ok(client, f"/claims/{claim['claim_id']}/reports")
    assert reports[0]["superseded_by_report_id"] == "C1"


# ---------------------------------------------------------------------------
# Return semantics
# ---------------------------------------------------------------------------


def test_clean_return_of_unplayed_segment_frees_the_slot(client):
    seed_minimal(client)
    plan = post_ok(client, "/plans")
    claim = claim_all(client, plan["plan_id"])[0]
    returned = post_ok(client, f"/claims/{claim['claim_id']}/return")
    assert returned["released"] is True
    assert returned["still_locked"] is False

    plan2 = post_ok(client, "/plans")
    assert {s["slot_id"] for s in plan2["slots"]} == {"A"}
    # and it can be claimed again by the new plan
    claims = claim_all(client, plan2["plan_id"])
    assert claims[0]["slot_id"] == "A"


def test_return_after_short_play_stays_locked(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "R1",
        "items": report_items(claim, outcome="short_play"),
    })
    returned = post_ok(client, f"/claims/{claim['claim_id']}/return")
    assert returned["released"] is False
    assert post_ok(client, "/plans")["slots"] == []


def test_double_return_rejected(client):
    seed_minimal(client)
    claim = claim_all(client, post_ok(client, "/plans")["plan_id"])[0]
    post_ok(client, f"/claims/{claim['claim_id']}/return")
    again = client.post(f"/claims/{claim['claim_id']}/return")
    assert again.status_code == 409


# ---------------------------------------------------------------------------
# Old plans / races
# ---------------------------------------------------------------------------


def test_superseded_plan_cannot_be_claimed(client):
    seed_minimal(client)
    plan1 = post_ok(client, "/plans")
    plan2 = post_ok(client, "/plans")
    assert plan2["revision"] > plan1["revision"]
    stale = client.post(f"/plans/{plan1['plan_id']}/claims", json={})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "plan_superseded"
    claim_all(client, plan2["plan_id"])


def test_claim_is_all_or_nothing(client):
    seed_minimal(client)
    plan = post_ok(client, "/plans")
    claims = claim_all(client, plan["plan_id"])
    assert len(claims) == 1
    # a second claim attempt on the same plan's slot fails and creates nothing
    before = len(get_ok(client, "/claims"))
    conflict = client.post(f"/plans/{plan['plan_id']}/claims", json={})
    assert conflict.status_code == 409
    assert len(get_ok(client, "/claims")) == before


def test_claiming_slots_not_in_plan_rejected(client):
    seed_minimal(client)
    plan = post_ok(client, "/plans")
    bad = client.post(f"/plans/{plan['plan_id']}/claims", json={"slot_ids": ["nope"]})
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "slot_not_in_plan"


# ---------------------------------------------------------------------------
# Honest gaps
# ---------------------------------------------------------------------------


def test_impossible_commitment_reports_gap_not_success(client):
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={"id": "A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/creatives", json={"id": "c", "client_id": "X",
                                        "exclusive_category": "cat",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={"id": "k", "client_id": "X", "priority": 1,
                                        "required_plays": 5, "per_episode_cap": 5,
                                        "episode_ids": ["E1"]})
    plan = post_ok(client, "/plans")
    coverage = plan["contracts"][0]
    assert coverage["planned_plays"] == 1
    assert coverage["required_gap"] == 4
    assert coverage["attainable_max"] == 1
    assert coverage["impossible"] is True
    assert plan["impossible_contracts"] == ["k"]
    status = status_by_contract(client)
    assert status["k"]["impossible"] is True
    assert status["k"]["gap"] == 4


def test_crowded_out_contract_is_not_labelled_impossible(client):
    """A low tier can lose every slot yet still be attainable in principle."""
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={"id": "A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1})
    post_ok(client, "/creatives", json={"id": "h", "client_id": "H",
                                        "exclusive_category": "a",
                                        "duration_seconds": 30})
    post_ok(client, "/creatives", json={"id": "l", "client_id": "L",
                                        "exclusive_category": "b",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={"id": "kh", "client_id": "H", "priority": 100,
                                        "required_plays": 1, "per_episode_cap": 1,
                                        "episode_ids": ["E1"]})
    post_ok(client, "/contracts", json={"id": "kl", "client_id": "L", "priority": 1,
                                        "required_plays": 1, "per_episode_cap": 1,
                                        "episode_ids": ["E1"]})
    plan = post_ok(client, "/plans")
    by_id = {c["contract_id"]: c for c in plan["contracts"]}
    assert by_id["kl"]["planned_plays"] == 0
    assert by_id["kl"]["required_gap"] == 1
    assert by_id["kl"]["attainable_max"] == 1
    assert by_id["kl"]["impossible"] is False
