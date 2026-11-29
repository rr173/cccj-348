"""Re-runnable story for stop withdrawal orders ("撤播单"); HTTP, in-process.

The case
--------
* ``E1`` has a mixed two-item break ``E1-A`` holding a high-priority
  ``H1`` spot and a low-priority ``L1`` spot.  ``L1``'s contract also has a
  second compliant creative ``L2`` in a different category.
* The player has already claimed ``E1-A``: both positions are on its local
  playlist and their contract demand is *reserved*, not yet played.
* The operator withdraws ``L1`` from ``E1``.  The same order number and
  content is resent and returns the original order; changed content is
  refused.
* The player confirms one position - ``L1`` at position 1 - was never aired
  and is off the playlist.  The other position (``H1``) is untouched.
* The released ``KL`` demand is re-planned by the ordinary planner: it lands
  on the *other* compliant creative ``L2`` (``L1`` is fenced off for ``E1``),
  in an issue that still allows it.  ``KH``'s position stays claimed with its
  original identity and reserved occupancy; the whole segment stays locked
  and is never re-sold.
* A late whole-segment report records ``H1`` as really played and the
  confirmed position as ``not_played``: a stop creates no play and no share,
  the broadcast truth of the other position is still recorded.
* Only a stop confirmation frees the demand; withdrawing alone does not.

Run:
    python -m examples.stop_demo                 # scratch database
    python -m examples.stop_demo /tmp/my.db      # explicit DB path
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


def _status(client) -> dict:
    return {c["contract_id"]: c for c in _ok(client.get("/status"))["contracts"]}


def build_case(client: TestClient) -> None:
    _ok(client.post("/episodes", json={"id": "E1", "season_id": "S1", "position": 0}))
    _ok(client.post("/episodes", json={"id": "E2", "season_id": "S1", "position": 1}))
    _ok(client.post("/episodes", json={"id": "E3", "season_id": "S1", "position": 2}))
    # The mixed break: two 30s items, one from each client.
    _ok(client.post("/slots", json={"id": "E1-A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 60, "max_items": 2}))
    # A later single-item break the make-up could use.
    _ok(client.post("/slots", json={"id": "E2-A", "episode_id": "E2", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1}))
    # A break in an issue the withdrawal does not touch.
    _ok(client.post("/slots", json={"id": "E3-A", "episode_id": "E3", "position": 0,
                                    "capacity_seconds": 30, "max_items": 1}))
    _ok(client.post("/creatives", json={"id": "H1", "client_id": "ClientH",
                                        "exclusive_category": "autos",
                                        "duration_seconds": 30}))
    _ok(client.post("/creatives", json={"id": "L1", "client_id": "ClientL",
                                        "exclusive_category": "travel",
                                        "duration_seconds": 30}))
    _ok(client.post("/creatives", json={"id": "L2", "client_id": "ClientL",
                                        "exclusive_category": "news",
                                        "duration_seconds": 30}))
    _ok(client.post("/contracts", json={
        "id": "KH", "client_id": "ClientH", "priority": 100, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E1"], "creative_ids": ["H1"],
    }))
    _ok(client.post("/contracts", json={
        "id": "KL", "client_id": "ClientL", "priority": 10, "required_plays": 1,
        "per_episode_cap": 1, "episode_ids": ["E1", "E2", "E3"],
        "creative_ids": ["L1", "L2"],
    }))


def run(db_path: str | None = None, verbose: bool = True) -> dict:
    path = db_path or tempfile.mktemp(prefix="adplan-stop-", suffix=".db")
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
    say("STEP 0  catalogue: mixed break E1-A (H1+ L1), later breaks E2-A/E3-A")
    say("=" * 78)
    build_case(client)

    say("\nSTEP 1  plan, then the player claims E1-A")
    plan = _ok(client.post("/plans"))
    mixed_plan = next(s for s in plan["slots"] if s["slot_id"] == "E1-A")
    assert {i["creative_id"] for i in mixed_plan["items"]} == {"H1", "L1"}
    claims = _ok(client.post(f"/plans/{plan['plan_id']}/claims",
                            json={"slot_ids": ["E1-A"]}))
    claim = claims[0]
    l_pos = next(i["position"] for i in claim["items"]
                 if i["creative_id"] == "L1")
    h_pos = next(i["position"] for i in claim["items"]
                 if i["creative_id"] == "H1")
    say(f"  claim {claim['claim_id']}: H1@{h_pos}, L1@{l_pos}; both reserved")
    assert _status(client)["KL"]["reserved_plays"] == 1

    say("\nSTEP 2  operator submits a stop order for L1 in E1 (and resends it)")
    order = _ok(client.post("/stop-orders", json={
        "request_no": "SO-2026-001", "creative_id": "L1", "episode_ids": ["E1"],
    }))
    assert order["stop_order_id"] == 1 and order["replayed"] is False
    again = _ok(client.post("/stop-orders", json={
        "request_no": "SO-2026-001", "creative_id": "L1", "episode_ids": ["E1"],
    }))
    assert again["stop_order_id"] == 1 and again["replayed"] is True
    changed = client.post("/stop-orders", json={
        "request_no": "SO-2026-001", "creative_id": "L1",
        "episode_ids": ["E1", "E2"],
    })
    assert changed.status_code == 409
    say(f"  order {order['stop_order_id']} accepted; resend returns it; changed "
        f"content refused: {changed.json()['error']['code']}")

    pending = _ok(client.get("/stop-orders/pending-positions"))
    assert any(p["claim_id"] == claim["claim_id"]
               and p["claim_item_position"] == l_pos for p in pending)
    say(f"  positions awaiting the player: "
        f"{[(p['claim_id'], p['claim_item_position'], p['state']) for p in pending]}")
    assert _status(client)["KL"]["reserved_plays"] == 1
    say("  >> withdrawing alone frees nothing yet: KL still reserved")

    say("\nSTEP 3  player confirms L1@1 was never aired and left the playlist")
    confirmed = _ok(client.post("/stop-orders/1/confirmations", json={
        "claim_id": claim["claim_id"], "confirmation_id": "PLAYER-CONF-1",
        "positions": [l_pos],
    }))
    assert confirmed["released_occupancy"] == 1
    st = _status(client)
    assert st["KL"]["reserved_plays"] == 0
    assert st["KH"]["reserved_plays"] == 1
    say("  >> KL demand released; KH untouched; the segment stays locked")
    positions = _ok(client.get("/stop-orders/1/positions"))
    view = [(p["claim_item_position"], p["state"]) for p in positions]
    say(f"  position view: {view}")

    say("\nSTEP 4  recall: plan KL's freed play through the ordinary rules")
    recall = _ok(client.post("/stop-orders/1/recall"))
    placed = recall["recalled"][0]
    assert placed["outcome"] == "planned"
    assert placed["creative_id"] == "L2", placed
    assert placed["slot_id"] != "E1-A"
    replanned = _ok(client.get(f"/plans/{recall['plan_id']}"))
    kl_slots = [(s["slot_id"], i["creative_id"])
                for s in replanned["slots"] for i in s["items"]
                if i["contract_id"] == "KL"]
    say(f"  >> recalled play placed on {placed['creative_id']} in "
        f"{placed['slot_id']} (plan {recall['plan_id']})")
    assert placed["slot_id"] in {sid for sid, _ in kl_slots}
    # The recalled segment is still claimable from the same plan revision.
    recalled_claim = _ok(client.post(
        f"/plans/{recall['plan_id']}/claims", json={"slot_ids": [placed['slot_id']]}
    ))[0]
    assert any(i["contract_id"] == "KL" for i in recalled_claim["items"])

    say("\nSTEP 5  late whole-segment report from the player")
    report = _ok(client.post(f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": "PLAYER-REPORT-1",
        "items": [
            {"creative_id": i["creative_id"], "position": i["position"],
             "outcome": "played"}
            for i in claim["items"]
        ],
    }))
    facts = {f["position"]: f for f in report["facts"]}
    assert facts[h_pos]["counts"] == 1
    assert facts[l_pos]["counts"] == 0 and facts[l_pos]["outcome"] == "not_played"
    st = _status(client)
    assert st["KH"]["played_plays"] == 1
    assert st["KL"]["played_plays"] == 0
    kl_facts = _ok(client.get("/facts", params={"contract_id": "KL"}))
    assert [f["outcome"] for f in kl_facts] == ["not_played"]
    assert all(f["counts"] is False for f in kl_facts)
    say("  >> H1 recorded as played; the stopped position stays not_played; "
        "no play or share from the stop itself")

    say("\nSTEP 6  report the recalled segment; both commitments met")
    # E1 is fenced off for L1 and E1-A is still locked: a fresh plan can
    # never put the withdrawn creative back.
    fresh = _ok(client.post("/plans"))
    assert not any(i["creative_id"] == "L1"
                   for s in fresh["slots"] if s["episode_id"] == "E1"
                   for i in s["items"])
    _ok(client.post(f"/claims/{recalled_claim['claim_id']}/reports", json={
        "claim_id": recalled_claim["claim_id"], "report_id": "PLAYER-REPORT-2",
        "items": [{"creative_id": i["creative_id"], "position": i["position"],
                   "outcome": "played"} for i in recalled_claim["items"]],
    }))
    final = _status(client)
    say("  final: " + ", ".join(
        f"{c['contract_id']} {c['played_plays']}/{c['required_plays']}"
        for c in final.values()))
    assert final["KH"]["played_plays"] == 1
    assert final["KL"]["played_plays"] == 1

    findings["stop_order_id"] = order["stop_order_id"]
    findings["confirmed_position"] = l_pos
    findings["other_position"] = h_pos
    findings["recall"] = {"slot_id": placed["slot_id"],
                          "creative_id": placed["creative_id"]}
    findings["final"] = {
        cid: {"required": c["required_plays"], "played": c["played_plays"],
              "gap": c["gap"]}
        for cid, c in final.items()
    }
    say("\nRESULT  one position stopped, the other still reported as played, "
        "and the freed play re-planned on a compliant creative.")
    app.state.db.close()
    return findings


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg is None:
        arg = tempfile.mktemp(prefix="adplan-stop-", suffix=".db")
    run(arg)
