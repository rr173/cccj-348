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
