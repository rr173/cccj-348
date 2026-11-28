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
