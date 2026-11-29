"""Re-runnable two-month advertiser billing and payment reconciliation demo.

The story
---------
Advertiser ``ACME`` owns contract ``K-ACME`` (100 cents per complete full
play).  Three issues each carry one break ``E1-A``/``E2-A``/``E3-A``, all
attributed to billing month ``2026-01``; the unit price and the attribution
months are registered once and stay fixed.

* **January close** - E1-A and E2-A aired fully, so bill B/1 carries two
  100-cent charge lines (200 cents).  Payment ``PAY-ACME-1`` of 200 cents
  arrives and is applied line by line: line 1 takes 100, line 2 takes 100.
* **February** - a late correction proves E1-A was actually a *short play*.
  E3-A airs fully and is reported late.  The February bill B/2 holds the fee
  changes: a full -100 reversal of B/1 line 1 (naming the bill and line it
  reverses) and a new +100 charge for the E3-A full play.
* **Re-application** - the reversal releases B/1 line 1's 100 cents back to
  the original payment's available balance; the sweep immediately re-applies
  that same money to the new February charge.  The allocation on B/1 line 2
  is untouched.  The original bill B/1 is still on file with its original
  lines and its original 200-cent total.
* **March** - E1-A is corrected back to a full play and is charged again;
  a mere report-id replacement with the full-play state unchanged produces no
  fee change.  A later payment covers that last charge and its surplus is
  held as prepayment.

Run:
    python -m examples.billing_demo                # scratch database
    python -m examples.billing_demo /tmp/my.db     # explicit DB path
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


def _check(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")
    print(f"  ok  {label} = {actual}")


def _air(client, slot_id, report_id, outcome="played"):
    plan = _ok(client.post("/plans"))
    claim = _ok(client.post(f"/plans/{plan['plan_id']}/claims",
                            json={"slot_ids": [slot_id]}))[0]
    _ok(client.post(f"/claims/{claim['claim_id']}/reports", json={
        "claim_id": claim["claim_id"], "report_id": report_id,
        "items": [{"creative_id": item["creative_id"],
                   "position": item["position"], "outcome": outcome}
                  for item in claim["items"]]}))
    return claim


def _correct(client, claim, supersedes, correction_id, outcome):
    item = claim["items"][0]
    return _ok(client.post(f"/claims/{claim['claim_id']}/corrections", json={
        "supersedes_report_id": supersedes,
        "correction_id": correction_id,
        "reason": "master control reconciliation",
        "items": [{"creative_id": item["creative_id"],
                   "position": item["position"], "outcome": outcome}]}))


def run(db_path: str | None = None, verbose: bool = True) -> dict:
    path = db_path or tempfile.mktemp(prefix="adplan-billing-", suffix=".db")
    if os.path.exists(path):
        os.remove(path)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)

    app = create_app(path)
    client = TestClient(app)
    say = print if verbose else (lambda *a, **k: None)

    say("=" * 78)
    say("STEP 0  catalogue: three issues, one break each, contract K-ACME")
    say("=" * 78)
    for eid, pos in (("E1", 0), ("E2", 1), ("E3", 2)):
        _ok(client.post("/episodes",
                        json={"id": eid, "season_id": "S1", "position": pos}))
        _ok(client.post("/slots", json={
            "id": f"{eid}-A", "episode_id": eid, "position": 0,
            "capacity_seconds": 30, "max_items": 1}))
    _ok(client.post("/creatives", json={
        "id": "C-ACME", "client_id": "ACME", "exclusive_category": "autos",
        "duration_seconds": 30}))
    _ok(client.post("/contracts", json={
        "id": "K-ACME", "client_id": "ACME", "priority": 10,
        "required_plays": 3, "per_episode_cap": 1,
        "episode_ids": ["E1", "E2", "E3"], "creative_ids": ["C-ACME"]}))

    say("\nSTEP 1  fixed registrations: attribution months + unit price")
    for eid in ("E1", "E2", "E3"):
        _ok(client.post(f"/billing/episodes/{eid}/month",
                        json={"billing_month": "2026-01"}))
    _ok(client.post("/billing/contracts/K-ACME/price",
                    json={"unit_price": 100}))
    # Re-sending the same registration is an idempotent replay; a different
    # value is refused because both registrations are fixed once made.
    replay = _ok(client.post("/billing/episodes/E1/month",
                             json={"billing_month": "2026-01"}))
    _check("month re-send is replay", replay["replayed"], True)
    conflict = client.post("/billing/contracts/K-ACME/price",
                           json={"unit_price": 200})
    _check("price change refused", conflict.json()["error"]["code"],
           "contract_price_conflict")

    say("\nSTEP 2  E1-A and E2-A air fully (E3-A stays unbooked for now)")
    claim_e1 = _air(client, "E1-A", "R-E1")
    _air(client, "E2-A", "R-E2")
    jan = _ok(client.post("/billing/close", json=None))
    _check("first close month", jan["billing_month"], "2026-01")
    bill1 = jan["bills"][0]
    _check("bill B/1 total", bill1["total_amount"], 200)
    _check("bill B/1 line kinds",
           [line["kind"] for line in bill1["lines"]],
           ["charge", "charge"])
    _check("bill B/1 line months",
           [line["billing_month"] for line in bill1["lines"]],
           ["2026-01", "2026-01"])
    say("  bill B/1 lines (each locates the fact and report it booked from):")
    for line in bill1["lines"]:
        say(f"    #{line['line_no']} {line['kind']:<7} {line['amount']:>4} "
            f"claim={line['claim_id']} pos={line['claim_item_position']} "
            f"fact={line['fact_id']} report={line['report_id']}")

    say("\nSTEP 3  payment PAY-ACME-1 of 200 cents is applied line by line")
    pay1 = _ok(client.post("/billing/payments", json={
        "serial_no": "PAY-ACME-1", "client_id": "ACME", "amount": 200}))
    _check("payment fully allocated", pay1["available_balance"], 0)
    _check("applications in line order",
           [(a["line_no"], a["amount"]) for a in pay1["allocations"]],
           [(1, 100), (2, 100)])
    balance = _ok(client.get("/billing/clients/ACME/balance"))
    _check("ACME outstanding after payment", balance["outstanding"], 0)
    # Same serial, same content returns the original record; other content 409.
    again = _ok(client.post("/billing/payments", json={
        "serial_no": "PAY-ACME-1", "client_id": "ACME", "amount": 200}))
    _check("payment re-send is replay", again["replayed"], True)
    bad = client.post("/billing/payments", json={
        "serial_no": "PAY-ACME-1", "client_id": "ACME", "amount": 1})
    _check("payment serial conflict", bad.json()["error"]["code"],
           "payment_serial_conflict")

    say("\nSTEP 4  February: E1-A becomes a short play; E3-A airs fully")
    _correct(client, claim_e1, "R-E1", "C-E1-SHORT", "short_play")
    _air(client, "E3-A", "R-E3-FULL")
    feb = _ok(client.post("/billing/close", json=None))
    _check("second close month", feb["billing_month"], "2026-02")
    bill2 = feb["bills"][0]
    reversal, recharge = bill2["lines"]
    say("  bill B/2 fee changes:")
    for line in bill2["lines"]:
        ref = (f"reverses bill #{line['reversed_bill_id']} line "
               f"#{line['reversed_line_no']}"
               if line["kind"] == "reversal" else "new full-play charge")
        say(f"    #{line['line_no']} {line['kind']:<8} {line['amount']:>5}  "
            f"{ref}  report={line['report_id']}")
    _check("reversal kind", reversal["kind"], "reversal")
    _check("full reversal amount", reversal["amount"], -100)
    _check("reversal names the original bill",
           reversal["reversed_bill_id"], bill1["bill_id"])
    _check("reversal names the original line", reversal["reversed_line_no"], 1)
    _check("re-charge kind", recharge["kind"], "charge")
    _check("re-charge amount", recharge["amount"], 100)
    _check("bill B/2 signed total", bill2["total_amount"], 0)

    say("\nSTEP 5  the original payment's money is released and re-applied")
    detail = _ok(client.get("/billing/payments/by-serial/PAY-ACME-1"))
    trail = [(a["kind"], a["amount"], a["bill_month"], a["line_no"])
             for a in detail["allocations"]]
    say("  PAY-ACME-1 trail (kind, cents, bill month, line no):")
    for entry in trail:
        say(f"    {entry}")
    _check("apply on B/1 line 1 kept in history",
           ("apply", 100, "2026-01", 1) in trail, True)
    _check("apply on B/1 line 2 never moved",
           ("apply", 100, "2026-01", 2) in trail, True)
    _check("B/1 line 1 money released",
           ("release", 100, "2026-02", 1) in trail, True)
    _check("released money re-applied to the February charge",
           ("apply", 100, "2026-02", 2) in trail, True)
    _check("payment ends with no spare balance",
           detail["available_balance"], 0)
    balance = _ok(client.get("/billing/clients/ACME/balance"))
    _check("ACME outstanding after re-application", balance["outstanding"], 0)

    say("\nSTEP 6  the original bill face is preserved and still queryable")
    original = _ok(client.get(f"/billing/bills/{bill1['bill_id']}"))
    _check("original total preserved", original["total_amount"], 200)
    _check("original line statuses",
           [line["status"] for line in original["lines"]],
           ["reversed", "active"])
    _check("original line amounts untouched",
           [line["amount"] for line in original["lines"]], [100, 100])

    say("\nSTEP 7  March: correction back to full re-charges; report-id-only "
        "change is silent")
    _correct(client, claim_e1, "C-E1-SHORT", "C-E1-FULL", "played")
    # A further correction that only swaps the report id while staying full.
    _correct(client, claim_e1, "C-E1-FULL", "C-E1-FULL-R2", "played")
    mar = _ok(client.post("/billing/close", json=None))
    _check("third close month", mar["billing_month"], "2026-03")
    march_line = mar["bills"][0]["lines"][0]
    _check("re-charged after correction back to full",
           (march_line["kind"], march_line["amount"]), ("charge", 100))
    _check("new line points at the latest report",
           march_line["report_id"], "C-E1-FULL-R2")
    # One more close with nothing changed must produce an empty bill set.
    apr = _ok(client.post("/billing/close", json=None))
    _check("April empty close", (apr["billing_month"], apr["bill_count"]),
           ("2026-04", 0))

    say("\nSTEP 8  a payment covers the March debt and the surplus is "
        "prepayment; re-closing a month replays the original result")
    surplus = _ok(client.post("/billing/payments", json={
        "serial_no": "PAY-ACME-2", "client_id": "ACME", "amount": 200}))
    _check("100 applied, 100 left available",
           surplus["available_balance"], 100)
    _check("the payment first cleared the March charge",
           [(a["bill_month"], a["line_no"], a["amount"])
            for a in surplus["allocations"]],
           [("2026-03", 1, 100)])
    balance = _ok(client.get("/billing/clients/ACME/balance"))
    _check("ACME prepayment", balance["prepayment"], 100)
    replayed = _ok(client.post("/billing/close",
                               json={"billing_month": "2026-02"}))
    _check("re-close returns the original period",
           (replayed["replayed"], replayed["bill_count"],
            replayed["line_count"]),
           (True, feb["bill_count"], feb["line_count"]))

    say("\nSTEP 9  final reconciliation summary")
    periods = _ok(client.get("/billing/periods"))
    for period in periods:
        say(f"  {period['billing_month']}: {period['bill_count']} bill(s), "
            f"{period['line_count']} line(s)")
    payments = _ok(client.get("/billing/payments"))
    for payment in payments:
        say(f"  {payment['serial_no']}: amount={payment['amount']} "
            f"available={payment['available_balance']} "
            f"moves={len(payment['allocations'])}")
    balance = _ok(client.get("/billing/clients/ACME/balance"))
    say(f"  ACME: outstanding={balance['outstanding']} "
        f"prepayment={balance['prepayment']}")
    _check("final outstanding", balance["outstanding"], 0)
    _check("final prepayment", balance["prepayment"], 100)

    say("\nRESULT  old bill partially reversed on its face, the original "
        "payment was released and re-applied to the new charge, and every "
        "original bill and line is still on file.")
    app.state.db.close()
    return {"db_path": path, "bill_1": bill1, "bill_2": bill2,
            "periods": periods, "payments": payments, "balance": balance}


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg is None:
        arg = tempfile.mktemp(prefix="adplan-billing-", suffix=".db")
    run(arg)
