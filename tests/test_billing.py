"""Tests for advertiser billing, monthly close and payment application.

The feature builds on the existing claim/report machinery, so the tests drive
real broadcasts over HTTP and only add the billing registrations, closes and
payments around them.
"""

from __future__ import annotations

import threading

from tests.conftest import get_ok, post_ok


# ---------------------------------------------------------------------------
# Test data helpers
# ---------------------------------------------------------------------------


def _seed_world(client, clients=("ACME", "GLOBEX"), required_plays=1):
    """Three issues, one single-item break each, one contract per advertiser.

    Returns the contract id per client and the slot ids in issue order.
    ``required_plays`` lets a case leave headroom for extra full plays, which
    are still billable beyond the commitment.
    """
    for eid, pos in (("E1", 0), ("E2", 1), ("E3", 2)):
        post_ok(client, "/episodes",
                json={"id": eid, "season_id": "S1", "position": pos})
        post_ok(client, "/slots", json={
            "id": f"{eid}-A", "episode_id": eid, "position": 0,
            "capacity_seconds": 30, "max_items": 1})
    contracts = {}
    for idx, client_id in enumerate(clients):
        creative = f"C-{client_id}"
        contract = f"K-{client_id}"
        post_ok(client, "/creatives", json={
            "id": creative, "client_id": client_id,
            "exclusive_category": f"cat-{idx}", "duration_seconds": 30})
        post_ok(client, "/contracts", json={
            "id": contract, "client_id": client_id, "priority": 10 - idx,
            "required_plays": required_plays, "per_episode_cap": 1,
            "episode_ids": ["E1", "E2", "E3"], "creative_ids": [creative]})
        contracts[client_id] = contract
    return contracts, ["E1-A", "E2-A", "E3-A"]


def _air(client, slot_id, report_id, outcome="played"):
    """Plan, claim and report one slot; returns (claim_id, creative, position)."""
    plan = post_ok(client, "/plans")
    claim = post_ok(client, f"/plans/{plan['plan_id']}/claims",
                    json={"slot_ids": [slot_id]})[0]
    post_ok(client, f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": report_id,
        "items": [{"creative_id": item["creative_id"],
                   "position": item["position"], "outcome": outcome}
                  for item in claim["items"]]})
    item = claim["items"][0]
    return claim["claim_id"], item["creative_id"], item["position"]


def _correct(client, claim_id, supersedes, correction_id, outcome,
             creative_id, position=0):
    return post_ok(client, f"/claims/{claim_id}/corrections", json={
        "supersedes_report_id": supersedes,
        "correction_id": correction_id,
        "reason": "master control reconciliation",
        "items": [{"creative_id": creative_id, "position": position,
                   "outcome": outcome}]})


def _register_month(client, episode_id, month):
    return post_ok(client, f"/billing/episodes/{episode_id}/month",
                   json={"billing_month": month})


def _register_price(client, contract_id, unit_price):
    return post_ok(client, f"/billing/contracts/{contract_id}/price",
                   json={"unit_price": unit_price})


def _close(client, month=None):
    body = {"billing_month": month} if month is not None else None
    return post_ok(client, "/billing/close", json=body)


def _pay(client, serial_no, client_id, amount):
    return post_ok(client, "/billing/payments", json={
        "serial_no": serial_no, "client_id": client_id, "amount": amount})


# ---------------------------------------------------------------------------
# Registrations
# ---------------------------------------------------------------------------


def test_registrations_are_fixed_and_idempotent(client):
    contracts, _ = _seed_world(client)
    first = _register_month(client, "E1", "2026-01")
    assert first["replayed"] is False
    again = _register_month(client, "E1", "2026-01")
    assert again["replayed"] is True and again["billing_month"] == "2026-01"
    conflict = client.post("/billing/episodes/E1/month",
                           json={"billing_month": "2026-02"})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "billing_month_conflict"

    price = _register_price(client, contracts["ACME"], 100)
    assert price["replayed"] is False
    again = _register_price(client, contracts["ACME"], 100)
    assert again["replayed"] is True
    conflict = client.post(f"/billing/contracts/{contracts['ACME']}/price",
                           json={"unit_price": 200})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "contract_price_conflict"

    # Unknown entities fail loudly; the month format is validated.
    assert client.post("/billing/episodes/NOPE/month",
                       json={"billing_month": "2026-01"}).status_code == 404
    bad = client.post("/billing/episodes/E1/month",
                      json={"billing_month": "2026-13"})
    assert bad.status_code == 422


def test_first_close_requires_a_registered_month(client):
    _seed_world(client)
    resp = client.post("/billing/close", json=None)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "no_billing_month_registered"


def test_first_close_must_be_the_earliest_registered_month(client):
    contracts, _slots = _seed_world(client)
    _register_month(client, "E1", "2026-02")
    _register_month(client, "E2", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    resp = client.post("/billing/close", json={"billing_month": "2026-02"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "first_close_month_mismatch"
    first = _close(client, month="2026-01")
    assert first["billing_month"] == "2026-01"
    implicit = _close(client)
    assert implicit["billing_month"] == "2026-02"


# ---------------------------------------------------------------------------
# Close: inclusion, holds, over-delivery, empty months
# ---------------------------------------------------------------------------


def test_plays_missing_either_registration_are_held_then_backfilled(client):
    contracts, slots = _seed_world(client)
    _air(client, slots[0], "R1")  # E1 full play
    _register_month(client, "E1", "2026-01")
    # No unit price yet: the first close is an empty close, the play is held.
    first = _close(client)
    assert first["billing_month"] == "2026-01"
    assert first["bill_count"] == 0 and first["line_count"] == 0

    # Registering the price does not bill by itself; the next close picks it up.
    _register_price(client, contracts["ACME"], 100)
    second = _close(client)  # 2026-02, allowed to be empty of new plays
    assert second["billing_month"] == "2026-02"
    bills = second["bills"]
    assert len(bills) == 1 and bills[0]["client_id"] == "ACME"
    line = bills[0]["lines"][0]
    assert line["kind"] == "charge" and line["amount"] == 100
    assert line["billing_month"] == "2026-01"  # original attribution month
    assert line["report_id"] == "R1"            # locates the evidence


def test_every_full_play_is_charged_with_no_commitment_cap(client):
    # Billing has no cap parameter at all: each effective full play is charged,
    # so plays at (and beyond) the contracted commitment are all billed.
    contracts, slots = _seed_world(client, required_plays=3)
    for eid, slot in zip(("E1", "E2", "E3"), slots):
        _register_month(client, eid, "2026-01")
        _air(client, slot, f"R-{eid}")
    _register_price(client, contracts["ACME"], 70)
    closed = _close(client)
    acme = next(b for b in closed["bills"] if b["client_id"] == "ACME")
    assert [line["amount"] for line in acme["lines"]] == [70, 70, 70]
    assert acme["total_amount"] == 210
    # Line order: attribution month, claim id, in-segment position.
    assert [line["line_no"] for line in acme["lines"]] == [1, 2, 3]


def test_short_and_not_played_are_never_charged(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _air(client, slots[0], "R1", outcome="short_play")
    _register_price(client, contracts["ACME"], 100)
    closed = _close(client)
    assert closed["bill_count"] == 0
    assert get_ok(client, "/billing/clients/ACME/balance")["outstanding"] == 0


def test_close_follows_the_calendar_and_allows_empty_months(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    _air(client, slots[0], "R1")
    first = _close(client)
    assert first["seq"] == 0 and first["billing_month"] == "2026-01"
    # Skipping a month is refused; the calendar is unbroken.
    resp = client.post("/billing/close", json={"billing_month": "2026-03"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "close_out_of_order"
    empty = _close(client)  # implicit next month
    assert empty["billing_month"] == "2026-02"
    assert empty["bill_count"] == 0
    # Re-running a closed month returns the original bills, unchanged.
    replay = _close(client, month="2026-01")
    assert replay["replayed"] is True
    assert replay["line_count"] == first["line_count"] == 1
    assert replay["bills"][0]["total_amount"] == \
        first["bills"][0]["total_amount"] == 100
    # Explicit next month works too.
    third = _close(client, month="2026-03")
    assert third["seq"] == 2 and third["billing_month"] == "2026-03"


def test_late_registration_of_an_earlier_month_is_billed_at_next_close(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E2", "2026-02")
    _register_price(client, contracts["ACME"], 100)
    _air(client, slots[1], "R2")
    _close(client)  # 2026-02, bills the E2 play
    # E1's month is registered late, after the 2026-02 close.
    _register_month(client, "E1", "2026-01")
    _air(client, slots[0], "R1")
    closed = _close(client)  # 2026-03
    assert closed["billing_month"] == "2026-03"
    line = closed["bills"][0]["lines"][0]
    assert line["billing_month"] == "2026-01"
    assert line["claim_id"] and line["fact_id"]


# ---------------------------------------------------------------------------
# Corrections: reversal, re-charge and report-id-only changes
# ---------------------------------------------------------------------------


def test_played_to_short_reverses_the_charge_and_keeps_the_old_bill(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    claim_id, creative, position = _air(client, slots[0], "R1")
    jan = _close(client)
    original_bill = jan["bills"][0]
    assert original_bill["total_amount"] == 100
    original_line = original_bill["lines"][0]

    _correct(client, claim_id, "R1", "C1", "short_play", creative, position)
    feb = _close(client)  # 2026-02
    assert len(feb["bills"]) == 1
    reversal = feb["bills"][0]["lines"][0]
    assert reversal["kind"] == "reversal"
    assert reversal["amount"] == -100
    assert reversal["reversed_bill_id"] == original_bill["bill_id"]
    assert reversal["reversed_line_no"] == original_line["line_no"]
    assert feb["bills"][0]["total_amount"] == -100

    # The original bill is preserved with its original detail and amount.
    kept = get_ok(client, f"/billing/bills/{original_bill['bill_id']}")
    assert kept["total_amount"] == 100
    assert kept["lines"][0]["status"] == "reversed"
    assert kept["lines"][0]["amount"] == 100

    # No open debt remains for this advertiser.
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 0


def test_correcting_back_to_full_recharges_with_a_new_line(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    claim_id, creative, position = _air(client, slots[0], "R1")
    jan = _close(client)
    original_line = jan["bills"][0]["lines"][0]

    _correct(client, claim_id, "R1", "C1", "not_played", creative, position)
    _close(client)  # 2026-02: reversal
    _correct(client, claim_id, "C1", "C2", "played", creative, position)
    mar = _close(client)  # 2026-03: charged again
    recharge = mar["bills"][0]["lines"][0]
    assert recharge["kind"] == "charge" and recharge["amount"] == 100
    assert recharge["report_id"] == "C2"
    # Same play identity; the new charge is a new line, the history stays.
    assert (recharge["claim_id"], recharge["claim_item_position"]) == \
        (original_line["claim_id"], original_line["claim_item_position"])
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 100 and balance["open_line_count"] == 1


def test_report_id_only_change_with_same_full_state_creates_no_fee_change(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    claim_id, creative, position = _air(client, slots[0], "R1")
    jan = _close(client)
    assert jan["line_count"] == 1
    # A correction that re-issues the report id but keeps the play full.
    _correct(client, claim_id, "R1", "R1B", "played", creative, position)
    feb = _close(client)
    assert feb["bill_count"] == 0 and feb["line_count"] == 0
    # And a later real change still works against the original charge.
    _correct(client, claim_id, "R1B", "C1", "short_play", creative, position)
    mar = _close(client)
    reversal = mar["bills"][0]["lines"][0]
    assert reversal["kind"] == "reversal" and reversal["amount"] == -100


# ---------------------------------------------------------------------------
# Payments: idempotency, sweep order, prepayment
# ---------------------------------------------------------------------------


def test_payment_idempotency_and_conflict(client):
    _seed_world(client)
    first = _pay(client, "PAY-1", "ACME", 500)
    assert first["replayed"] is False and first["available_balance"] == 500
    again = _pay(client, "PAY-1", "ACME", 500)
    assert again["replayed"] is True and again["payment_id"] == first["payment_id"]
    conflict = client.post("/billing/payments", json={
        "serial_no": "PAY-1", "client_id": "ACME", "amount": 999})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "payment_serial_conflict"


def test_payment_before_billing_is_prepayment_then_swept_at_close(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    payment = _pay(client, "PAY-EARLY", "ACME", 150)
    assert payment["available_balance"] == 150  # no debt yet
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["prepayment"] == 150 and balance["outstanding"] == 0

    _air(client, slots[0], "R1")
    _close(client)
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 0
    detail = get_ok(client, "/billing/payments/by-serial/PAY-EARLY")
    assert detail["available_balance"] == 50
    apply = detail["allocations"][0]
    assert apply["kind"] == "apply" and apply["amount"] == 100


def test_sweep_uses_earliest_open_line_then_earliest_payment(client):
    contracts, slots = _seed_world(client, required_plays=3)
    for eid in ("E1", "E2", "E3"):
        _register_month(client, eid, "2026-01")
    _register_price(client, contracts["ACME"], 100)
    _air(client, slots[0], "R1")
    _air(client, slots[1], "R2")
    _close(client)  # two 100-cent lines
    _pay(client, "P1", "ACME", 150)
    _pay(client, "P2", "ACME", 100)
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 0       # both lines fully covered
    assert balance["prepayment"] == 50       # surplus stays as prepayment
    p1 = get_ok(client, "/billing/payments/by-serial/P1")
    p2 = get_ok(client, "/billing/payments/by-serial/P2")
    # P1 (arrival order) is fully spent first: 100 on line 1, 50 on line 2.
    assert p1["available_balance"] == 0
    assert [(a["line_no"], a["amount"]) for a in p1["allocations"]] == \
        [(1, 100), (2, 50)]
    # P2 only fills the remainder of the second line; the surplus is prepaid.
    assert p2["available_balance"] == 50
    assert [(a["line_no"], a["amount"]) for a in p2["allocations"]] == \
        [(2, 50)]


def test_reversal_releases_money_and_reapplies_to_next_open_line(client):
    """Old bill partially reversed: released money moves to a later charge,
    allocations on the untouched line are preserved, and the trail is kept."""
    contracts, slots = _seed_world(client, required_plays=3)
    for eid in ("E1", "E2", "E3"):
        _register_month(client, eid, "2026-01")
    _register_price(client, contracts["ACME"], 100)
    claim1, creative1, pos1 = _air(client, slots[0], "R1")
    _air(client, slots[1], "R2")
    jan = _close(client)  # lines 1 and 2, 200 cents total
    _pay(client, "P1", "ACME", 200)  # pays both lines in full
    assert get_ok(client, "/billing/clients/ACME/balance")["outstanding"] == 0

    # A third play is charged in February.
    _air(client, slots[2], "R3")
    feb = _close(client)
    feb_line = feb["bills"][0]["lines"][0]
    assert feb_line["amount"] == 100
    # No money yet: the new line is open.
    assert get_ok(client, "/billing/clients/ACME/balance")["outstanding"] == 100

    # The January line 1 is reversed (the play became a short play).
    _correct(client, claim1, "R1", "C1", "short_play", creative1, pos1)
    mar = _close(client)
    reversal = mar["bills"][0]["lines"][0]
    assert reversal["kind"] == "reversal" and reversal["amount"] == -100

    p1 = get_ok(client, "/billing/payments/by-serial/P1")
    kinds = [(a["kind"], a["amount"], a["line_no"], a["bill_month"])
             for a in p1["allocations"]]
    # Original applies, a release of line 1's money, then re-application onto
    # the February line.  Line 2's original allocation is untouched.
    assert ("apply", 100, 1, "2026-01") in kinds
    assert ("apply", 100, 2, "2026-01") in kinds
    assert ("release", 100, 1, "2026-03") in kinds
    assert ("apply", 100, 1, "2026-02") in kinds
    assert p1["available_balance"] == 0
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 0  # the released money covered the new debt

    # Original face remains queryable forever.
    original = get_ok(client, f"/billing/bills/{jan['bills'][0]['bill_id']}")
    assert original["total_amount"] == 200
    assert [line["status"] for line in original["lines"]] == \
        ["reversed", "active"]


def test_reversal_of_partly_paid_line_returns_only_the_paid_part(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    _air(client, slots[0], "R1")
    jan = _close(client)
    _pay(client, "P1", "ACME", 40)  # only 40 of the 100-cent line
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 60
    claim = get_ok(client, "/claims")
    claim_id = claim[0]["claim_id"]
    creative = claim[0]["items"][0]["creative_id"]
    _correct(client, claim_id, "R1", "C1", "not_played", creative)
    _close(client)
    p1 = get_ok(client, "/billing/payments/by-serial/P1")
    # The 40 cents is released and becomes prepayment; no open debt remains.
    assert p1["available_balance"] == 40
    balance = get_ok(client, "/billing/clients/ACME/balance")
    assert balance["outstanding"] == 0 and balance["prepayment"] == 40
    release = next(a for a in p1["allocations"] if a["kind"] == "release")
    assert release["amount"] == 40


def test_payment_traces_every_apply_and_release(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    _air(client, slots[0], "R1")
    _close(client)
    _pay(client, "P1", "ACME", 100)
    payment = get_ok(client, "/billing/payments/1")
    assert payment["serial_no"] == "P1"
    assert len(payment["allocations"]) == 1
    assert payment["allocations"][0]["reversed_line"] is False
    # Unknown serials and ids are 404.
    assert client.get("/billing/payments/by-serial/NOPE").status_code == 404
    assert client.get("/billing/payments/999").status_code == 404


# ---------------------------------------------------------------------------
# Persistence across a restart
# ---------------------------------------------------------------------------


def test_bills_and_allocations_survive_a_restart(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    db_path = str(tmp_path / "persist.db")
    app = create_app(db_path)
    with TestClient(app) as client:
        contracts, slots = _seed_world(client)
        _register_month(client, "E1", "2026-01")
        _register_price(client, contracts["ACME"], 100)
        claim_id, creative, position = _air(client, slots[0], "R1")
        _close(client)
        _pay(client, "P1", "ACME", 60)
        _correct(client, claim_id, "R1", "C1", "short_play", creative, position)
        _close(client)  # 2026-02: reversal releases the 60 cents
    app.state.db.close()

    # A brand-new process/connection opens the same database: every document
    # and the full application/release trail must still be there.
    app2 = create_app(db_path)
    with TestClient(app2) as client:
        periods = get_ok(client, "/billing/periods")
        assert [p["billing_month"] for p in periods] == ["2026-01", "2026-02"]
        bills = get_ok(client, "/billing/bills")
        assert [bill["total_amount"] for bill in bills] == [100, -100]
        payment = get_ok(client, "/billing/payments/by-serial/P1")
        assert payment["available_balance"] == 60  # released, now prepayment
        assert [a["kind"] for a in payment["allocations"]] == \
            ["apply", "release"]
        balance = get_ok(client, "/billing/clients/ACME/balance")
        assert balance["outstanding"] == 0 and balance["prepayment"] == 60
        # Re-closing an old month still returns the original immutable result.
        replay = _close(client, month="2026-01")
        assert replay["replayed"] is True
        assert replay["bills"][0]["total_amount"] == 100
    app2.state.db.close()


# ---------------------------------------------------------------------------
# Multiple advertisers and concurrency
# ---------------------------------------------------------------------------


def test_bills_are_per_advertiser_and_clients_never_mix(client):
    contracts, slots = _seed_world(client)
    _register_month(client, "E1", "2026-01")
    _register_price(client, contracts["ACME"], 100)
    _register_price(client, contracts["GLOBEX"], 200)
    _air(client, slots[0], "R1")  # planner books the higher-priority ACME
    closed = _close(client)
    clients = {bill["client_id"] for bill in closed["bills"]}
    assert clients == {"ACME"}
    # GLOBEX has a contract but no debt and no payment: it is a known client.
    balance = get_ok(client, "/billing/clients/GLOBEX/balance")
    assert balance["outstanding"] == 0 and balance["prepayment"] == 0
    assert client.get("/billing/clients/UNKNOWN/balance").status_code == 404


def test_concurrent_close_payment_and_correction_are_serialisable(client):
    contracts, slots = _seed_world(client, required_plays=3)
    for eid in ("E1", "E2", "E3"):
        _register_month(client, eid, "2026-01")
    _register_price(client, contracts["ACME"], 100)
    claim1, creative1, pos1 = _air(client, slots[0], "R1")
    _air(client, slots[1], "R2")

    errors: list[Exception] = []

    def worker_close():
        try:
            _close(client)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    def worker_pay():
        try:
            _pay(client, "P-CONC", "ACME", 200)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def worker_correct():
        try:
            _correct(client, claim1, "R1", "C-CONC", "short_play",
                     creative1, pos1)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker_close),
               threading.Thread(target=worker_pay),
               threading.Thread(target=worker_correct)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors

    # Drive the remaining months to a fixed point; invariants must hold
    # regardless of which serial order the threads happened to take.
    _close(client)  # 2026-02: reversal if the correction missed the first close
    payments = get_ok(client, "/billing/payments")
    assert len(payments) == 1
    payment = payments[0]
    # Money is conserved: amount still owned by the advertiser as either an
    # allocation or an available (prepayment) balance.
    allocated = sum(a["amount"] for a in payment["allocations"]
                    if a["kind"] == "apply")
    released = sum(a["amount"] for a in payment["allocations"]
                   if a["kind"] == "release")
    assert payment["amount"] == allocated - released + payment["available_balance"]
    balance = get_ok(client, "/billing/clients/ACME/balance")
    # Two plays aired (200); at most one survives as an open charge, so the
    # advertiser's remaining position is always exactly one 100-cent unit.
    assert balance["outstanding"] + balance["prepayment"] == 100
