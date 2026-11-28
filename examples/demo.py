"""Re-runnable end-to-end case (HTTP, in-process) for the ad-break service.

Story
-----
* A high-priority contract (``KH``, priority 100) has an exclusive
  ``autos`` creative.  Its contract caps it at one play per episode.
* ``E2`` has only a 30-second, one-item break.  The high-priority contract
  takes it, squeezing the low-priority ``KL`` contract out of the episode.
  ``KL`` still fits around it in ``E3`` -- the plan says so up front.
* The player claims the first segment and reports both creatives as fully
  played.  A late correction then says the low-priority creative was cut
  short.  The count is withdrawn, ``KL``'s remaining demand comes back, and
  a re-plan puts the make-up into a *later* episode.  The aired segment stays
  locked and is never replayed or topped up.
* The remaining segments are claimed and reported; both contracts are met.
* Claims and re-plans race: a re-plan never touches a claimed segment, and a
  claim from an old plan is refused.

Run:
    python -m examples.demo                 # scratch database in the temp dir
    python -m examples.demo /tmp/my.db      # explicit DB path
"""

from __future__ import annotations

import os
import sys
import tempfile

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app  # noqa: E402


def _ok(response):
    if response.status_code >= 400:
        raise AssertionError(f"{response.request.method} {response.request.url} "
                             f"-> {response.status_code}: {response.text}")
    return response.json()


def _plan_summary(plan: dict) -> str:
    lines = []
    for slot in plan["slots"]:
        names = ", ".join(
            f"{item['creative_id']}({item['contract_id']})" for item in slot["items"]
        )
        lines.append(
            f"    {slot['slot_id']} {slot['placed_seconds']:>2}/{slot['capacity_seconds']}s"
            f"  [{names}]"
        )
    for contract in plan["contracts"]:
        lines.append(
            f"    {contract['contract_id']}: required={contract['required_plays']} "
            f"played={contract['played_plays']} reserved={contract['reserved_plays']} "
            f"planned={contract['planned_plays']} projected={contract['projected_plays']} "
            f"gap={contract['required_gap']} attainable={contract['attainable_max']}"
            + ("  IMPOSSIBLE" if contract["impossible"] else "")
        )
    return "\n".join(lines)


def build_case(client: TestClient) -> None:
    for episode in (
        {"id": "E1", "season_id": "S1", "position": 0, "title": "Episode 1"},
        {"id": "E2", "season_id": "S1", "position": 1, "title": "Episode 2"},
        {"id": "E3", "season_id": "S1", "position": 2, "title": "Episode 3"},
        {"id": "E4", "season_id": "S1", "position": 3, "title": "Episode 4"},
    ):
        _ok(client.post("/episodes", json=episode))

    for slot in (
        {"id": "E1-A", "episode_id": "E1", "position": 0,
         "capacity_seconds": 60, "max_items": 2},
        # The tight break: one 30s item only.  This is where the squeeze happens.
        {"id": "E2-A", "episode_id": "E2", "position": 0,
         "capacity_seconds": 30, "max_items": 1},
        {"id": "E3-A", "episode_id": "E3", "position": 0,
         "capacity_seconds": 60, "max_items": 2},
        {"id": "E3-B", "episode_id": "E3", "position": 1,
         "capacity_seconds": 60, "max_items": 2},
        # Spare capacity in a later episode: where the make-up will go.
        {"id": "E4-A", "episode_id": "E4", "position": 0,
         "capacity_seconds": 60, "max_items": 2},
    ):
        _ok(client.post("/slots", json=slot))

    for creative in (
        {"id": "H1", "client_id": "ClientH", "exclusive_category": "autos",
         "duration_seconds": 30},
        {"id": "L1", "client_id": "ClientL", "exclusive_category": "travel",
         "duration_seconds": 30},
        # Same client as L1, and in the high-priority contract's category:
        # it can never share a break with H1.
        {"id": "L2", "client_id": "ClientL", "exclusive_category": "autos",
         "duration_seconds": 30},
    ):
        _ok(client.post("/creatives", json=creative))

    _ok(client.post("/contracts", json={
        "id": "KH", "client_id": "ClientH", "priority": 100,
        "required_plays": 3, "per_episode_cap": 1,
        "episode_ids": ["E1", "E2", "E3"], "creative_ids": ["H1"],
    }))
    _ok(client.post("/contracts", json={
        "id": "KL", "client_id": "ClientL", "priority": 10,
        "required_plays": 3, "per_episode_cap": 2,
        "episode_ids": ["E1", "E2", "E3", "E4"], "creative_ids": ["L1", "L2"],
    }))


def run(db_path: str | None = None, verbose: bool = True) -> dict:
    path = db_path or tempfile.mktemp(prefix="adplan-demo-", suffix=".db")
    if os.path.exists(path):
        os.remove(path)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)

    app = create_app(path)
    client = TestClient(app)
    say = print if verbose else (lambda *a, **k: None)
    findings: dict = {}

    say("=" * 78)
    say("STEP 0  catalogue: 4 episodes, 5 breaks, 3 creatives, 2 contracts")
    say("=" * 78)
    build_case(client)

    # -- revision 1 ------------------------------------------------------
    say("\nSTEP 1  first plan over every free break")
    plan1 = _ok(client.post("/plans"))
    say(_plan_summary(plan1))
    assert plan1["objective_value"] == 6, plan1["objective_value"]
    assert all(c["required_gap"] == 0 for c in plan1["contracts"]), plan1["contracts"]

    e2_items = next(s for s in plan1["slots"] if s["slot_id"] == "E2-A")["items"]
    assert [i["creative_id"] for i in e2_items] == ["H1"], e2_items
    squeezed_slot = next(s for s in plan1["slots"] if s["slot_id"] == "E1-A")
    assert {i["contract_id"] for i in squeezed_slot["items"]} == {"KH", "KL"}
    # KL gets no share of E2 at all: the one-item break went to the higher tier.
    assert not any(
        i["contract_id"] == "KL"
        for s in plan1["slots"] if s["episode_id"] == "E2"
        for i in s["items"]
    )
    say("  >> KH (priority 100, autos) takes the one-item break E2-A; KL is squeezed")
    say("     out of E2 but still reaches 3 plays in E3.  No gap in the projection.")
    findings["squeezed_slot"] = "E2-A"

    # -- claim and report the first break --------------------------------
    say("\nSTEP 2  player claims E1-A and reports both creatives as fully played")
    claims = _ok(client.post(f"/plans/{plan1['plan_id']}/claims",
                             json={"slot_ids": ["E1-A"]}))
    claim = claims[0]
    e1_claim = claim["claim_id"]
    result = _ok(client.post(f"/claims/{e1_claim}/reports", json={
        "claim_id": e1_claim,
        "report_id": "R-E1-1",
        "items": [
            {"creative_id": "H1", "position": 0, "outcome": "played"},
            {"creative_id": "L1", "position": 1, "outcome": "played"},
        ],
    }))
    say(f"  claim {e1_claim}: {result['facts']}")
    status = _ok(client.get("/status"))
    say("  status after report: " + ", ".join(
        f"{c['contract_id']} played={c['played_plays']} gap={c['gap']}"
        for c in status["contracts"]))
    assert next(c for c in status["contracts"] if c["contract_id"] == "KL")["played_plays"] == 1

    # Duplicate delivery of the same report must not double count.
    replay = _ok(client.post(f"/claims/{e1_claim}/reports", json={
        "claim_id": e1_claim,
        "report_id": "R-E1-1",
        "items": [
            {"creative_id": "H1", "position": 0, "outcome": "played"},
            {"creative_id": "L1", "position": 1, "outcome": "played"},
        ],
    }))
    assert replay["duplicate"] is True
    status = _ok(client.get("/status"))
    assert next(c for c in status["contracts"] if c["contract_id"] == "KL")["played_plays"] == 1
    say("  >> replayed report id ignored: KL still at 1 play (no double count)")

    # -- late correction: the low-priority spot was cut short ------------
    say("\nSTEP 3  late correction: L1 actually aired only 12 of 30 seconds")
    correction = _ok(client.post(f"/claims/{e1_claim}/corrections", json={
        "supersedes_report_id": "R-E1-1",
        "correction_id": "C-E1-1",
        "reason": "master control log shows the cut at 12s",
        "items": [
            {"creative_id": "H1", "position": 0, "outcome": "played"},
            {"creative_id": "L1", "position": 1, "outcome": "short_play",
             "actual_seconds": 12},
        ],
    }))
    assert correction["duplicate"] is False
    status = _ok(client.get("/status"))
    kl_status = next(c for c in status["contracts"] if c["contract_id"] == "KL")
    say(f"  after correction: KL played={kl_status['played_plays']} "
        f"projected={kl_status['projected_plays']} gap={kl_status['gap']}")
    assert kl_status["played_plays"] == 0
    assert kl_status["gap"] == 1  # demand restored for one play
    say("  >> short play counts as zero; KL's demand is restored by one play")

    # The segment aired (short counts as aired) and cannot be re-planned.
    returned = _ok(client.post(f"/claims/{e1_claim}/return"))
    assert returned["released"] is False and returned["still_locked"] is True
    say("  >> returning the aired segment does not unlock it")

    # -- re-plan: make-up goes to a later episode ------------------------
    say("\nSTEP 4  re-plan the remaining breaks; E1-A stays locked")
    plan2 = _ok(client.post("/plans"))
    say(_plan_summary(plan2))
    planned_slots = {s["slot_id"] for s in plan2["slots"]}
    assert "E1-A" not in planned_slots
    assert all(c["required_gap"] == 0 for c in plan2["contracts"])
    kl2 = next(c for c in plan2["contracts"] if c["contract_id"] == "KL")
    assert kl2["played_plays"] == 0 and kl2["planned_plays"] == 3
    # E3 only has room for two KL plays, so the restored play goes to E4.
    assert "E4-A" in planned_slots
    kl4 = next(s for s in plan2["slots"] if s["slot_id"] == "E4-A")
    assert [i["contract_id"] for i in kl4["items"]] == ["KL"]
    say("  >> the make-up lands later (E3 plus a new play in E4); "
        "E1-A capacity is untouched and never replayed")

    # Old plan can no longer be claimed, even for its untouched slots.
    stale = client.post(f"/plans/{plan1['plan_id']}/claims",
                        json={"slot_ids": ["E2-A"]})
    assert stale.status_code == 409, stale.text
    say(f"  >> claim from superseded plan {plan1['plan_id']} refused: "
        f"{stale.json()['error']['code']}")

    # -- claim race: a claimed segment is not re-planned -----------------
    say("\nSTEP 5  claim E2-A from the live plan, then try to re-plan over it")
    claims2 = _ok(client.post(f"/plans/{plan2['plan_id']}/claims",
                              json={"slot_ids": ["E2-A"]}))
    claim2 = claims2[0]
    plan3 = _ok(client.post("/plans"))
    assert "E2-A" not in {s["slot_id"] for s in plan3["slots"]}
    again = client.post(f"/plans/{plan3['plan_id']}/claims",
                        json={"slot_ids": ["E2-A"]})
    assert again.status_code == 409 and again.json()["error"]["code"] == "slot_not_in_plan"
    say(f"  >> E2-A is claimed (claim {claim2['claim_id']}); plan {plan3['plan_id']} "
        f"leaves it alone")

    # -- finish: claim the remaining segments and report them -------------
    say("\nSTEP 6  player reports E2-A and then the remaining E3 segments")
    _ok(client.post(f"/claims/{claim2['claim_id']}/reports", json={
        "claim_id": claim2["claim_id"], "report_id": "R-E2-1",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in claim2["items"]],
    }))
    plan4 = _ok(client.post("/plans"))
    say(_plan_summary(plan4))
    remaining = _ok(client.post(f"/plans/{plan4['plan_id']}/claims", json={}))
    for claim in remaining:
        _ok(client.post(f"/claims/{claim['claim_id']}/reports", json={
            "claim_id": claim["claim_id"],
            "report_id": f"R-{claim['slot_id']}-1",
            "items": [{"creative_id": i["creative_id"], "position": i["position"],
                       "outcome": "played"} for i in claim["items"]],
        }))
    final = _ok(client.get("/status"))
    say("  final status: " + ", ".join(
        f"{c['contract_id']} {c['played_plays']}/{c['required_plays']} "
        f"gap={c['gap']}" for c in final["contracts"]))
    assert final["total_gap"] == 0
    for contract in final["contracts"]:
        assert contract["played_plays"] >= contract["required_plays"]

    # -- audit trail -----------------------------------------------------
    reports = _ok(client.get(f"/claims/{e1_claim}/reports"))
    assert [r["report_key"] for r in reports] == ["R-E1-1", "C-E1-1"]
    assert reports[0]["superseded_by_report_id"] == "C-E1-1"
    audit = _ok(client.get("/audit", params={"entity": "claim",
                                             "entity_id": str(e1_claim)}))
    actions = [entry["action"] for entry in audit]
    say(f"\nSTEP 7  audit for claim {e1_claim}: {actions}")
    assert "report" in actions and "correct" in actions and "return" in actions

    findings["final"] = {
        c["contract_id"]: {
            "required": c["required_plays"],
            "played": c["played_plays"],
            "gap": c["gap"],
        }
        for c in final["contracts"]
    }
    findings["plan_revisions"] = [plan1["revision"], plan2["revision"],
                                  plan3["revision"], plan4["revision"]]
    say("\nRESULT  both commitments met by actual broadcasts only; "
        "the short play was made up later, not replayed.")
    app.state.db.close()
    return findings


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg is None:
        arg = tempfile.mktemp(prefix="adplan-demo-", suffix=".db")
    run(arg)
