"""Planner unit tests: the pure MILP core, independent of HTTP/DB."""

from __future__ import annotations

from app.planner import (
    ContractSpec,
    CreativeSpec,
    SlotSpec,
    max_additional_for_contract,
    solve_lexicographic,
)


def slots(*specs):
    return [SlotSpec(*spec) for spec in specs]


def creatives(*specs):
    return [CreativeSpec(*spec) for spec in specs]


def contract(cid, client, priority, required, per_episode, episodes, creatives_=()):
    return ContractSpec(
        id=cid,
        client_id=client,
        priority=priority,
        episode_ids=frozenset(episodes),
        creative_ids=frozenset(creatives_),
        remaining_total=required,
        remaining_per_episode={e: per_episode for e in episodes},
    )


def test_priority_tier_gets_score_first():
    """Priority 100 beats priority 10 even when the low tier is 'cheaper'."""
    result = solve_lexicographic(
        slots(("A", "E1", 30, 1)),
        [
            contract("high", "H", 100, 1, 1, ["E1"], ["h"]),
            contract("low", "L", 10, 5, 5, ["E1"], ["l"]),
        ],
        creatives(("h", "H", "autos", 30), ("l", "L", "travel", 30)),
    )
    assert result.tier_totals[100] == 1
    assert result.tier_totals[10] == 0
    assert {p.contract_id for p in result.placements} == {"high"}


def test_client_and_category_exclusivity_per_break():
    result = solve_lexicographic(
        slots(("A", "E1", 120, 4)),
        [contract("k", "C", 1, 4, 4, ["E1"])],
        creatives(
            ("c1", "C", "autos", 10),
            ("c2", "C", "travel", 10),
        ),
    )
    # one creative per client per break: only one of the two can run
    assert result.planned_per_contract["k"] == 1


def test_category_exclusivity_blocks_same_category_from_other_client():
    result = solve_lexicographic(
        slots(("A", "E1", 120, 4)),
        [
            contract("k1", "C1", 2, 1, 1, ["E1"], ["a"]),
            contract("k2", "C2", 1, 1, 1, ["E1"], ["b"]),
        ],
        creatives(("a", "C1", "autos", 10), ("b", "C2", "autos", 10)),
    )
    assert result.planned_per_contract["k1"] == 1
    assert "k2" not in result.planned_per_contract


def test_capacity_is_integer_seconds_and_not_a_fraction_of_a_play():
    result = solve_lexicographic(
        slots(("A", "E1", 59, 4)),
        [contract("k", "C", 1, 3, 3, ["E1"])],
        creatives(("c", "C", "autos", 30)),
    )
    assert result.planned_per_contract["k"] == 1  # 2 * 30 > 59


def test_per_episode_cap_and_episode_scope():
    result = solve_lexicographic(
        slots(("A", "E1", 60, 2), ("B", "E1", 60, 2), ("C", "E2", 60, 2)),
        [
            contract("k", "C", 1, 3, 1, ["E1"]),
            contract("other", "D", 1, 5, 5, ["E2"], ["d"]),
        ],
        creatives(("c", "C", "autos", 30), ("d", "D", "travel", 30)),
    )
    # only E1 is in scope, and at most one play per episode
    assert result.planned_per_contract["k"] == 1
    assert result.planned_per_contract["other"] == 1


def test_remaining_demand_caps_planned_plays():
    result = solve_lexicographic(
        slots(*[(f"S{i}", "E1", 600, 20) for i in range(5)]),
        [contract("k", "C", 1, 2, 99, ["E1"])],
        creatives(("c", "C", "autos", 10)),
    )
    assert result.planned_per_contract["k"] == 2


def test_lexicographic_not_weighted_sum_across_tiers():
    """The high tier is maxed even if that zeroes the low tier.

    Two one-item breaks, both tiers want two plays.  A weighted-sum solver
    could happily split them 1/1; lexicographic must give the high tier both.
    """
    result = solve_lexicographic(
        slots(("A", "E1", 60, 1), ("B", "E1", 60, 1)),
        [
            contract("high", "H", 100, 2, 2, ["E1"], ["h"]),
            contract("low", "L", 10, 2, 2, ["E1"], ["l"]),
        ],
        creatives(("h", "H", "autos", 30), ("l", "L", "travel", 30)),
    )
    assert result.tier_totals[100] == 2
    assert result.tier_totals[10] == 0
    assert {p.contract_id for p in result.placements} == {"high"}


def test_empty_slot_set_and_zero_demand():
    result = solve_lexicographic([], [contract("k", "C", 1, 0, 0, [])], [])
    assert result.placements == []
    assert result.objective_value == 0


def test_max_additional_ignores_other_contracts():
    slots_ = slots(("A", "E1", 30, 1))
    low = contract("low", "L", 1, 5, 5, ["E1"], ["l"])
    alone = max_additional_for_contract(
        slots_, low, creatives(("h", "H", "autos", 30), ("l", "L", "travel", 30))
    )
    assert alone == 1


def test_solution_is_deterministic():
    def run():
        return solve_lexicographic(
            slots(("A", "E1", 90, 3), ("B", "E1", 90, 3)),
            [contract("k", "C", 1, 6, 6, ["E1"])],
            creatives(("c1", "C", "x", 10), ("c2", "C", "y", 20)),
        )
    first, second = run(), run()
    assert first.placements == second.placements


def test_impossible_contract_does_not_block_feasibility():
    result = solve_lexicographic(
        slots(("A", "E1", 30, 1)),
        [
            contract("big", "B", 100, 99, 99, ["E1"], ["b"]),
            contract("small", "S", 1, 1, 1, ["E1"], ["s"]),
        ],
        creatives(("b", "B", "autos", 30), ("s", "S", "travel", 30)),
    )
    assert result.planned_per_contract["big"] == 1
