"""Cross-check the MILP planner against exhaustive enumeration.

The brief allows exact enumeration because the problem is tiny; this test
holds the MILP to that standard on random small instances.  It checks the
whole lexicographic objective vector, not just a weighted sum.
"""

from __future__ import annotations

import itertools
import random

from app.planner import (
    ContractSpec,
    CreativeSpec,
    SlotSpec,
    solve_lexicographic,
)


def brute_force(slots, contracts, creatives):
    tiers = sorted({c.priority for c in contracts}, reverse=True)
    options = []
    for slot in slots:
        fits = [c for c in creatives if c.duration_seconds <= slot.capacity_seconds]
        valid: list[tuple] = [()]
        for size in range(1, min(slot.max_items, len(fits)) + 1):
            for combo in itertools.combinations(fits, size):
                if sum(c.duration_seconds for c in combo) > slot.capacity_seconds:
                    continue
                clients = [c.client_id for c in combo]
                cats = [c.category for c in combo]
                if len(set(clients)) != len(clients) or len(set(cats)) != len(cats):
                    continue
                valid.append(combo)
        options.append(valid)

    best = None
    for choice in itertools.product(*options):
        entries = []
        for slot_index, combo in enumerate(choice):
            for creative in combo:
                allowed = [
                    k for k in contracts
                    if creative.client_id == k.client_id
                    and slots[slot_index].episode_id in k.episode_ids
                    and (not k.creative_ids or creative.id in k.creative_ids)
                ]
                entries.append((slot_index, allowed))

        counts = {k.id: 0 for k in contracts}
        per_episode = {k.id: {e: 0 for e in k.episode_ids} for k in contracts}

        def walk(i: int) -> None:
            nonlocal best
            if i == len(entries):
                score = tuple(
                    sum(counts[k.id] for k in contracts if k.priority == t)
                    for t in tiers
                )
                if best is None or score > best:
                    best = score
                return
            slot_index, allowed = entries[i]
            walk(i + 1)  # leave this item unscheduled
            episode = slots[slot_index].episode_id
            for contract in allowed:
                if counts[contract.id] + 1 > contract.remaining_total:
                    continue
                if per_episode[contract.id][episode] + 1 > contract.remaining_per_episode.get(episode, 0):
                    continue
                counts[contract.id] += 1
                per_episode[contract.id][episode] += 1
                walk(i + 1)
                counts[contract.id] -= 1
                per_episode[contract.id][episode] -= 1

        walk(0)
    return best if best is not None else tuple(0 for _ in tiers)


def random_instance(rng):
    slots = [
        SlotSpec(f"S{i}", f"E{i // 2}", rng.choice([30, 40, 60]), rng.choice([1, 2]))
        for i in range(3)
    ]
    creatives = [
        CreativeSpec(f"c{i}", f"C{i % 2}", f"cat{i % 2}", rng.choice([10, 20, 30]))
        for i in range(3)
    ]
    contracts = [
        ContractSpec(
            f"K{i}", f"C{i % 2}", rng.choice([1, 2]),
            frozenset({"E0", "E1"}), frozenset(),
            rng.randint(1, 3), {"E0": 2, "E1": 2},
        )
        for i in range(2)
    ]
    return slots, contracts, creatives


def test_milp_matches_exhaustive_enumeration():
    rng = random.Random(3)
    for _ in range(40):
        slots, contracts, creatives = random_instance(rng)
        tiers = sorted({c.priority for c in contracts}, reverse=True)
        result = solve_lexicographic(slots, contracts, creatives)
        got = tuple(
            sum(result.planned_per_contract.get(k.id, 0)
                for k in contracts if k.priority == t)
            for t in tiers
        )
        assert got == brute_force(slots, contracts, creatives)

        # And the plan it emits is itself feasible under the hard rules.
        for slot in slots:
            placed = [
                next(c for c in creatives if c.id == p.creative_id)
                for p in result.placements if p.slot_id == slot.id
            ]
            assert sum(c.duration_seconds for c in placed) <= slot.capacity_seconds
            assert len(placed) <= slot.max_items
            assert len({c.client_id for c in placed}) == len(placed)
            assert len({c.category for c in placed}) == len(placed)
