"""The promised re-runnable case is part of the test suite."""

from examples.demo import run


def test_demo_case_runs_and_settles_by_actual_broadcast(tmp_path):
    findings = run(str(tmp_path / "demo.db"), verbose=False)
    assert findings["squeezed_slot"] == "E2-A"
    assert findings["final"] == {
        "KH": {"required": 3, "played": 3, "gap": 0},
        "KL": {"required": 3, "played": 3, "gap": 0},
    }
    assert findings["plan_revisions"] == [1, 2, 3, 4]


def test_stop_demo_case_runs(tmp_path):
    from examples.stop_demo import run as run_stop

    findings = run_stop(str(tmp_path / "stop_demo.db"), verbose=False)
    assert findings["stop_order_id"] == 1
    assert findings["recall"]["creative_id"] == "L2"
    assert findings["recall"]["slot_id"] != "E1-A"
    assert findings["final"] == {
        "KH": {"required": 1, "played": 1, "gap": 0},
        "KL": {"required": 1, "played": 1, "gap": 0},
    }


def test_billing_demo_case_runs(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from examples.billing_demo import run as run_billing

    db_path = str(tmp_path / "billing_demo.db")
    findings = run_billing(db_path, verbose=False)
    # The January bill keeps its original amount; its first line is now
    # reversed while the second line stays active.
    assert findings["bill_1"]["total_amount"] == 200
    app = create_app(db_path)
    with TestClient(app) as client:
        original = client.get(
            f"/billing/bills/{findings['bill_1']['bill_id']}").json()
        assert original["total_amount"] == 200
        assert [line["status"] for line in original["lines"]] == \
            ["reversed", "active"]
    app.state.db.close()
    # The February bill names the reversed bill/line and nets to zero.
    reversal, recharge = findings["bill_2"]["lines"]
    assert reversal["kind"] == "reversal" and reversal["amount"] == -100
    assert reversal["reversed_bill_id"] == findings["bill_1"]["bill_id"]
    assert reversal["reversed_line_no"] == 1
    assert recharge["kind"] == "charge" and recharge["amount"] == 100
    # Four monthly closes including one empty month.
    assert [p["billing_month"] for p in findings["periods"]] == \
        ["2026-01", "2026-02", "2026-03", "2026-04"]
    assert findings["balance"] == {
        "client_id": "ACME", "outstanding": 0, "prepayment": 100,
        "open_line_count": 3, "payment_count": 2}
