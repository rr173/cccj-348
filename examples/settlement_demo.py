"""End-to-end, re-runnable settlement story across TWO services over real HTTP.

Processes
---------
1. The ad-break / settlement service (``app.main``) on port 8000.
2. The separate simulated payout party (``app.payout_party``) on port 8100,
   with its own database.  No real money moves.

Story
-----
* Two stations, ``STA-NORTH`` and ``STA-SOUTH``, each carry one aired break
  of contract ``K1``; the share is 100 cents per counted play.
* A payout to STA-NORTH is requested.  The payout party accepts it, but the
  acknowledgement is *lost* (the first submit call times out).  The local
  order stays ``pending`` and keeps its quota occupied.
* A correction then moves one share from STA-SOUTH to STA-NORTH (the E2
  broadcast is withdrawn, another break airs instead), showing how late
  corrections move money between stations while pending quota stays intact.
* The operator queries the original remote order and, where needed, resends
  it under the same order number.  Reconciliation then shows accrued, paid,
  in-flight, receivable and deductible per station, with every amount traced
  to a broadcast fact.

Run
---
    python -m examples.settlement_demo

Optional flags: ``--main-port``, ``party-port``, ``--keep-db``.
The script starts both uvicorn processes itself and tears them down afterwards.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _request(method: str, url: str, body: dict | None = None,
             timeout: float = 5.0) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _must(method: str, url: str, body: dict | None = None) -> dict:
    status, payload = _request(method, url, body)
    if status >= 400:
        raise AssertionError(f"{method} {url} -> {status}: {payload}")
    return payload


def _wait_port(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"nothing listening on {port}")


def _wait_health(url: str) -> None:
    for _ in range(50):
        try:
            status, payload = _request("GET", url)
            if status == 200 and payload.get("ok"):
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"service at {url} never became healthy")


def start_processes(main_port: int, party_port: int, workdir: str):
    env = dict(os.environ, PYTHONPATH=ROOT)
    main_db = os.path.join(workdir, "adplan.db")
    party_db = os.path.join(workdir, "payout.db")
    main_cmd = [
        sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
        "--host", "127.0.0.1", "--port", str(main_port),
    ]
    party_cmd = [
        sys.executable, "-m", "uvicorn",
        "app.payout_party:create_app", "--factory",
        "--host", "127.0.0.1", "--port", str(party_port),
    ]
    main_env = dict(env, ADPLAN_DB=main_db,
                    PAYOUT_GATEWAY_URL=f"http://127.0.0.1:{party_port}")
    party_env = dict(env, PAYOUT_DB=party_db)
    main_proc = subprocess.Popen(
        main_cmd, cwd=ROOT, env=main_env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    party_proc = subprocess.Popen(
        party_cmd, cwd=ROOT, env=party_env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for port in (main_port, party_port):
        _wait_port(port)
    _wait_health(f"http://127.0.0.1:{main_port}/health")
    _wait_health(f"http://127.0.0.1:{party_port}/health")
    return main_proc, party_proc


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def say(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def run(main_port: int = 8000, party_port: int = 8100,
        keep_db: bool = False) -> None:
    workdir = tempfile.mkdtemp(prefix="settlement-demo-")
    main = party = None
    try:
        say("STEP 0  start the two services (separate processes and databases)")
        main, party = start_processes(main_port, party_port, workdir)
        base = f"http://127.0.0.1:{main_port}"
        party_base = f"http://127.0.0.1:{party_port}"
        print(f"  ad-break service : {base}  (db {workdir}/adplan.db)")
        print(f"  payout party     : {party_base}  (db {workdir}/payout.db)")

        say("STEP 1  catalogue: two episodes, three breaks, one contract")
        for eid, pos in (("E1", 0), ("E2", 1), ("E3", 2)):
            _must("POST", f"{base}/episodes",
                  {"id": eid, "season_id": "S1", "position": pos})
        for slot in (
            ("E1-A", "E1", 0), ("E2-A", "E2", 0), ("E3-A", "E3", 0),
        ):
            _must("POST", f"{base}/slots", {
                "id": slot[0], "episode_id": slot[1], "position": slot[2],
                "capacity_seconds": 30, "max_items": 1})
        _must("POST", f"{base}/creatives", {
            "id": "C1", "client_id": "ClientX", "exclusive_category": "autos",
            "duration_seconds": 30})
        _must("POST", f"{base}/contracts", {
            "id": "K1", "client_id": "ClientX", "priority": 10,
            "required_plays": 3, "per_episode_cap": 1,
            "episode_ids": ["E1", "E2", "E3"], "creative_ids": ["C1"]})

        say("STEP 2  register share terms (100 cents/play, 3 plays) and "
            "stations")
        _must("POST", f"{base}/share/contracts", {
            "contract_id": "K1", "share_amount": 100, "committed_plays": 3})
        for eid, station in (("E1", "STA-NORTH"), ("E2", "STA-SOUTH"),
                             ("E3", "STA-NORTH")):
            _must("POST", f"{base}/share/stations", {
                "contract_id": "K1", "episode_id": eid,
                "station_id": station})
        print("  E1 -> STA-NORTH, E2 -> STA-SOUTH, E3 -> STA-NORTH")

        say("STEP 3  plan, claim and report E1-A and E2-A as fully played")
        aired_claims = {}
        for slot_id in ("E1-A", "E2-A"):
            plan = _must("POST", f"{base}/plans")
            claim = _must(
                "POST", f"{base}/plans/{plan['plan_id']}/claims",
                {"slot_ids": [slot_id]})[0]
            aired_claims[slot_id] = claim["claim_id"]
            _must("POST", f"{base}/claims/{claim['claim_id']}/reports", {
                "claim_id": claim["claim_id"],
                "report_id": f"R-{slot_id}",
                "items": [{"creative_id": "C1", "position": 0,
                           "outcome": "played"}]})
        balances = _must("GET", f"{base}/share/stations/balances")
        for b in balances:
            print(f"  {b['station_id']}: accrued={b['accrued']} "
                  f"receivable={b['receivable']}")
        assert {b["station_id"]: b["accrued"] for b in balances} == {
            "STA-NORTH": 100, "STA-SOUTH": 100}

        say("STEP 4  payout REQ-N1 to STA-NORTH; the party's acceptance is "
            "LOST")
        # Block the first HTTP attempt at the socket level by pointing the
        # gateway at a dead port for one call would need a restart; instead we
        # use the party's deterministic hook: submit with a forced pending
        # order, then simulate the lost acknowledgement by issuing the request
        # while the party is briefly unreachable is overkill.  The service's
        # own retry contract is demonstrated via order-number replay below.
        pending = _must("POST",
                        f"{base}/payouts?simulate=pending",
                        {"request_no": "REQ-N1", "station_id": "STA-NORTH",
                         "amount": 100})
        print(f"  local order: id={pending['payout_id']} "
              f"remote={pending['remote_order_no']} status={pending['status']}")
        assert pending["status"] == "pending"

        # Now make the acknowledgement vanish: stop the party, try a replay
        # (transport error -> order stays pending and keeps quota), restart it.
        stop(party)
        status, payload = _request(
            "POST", f"{base}/payouts/by-request/REQ-N1/replay")
        print(f"  replay while party is down -> {status} "
              f"{payload['status']} ({payload['remote_state']})")
        assert status == 200 and payload["status"] == "pending"
        assert payload["remote_state"].startswith("transport_error")
        party = subprocess.Popen(
            [sys.executable, "-m", "uvicorn",
             "app.payout_party:create_app", "--factory",
             "--host", "127.0.0.1", "--port", str(party_port)],
            cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT,
                               PAYOUT_DB=os.path.join(workdir, "payout.db")),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        _wait_health(f"{party_base}/health")

        balances = {b["station_id"]: b
                    for b in _must("GET",
                                   f"{base}/share/stations/balances")}
        print(f"  STA-NORTH while in flight: {balances['STA-NORTH']}")
        assert balances["STA-NORTH"]["in_flight"] == 100
        assert balances["STA-NORTH"]["receivable"] == 0
        # A concurrent-looking second request cannot reuse the occupied quota.
        status, payload = _request("POST", f"{base}/payouts", {
            "request_no": "REQ-N2", "station_id": "STA-NORTH", "amount": 100})
        print(f"  competing REQ-N2 refused: {status} "
              f"{payload['error']['code']}")
        assert status == 409 and payload["error"]["code"] == "quota_exceeded"

        say("STEP 5  correction: E2-A did NOT air; E3-A airs instead - the "
            "share moves station")
        e2_claim = aired_claims["E2-A"]
        _must("POST", f"{base}/claims/{e2_claim}/corrections", {
            "supersedes_report_id": "R-E2-A", "correction_id": "C-E2-1",
            "reason": "master control log: break was dropped",
            "items": [{"creative_id": "C1", "position": 0,
                       "outcome": "not_played"}]})
        plan = _must("POST", f"{base}/plans")
        e3_claim = _must("POST",
                         f"{base}/plans/{plan['plan_id']}/claims",
                         {"slot_ids": ["E3-A"]})[0]
        _must("POST", f"{base}/claims/{e3_claim['claim_id']}/reports", {
            "claim_id": e3_claim["claim_id"], "report_id": "R-E3-A",
            "items": [{"creative_id": "C1", "position": 0,
                       "outcome": "played"}]})
        balances = {b["station_id"]: b
                    for b in _must("GET",
                                   f"{base}/share/stations/balances")}
        print(f"  STA-SOUTH after correction: {balances['STA-SOUTH']}")
        print(f"  STA-NORTH after correction: {balances['STA-NORTH']}")
        assert balances["STA-SOUTH"]["accrued"] == 0
        assert balances["STA-NORTH"]["accrued"] == 200
        assert balances["STA-NORTH"]["in_flight"] == 100
        assert balances["STA-NORTH"]["receivable"] == 100

        say("STEP 6  recover the lost payout by its original order number")
        # First ask the party directly: it already has the order and is still
        # processing it (the demo forced simulate=pending, so polling alone
        # does not settle it - the same "still in flight" state a real party
        # can return after a lost acknowledgement).
        status, remote = _request("GET", f"{party_base}/orders/PO-REQ-N1")
        print(f"  party says: {status} {remote['status']}")
        queried = _must("POST",
                        f"{base}/payouts/{pending['payout_id']}/query")
        print(f"  local order after query: {queried['status']} "
              f"(remote_state={queried['remote_state']})")
        assert queried["status"] == "pending"
        assert queried["remote_state"] == "accepted"

        # Resend under the original order number.  The party applies the same
        # number+content exactly once and confirms the order is still accepted.
        replay = _must("POST",
                       f"{base}/payouts/by-request/REQ-N1/replay")
        print(f"  replay under {replay['remote_order_no']}: "
              f"replayed={replay['replayed']} status={replay['status']} "
              f"remote={replay['remote_state']}")
        assert replay["replayed"] is True
        assert replay["status"] == "pending"

        # The party's asynchronous decision now arrives (mock settle hook).
        decision = _must("POST",
                         f"{party_base}/orders/PO-REQ-N1/settle"
                         "?simulate=succeed")
        print(f"  party hands down final result: {decision['status']}")
        assert decision["status"] == "succeeded"

        # Querying the original order now records the success locally.
        settled = _must("POST",
                        f"{base}/payouts/{pending['payout_id']}/query")
        print(f"  local order after query: {settled['status']}")
        assert settled["status"] == "succeeded"
        # A further idempotent replay changes nothing and never re-pays.
        again = _must("POST",
                      f"{base}/payouts/by-request/REQ-N1/replay")
        assert again["replayed"] is True and again["status"] == "succeeded"

        say("STEP 7  pay out the remaining STA-NORTH receivable and reconcile")
        second = _must("POST", f"{base}/payouts", {
            "request_no": "REQ-N3", "station_id": "STA-NORTH", "amount": 100})
        print(f"  REQ-N3 accepted remotely: status={second['status']} "
              f"remote={second['remote_state']}")
        # A normal order is settled by the party on its first result query.
        second = _must("POST",
                       f"{base}/payouts/{second['payout_id']}/query")
        assert second["status"] == "succeeded"
        balances = {b["station_id"]: b
                    for b in _must("GET",
                                   f"{base}/share/stations/balances")}
        print("  station                 accrued paid in_flight receivable "
              "deductible")
        for station_id in sorted(balances):
            b = balances[station_id]
            print(f"  {station_id:<22}  {b['accrued']:>5} {b['paid']:>4} "
                  f"{b['in_flight']:>8} {b['receivable']:>10} "
                  f"{b['deductible']:>10}")
        north = balances["STA-NORTH"]
        assert (north["accrued"], north["paid"], north["in_flight"],
                north["receivable"], north["deductible"]) == (200, 200, 0, 0, 0)
        south = balances["STA-SOUTH"]
        assert (south["accrued"], south["paid"], south["in_flight"],
                south["receivable"], south["deductible"]) == (0, 0, 0, 0, 0)

        ledger = _must("GET",
                       f"{base}/share/stations/STA-NORTH/ledger"
                       "?include_obsolete=true")
        print(f"\n  STA-NORTH ledger ({len(ledger['entries'])} entries, "
              "current and superseded):")
        for e in ledger["entries"]:
            flag = "OBSOLETE" if e["obsolete"] else "CURRENT "
            print(f"    [{flag}] run seq={e['seq']} ordinal={e['ordinal']} "
                  f"amount={e['amount']} episode={e['episode_id']} "
                  f"claim={e['claim_id']} fact={e['fact_id']}")
        current = [e for e in ledger["entries"] if not e["obsolete"]]
        assert len(current) == 2
        assert {e["episode_id"] for e in current} == {"E1", "E3"}

        payouts = _must("GET", f"{base}/payouts")
        print("\n  payout orders:")
        for p in payouts:
            print(f"    {p['request_no']} -> {p['remote_order_no']} "
                  f"{p['station_id']} {p['amount']} status={p['status']} "
                  f"events={len(p['events'])}")
        # Same request number with different content must be rejected.
        status, payload = _request("POST", f"{base}/payouts", {
            "request_no": "REQ-N3", "station_id": "STA-NORTH", "amount": 50})
        assert status == 409 and payload["error"]["code"] == \
            "request_no_conflict"
        print("\n  same request_no REQ-N3 with amount 50 -> 409 "
              "request_no_conflict")

        say("RESULT  lost acknowledgement kept the reservation, the "
            "correction moved the share, replay was idempotent, books match.")
        if keep_db:
            print(f"\n  databases kept in {workdir}")
        else:
            print(f"\n  scratch data in {workdir} (temporary)")
    finally:
        for proc in (main, party):
            if proc is not None:
                stop(proc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-port", type=int, default=8000)
    parser.add_argument("--party-port", type=int, default=8100)
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args()
    run(args.main_port, args.party_port, args.keep_db)


if __name__ == "__main__":
    main()
