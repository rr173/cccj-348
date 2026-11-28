# Ad-break planning service

A small FastAPI + SQLite service that plans advertising breaks against
contracted **play counts**. A play is settled by what the player reports it
actually broadcast — being queued in a plan is not a play. No audio is handled
and no money moves here.

## Model

| Entity | Meaning |
| --- | --- |
| Episode | A programme episode, ordered by `position` within a season. |
| Slot | An ad break inside an episode: integer `capacity_seconds` and `max_items`. |
| Creative | Fixed integer `duration_seconds`, a `client_id`, and one exclusive `exclusive_category`. |
| Contract | A client's commitment: `required_plays` over a set of `episode_ids`, a `per_episode_cap`, a `priority`, and optionally a whitelist of its own creatives. |

Rules enforced everywhere:

* **Party & category exclusivity** — a break never holds two creatives of the
  same client, nor two of the same exclusive category.
* **Integer seconds, count-based settlement** — capacity is seconds; a
  contract is fulfilled by *number of plays*, never by seconds.
* **Priority is lexicographic** — plans first maximise deliverable plays for
  the highest-priority tier, then the next tier, and so on. Within a tier any
  split that reaches the same total is allowed.
* **Never over-deliver** — no contract is planned beyond
  `required − already played − already reserved`.

## Planning

`POST /plans` builds a plan over every still-plannable break:

* Breaks with a **live claim** are untouched: their items and capacity are
  fixed and their creative/client/category stay reserved.
* Demand already **played** or sitting in an unreported claim is subtracted
  before planning, so the same commitment is never sold twice.
* The core (`app/planner.py`) is a pure binary integer program solved by
  SciPy's HiGHS MILP, one solve per priority tier, with each tier's optimum
  pinned before moving down. It is exact; at 10 contracts × 6 episodes × 3
  breaks it solves in under a second.
* If a commitment can no longer be met, the plan still returns the optimal
  feasible remainder and reports the **per-contract gap**, plus
  `attainable_max` (best case if that contract had every free break to
  itself) and an `impossible` flag. It never claims success it cannot deliver.
* Plans are revised. A new plan supersedes old ones: unclaimed old
  allocations are simply not carried over, and old plans can no longer be
  claimed.

## Claims, reports, corrections

* `POST /plans/{id}/claims` — the player takes **whole segments** (optionally a
  subset). Claiming is all-or-nothing; a slot that is already locked yields
  `409 slot_locked` and nothing is written.
* `POST /claims/{id}/reports` — one item per position, each `played`,
  `short_play`, or `not_played`. Only `played` counts. A `short_play` consumes
  the creative's original seconds and cannot be topped up in the same break.
  Report ids are idempotent; a second distinct report for the same claim is
  rejected (use a correction).
* `POST /claims/{id}/corrections` — must `supersedes_report_id` the latest
  report and give a `reason`. The corrected outcomes replace the effective
  facts; the earlier report and its facts stay in history with
  `superseded_by_report`. Changing a `played` to `short_play` restores the
  contract's remaining demand but **cannot** re-open the break or auto-replay
  it.
* `POST /claims/{id}/return` — releases a segment only if the whole segment is
  returned **and** it has no broadcast fact (not even a short play). A released
  slot becomes plannable again. If a late report later shows the released
  segment did air, the slot is re-locked; if it has already been re-sold, the
  report is refused with `409 slot_already_resold` rather than double-selling
  the same seconds.

## Endpoints

| Method & path | Purpose |
| --- | --- |
| `POST /episodes`, `GET /episodes`, `POST /episodes/{id}/status?status=closed` | Season/episode catalogue |
| `POST /slots`, `GET /slots` | Ad breaks |
| `POST /creatives`, `GET /creatives` | Catalogue |
| `POST /contracts`, `GET /contracts` | Commitments |
| `POST /plans`, `GET /plans`, `GET /plans/{id}` | Plan and replan |
| `POST /plans/{id}/claims`, `GET /claims`, `GET /claims/{id}` | Player segment claims |
| `POST /claims/{id}/reports`, `GET /claims/{id}/reports` | Playback reports |
| `POST /claims/{id}/corrections` | Late corrections (audited) |
| `POST /claims/{id}/return` | Return/release a whole segment |
| `GET /facts?contract_id=&claim_id=` | Effective broadcast facts |
| `GET /status` | Commitment, achieved, planned and gap per contract |
| `GET /audit?entity=&entity_id=` | Operator/player audit trail |

Interactive docs at `/docs`.

## Run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# demo (self-contained, re-runnable, prints each step)
.venv/bin/python -m examples.demo

# tests
.venv/bin/pytest -q

# server
ADPLAN_DB=./data/adplan.db .venv/bin/python -m uvicorn app.main:create_app --factory --port 8000
```

## The re-runnable case (`examples/demo.py`)

1. High-priority `KH` (exclusive `autos`, one play per episode) takes the
   single-item break `E2-A`; low-priority `KL` is squeezed out of `E2` but the
   plan still meets both contracts.
2. The player claims `E1-A` and reports both spots as fully played.
3. A late correction says `KL`'s spot actually aired 12 of 30 seconds. The play
   is withdrawn, `KL`'s demand returns, and `E1-A` stays locked and unplayed.
4. Re-planning places the make-up in **later** episodes. A claim against the
   superseded plan is refused.
5. A live segment is claimed; the next plan leaves it alone; re-claiming it is
   refused. The rest is claimed and reported; both contracts finish at 3/3
   with no gap.

The demo also covers duplicate-report idempotency and the audit trail
(`claim → report → correct → return`).
