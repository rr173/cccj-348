# Ad-break planning and affiliate settlement service

A small FastAPI + SQLite service that plans advertising breaks against
contracted **play counts**, settles plays against what the player reports it
actually broadcast, computes the network's **revenue share** owed to the
affiliate stations that air the programmes, and requests **payouts on behalf**
through a separate simulated payout party. No audio is handled and no real
money moves.

## Model

| Entity | Meaning |
| --- | --- |
| Episode | A programme episode, ordered by `position` within a season. |
| Slot | An ad break inside an episode: integer `capacity_seconds` and `max_items`. |
| Creative | Fixed integer `duration_seconds`, a `client_id`, and one exclusive `exclusive_category`. |
| Contract | A client's commitment: `required_plays` over a set of `episode_ids`, a `per_episode_cap`, a `priority`, and optionally a whitelist of its own creatives. |
| Share contract | A fixed integer-cent share per counted full play, registered once per contract, capped at `committed_plays`. |
| Share station | The station that receives a contract's share for one bookable episode. The same episode can pay different stations under different contracts. |
| Payout | A payout-on-behalf order keyed by an operator `request_no` and a remote `remote_order_no`. |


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
| `POST /stop-orders`, `GET /stop-orders`, `GET /stop-orders/{id}` | Withdrawal orders (撤播单) |
| `GET /stop-orders/{id}/positions`, `GET /stop-orders/positions`, `GET /stop-orders/pending-positions` | Affected positions, their last outcome / what still awaits the player |
| `POST /stop-orders/{id}/confirmations` | Player confirms positions never aired and were taken off the playlist |
| `POST /stop-orders/{id}/recall`, `POST /stop-orders/recall` | Re-plan the freed demand (one order / all orders) |
| `GET /status` | Commitment, achieved, planned and gap per contract |
| `GET /audit?entity=&entity_id=` | Operator/player audit trail |
| `POST /share/contracts` | Register fixed per-play share and commitment cap |
| `POST /share/stations` | Register the receiving station for a contract × episode |
| `POST /share/recompute`, `GET /share/runs` | Recompute shares / inspect append-only runs |
| `GET /share/entries?contract_id=&station_id=&include_obsolete=` | Counted plays, each traced to a fact |
| `GET /share/stations/balances` | Per-station accrued/paid/in-flight/receivable/deductible |
| `GET /share/stations/{id}/ledger` | A station's balance plus its locating detail |
| `POST /payouts`, `GET /payouts`, `GET /payouts/{id}` | Payout requests and orders |
| `POST /payouts/{id}/query` | Ask the payout party for the order's result |
| `GET /payouts/by-request/{request_no}`, `POST .../replay` | Find the original order / resend under its remote order number |
| `POST /billing/episodes/{id}/month` | Back-fill an issue's fixed attribution month (YYYY-MM) |
| `POST /billing/contracts/{id}/price` | Register a contract's fixed unit price (positive integer cents) |
| `POST /billing/close` | Close the next natural month, network-wide (or replay a closed one) |
| `GET /billing/periods`, `GET /billing/bills`, `GET /billing/bills/{id}` | Monthly closes and their immutable bills/lines |
| `GET /billing/clients/{id}/balance` | An advertiser's current outstanding amount and prepayment |
| `POST /billing/payments`, `GET /billing/payments`, `GET /billing/payments/{id}` | Register payments and inspect their application trail |
| `GET /billing/payments/by-serial/{serial_no}` | Look a payment up by its unique serial number |

Interactive docs at `/docs`.

## Revenue share

* `POST /share/contracts` registers a contract's share once.  The amount is a
  **positive integer number of cents** paid for every counted full play, and
  at most `committed_plays` plays are ever paid for that contract.  The terms
  are fixed afterwards; re-registering returns `409 share_contract_exists`.
* `POST /share/stations` registers, for each bookable episode, the station
  that receives the share when a counted play airs in that episode.  The same
  episode may therefore pay different stations under different contracts.
  Registration is per (contract, episode) and cannot be changed once set.
* Both endpoints can be called **after** the broadcasts happened.  Existing
  effective full plays are picked up (back-fill); nothing has to re-air.
* The counted plays are the first `committed_plays` of the currently
  effective full plays in the total order
  **episode position, episode id, slot position, slot id, claim id, in-segment
  position**.  Each counted play pays the station registered for *its*
  episode, so a correction or a late report can move a share from one station
  to another.
* Recomputation is **append-only**: every run (`GET /share/runs`) keeps its
  entries; superseded entries get `obsolete = true` instead of being deleted,
  so the reason for every balance change is auditable.
* Balances per station (`GET /share/stations/balances`):
  * `accrued` — sum of the currently counted entries;
  * `paid` — successful payouts;
  * `in_flight` — pending payouts still occupying quota;
  * `receivable = max(0, accrued − paid − in_flight)`;
  * `deductible = max(0, paid − accrued)` — an over-payment is offset by this
    station's future income only; stations never offset each other.

## Payout on behalf

The payout party is a **separate service** (`app/payout_party.py`, own port
and own SQLite database) reached over HTTP.  No real money moves.

* `POST /payouts` takes `request_no`, `station_id` and a positive integer
  `amount`.  Quota is reserved inside a serialised database transaction
  **before** the remote call, so concurrent requests can never spend the same
  amount: the loser gets `409 quota_exceeded`.
* Re-sending the **same request number with the same content** returns the
  original payout order (`replayed: true`) and never reserves twice.  The
  same number with different content is refused (`409 request_no_conflict`).
* The remote order number is deterministic (`PO-<request_no>`), so a retry
  always addresses the same order.  The party accepts one order per number;
  same-number/same-content submissions take effect exactly once.
* Only an **explicit remote success** moves an order to `paid`; only an
  **explicit remote failure** releases its quota.  A timeout, a lost
  acknowledgement, a restart before the result was saved, or a remote
  `not_found` leaves the order `pending` and still occupying quota.
* Recovery is operator-driven: `POST /payouts/{id}/query` asks the party for
  the result of the original order; if the answer is still missing,
  `POST /payouts/by-request/{request_no}/replay` resends it under the same
  remote order number.
* The mock party also exposes `POST /orders/{order_no}/settle?simulate=...`
  as a deterministic test/demo hook that hands down a final `succeeded` or
  `failed` result for an order held open with `simulate=pending`; it stands
  in for the party's real asynchronous settlement and cannot move an order
  that already has a final result, so nothing is ever paid twice.

### Why a lost acknowledgement still occupies quota

The local payout row is written and its quota reserved **before** the HTTP
call to the payout party.  If that call times out, the connection drops, or
the service restarts before saving the response, the party may already have
accepted the order.  Releasing the quota optimistically could therefore pay
the same amount twice.  The order instead stays `pending` (visible in
`in_flight`); the operator reconciles with the party using the deterministic
remote order number, and only an explicit `failed` result releases the quota.


## Advertiser billing and payment application

The network bills each **advertiser** once a calendar month and applies
incoming payments against the resulting charge lines
(`app/billing.py`).  The advertiser is always the contract's `client_id`.
All amounts are integer cents.

### Fixed registrations

* `POST /billing/episodes/{id}/month` back-fills an issue's attribution
  month (`YYYY-MM`).  `POST /billing/contracts/{id}/price` registers the
  contract's fixed unit price as a **positive integer number of cents per
  complete full play**.  Both are fixed once registered: re-sending the same
  value is an idempotent replay, a different value is refused (`409`).
* A play is billable only when it is an effective full play **and** both
  registrations exist.  Missing either one holds it back; a late registration
  or a late report is simply picked up by the next close.  Attribution always
  follows the issue's registered month, never the report's arrival date.
* Every effective full play is charged at the unit price, **including plays
  beyond the contracted commitment**.  Short plays and non-plays are never
  charged.

### Monthly close

* The whole network closes one month at a time.  The first close starts at
  the earliest registered billing month; afterwards closes follow the
  calendar one natural month at a time, and empty months are allowed
  (`POST /billing/close`, optionally naming the month).  Skipping months is
  refused; re-closing a closed month returns its original result.
* Each close produces one bill per advertiser **with a fee change**, covering
  every full play that is effective at close time, attributed to a month no
  later than the close month and not yet booked.
* A play's permanent identity is its **original claim number + in-segment
  position**.  If a charged position later becomes a short play or a
  non-play, the next bill carries a full **reversal** line (negative cents)
  that names the bill and line number it reverses; correcting it back to a
  full play charges it again as a new line.  Replacing only the report id
  while the full-play state is unchanged creates no fee change.
* Bills and lines are immutable history.  A reversal never edits an old bill:
  the original bill keeps every original line and its original total forever,
  and the reversed charge line is only marked `reversed`.  Lines are numbered
  ascending by original attribution month, claim number and in-segment
  position, and each line stores the exact fact id and player report id it was
  booked from.

### Payments and application

* `POST /billing/payments` records an operator-entered payment with a unique
  `serial_no` and a positive integer-cent amount (no bank integration).  The
  same serial with the same content returns the original record; the same
  serial with different content is refused (`409 payment_serial_conflict`).
  A payment may arrive before any bill exists.
* After each payment and each close, unallocated money is applied to the
  advertiser's earliest open charge line in order of **bill month, then
  in-bill line number**; payments are spent in service-arrival order.  Money
  with no debt left is held as **prepayment**
  (`GET /billing/clients/{id}/balance`).
* A reversal only eliminates the charge it references.  Money previously
  applied to that line is **released back to the original payments'**
  available balances (each release names the application it undoes) and the
  same sweep re-applies it; allocations on every other line are untouched.
  `GET /billing/payments/{id}` (or `.../by-serial/{serial_no}`) traces every
  apply and release of a payment, including the bill month and line number.
* Every mutation runs inside the serialised database transaction, so
  concurrent closes, payments and report corrections are equivalent to some
  serial ordering, and all bills, payments and allocation rows survive a
  restart.


## Run

Two processes, two databases:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 1) the simulated payout party (separate service, port 8100)
PAYOUT_DB=./data/payout.db .venv/bin/python -m uvicorn \
    app.payout_party:create_app --factory --port 8100

# 2) the ad-break / settlement service (port 8000)
ADPLAN_DB=./data/adplan.db PAYOUT_GATEWAY_URL=http://127.0.0.1:8100 \
    .venv/bin/python -m uvicorn app.main:create_app --factory --port 8000
```

Re-runnable examples and tests:

```bash
# original planning story (in-process)
.venv/bin/python -m examples.demo

# stop withdrawal: mixed break, one position stopped, the other still aired,
# freed demand re-planned on a compliant creative (in-process, re-runnable)
.venv/bin/python -m examples.stop_demo

# full two-process settlement story over real HTTP: starts both uvicorn
# processes itself, including a lost acknowledgement and a correction that
# moves a share between stations
.venv/bin/python -m examples.settlement_demo

# two-month advertiser billing reconciliation: an old bill partially
# reversed, the original payment released and re-applied to the new charge,
# and every original bill face kept on file (in-process, re-runnable)
.venv/bin/python -m examples.billing_demo

# tests (the external party is replaced by an in-memory fake)
.venv/bin/pytest -q
```

## Stop withdrawal orders (撤播单)

Operators can pull one creative from selected issues while leaving its other
issues untouched.  `POST /stop-orders` takes `request_no`, `creative_id` and
`episode_ids`; the order number is an idempotency key — the same number with
the same content returns the original order (`replayed: true`), and the same
number with different content is refused (`409 stop_order_conflict`).

* **Accepted means fenced off.**  Once accepted, the (creative, issue) pairs
  can no longer enter a new plan, and a not-yet-claimed segment that still
  contains the creative cannot be handed out: a batch claim fails as a whole
  (`409 slot_withdrawn`) so a partially withdrawn claim is never written.
  Segments with no withdrawn item are still claimed normally.
* **Already-claimed segments** stay with the player.  `GET
  /stop-orders/{id}/positions` lists every claimed position the order can
  affect, with its state (`pending_player`, `confirmed`, `aired`, `reported`,
  `closed`) and the player's last recorded outcome; `GET
  /stop-orders/pending-positions` lists what still awaits a confirmation.
* **Confirming a stop** (`POST /stop-orders/{id}/confirmations`) records, per
  position, that it never aired and has been removed from the local playlist.
  It never creates a play or a share, and withdraw-alone frees nothing: only
  an accepted confirmation releases that position's *pending-play* occupancy.
  Confirmations are idempotent; overlapping orders hitting one position
  release it once.  The segment stays locked — a confirmation does not free
  the break for someone else, and a whole-segment return still follows the
  existing rule.
* **Re-planning the freed demand** (`POST /stop-orders/{id}/recall`) runs a
  fresh ordinary plan — same lexicographic contract priorities, episode
  windows, per-episode caps, capacity and exclusivity, with the withdrawn
  pairs suppressed — and pins the freed play to its contract's placement.
  Live claims stay untouched; only free breaks are used.  The make-good may
  use any other compliant creative of the same contract.  It is idempotent
  per confirmation and reports `unplaceable` reasons (`no_free_break`,
  `demand_already_met`, `no_compliant_break`, …) honestly.  `POST
  /stop-orders/recall` sweeps every order.
* **Ordering with broadcast facts.**  A report recorded before the
  confirmation wins: the confirmation is refused (`409
  position_already_reported`).  A confirmation recorded first pins that
  position to `not_played`, so a late whole-segment report still records the
  *other* positions truthfully while the stopped one stays unplayed.  A whole
  segment return or report ends the wait for all its positions.
* Everything is persisted in the same SQLite database, so orders, pending
  positions and unplaced recalls survive a restart; writes are serialised
  with claims, reports and plans, so concurrent submissions follow the same
  ordering.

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

## The withdrawal case (`examples/stop_demo.py`)

A re-runnable, in-process story for the stop feature. It shows exactly the
mixed-segment scenario the brief asks for:

1. `E1-A` is a mixed break: high-priority `H1` and low-priority `L1`. The
   player claims it, so both positions are reserved, not played.
2. The operator submits a stop order for `L1` in `E1`; resending the same
   number/content returns the original order, changed content is refused.
   Withdrawing alone frees nothing — `KL` is still reserved.
3. The player confirms only `L1`'s position: never aired, off the playlist.
   `KL`'s pending occupancy is released; `H1` stays reserved and the segment
   stays locked.
4. `POST /stop-orders/1/recall` re-plans the freed `KL` play through the
   normal planner. It lands on **`L2`**, `KL`'s other compliant creative
   (different exclusive category), in `E2-A`; `L1` is never re-planned into
   `E1`.
5. A late whole-segment report records `H1` as actually played and the
   confirmed position as `not_played`: a stop produces no play and no share,
   but the other position's broadcast truth is still captured.
6. The recalled segment is claimed and reported; `KH` and `KL` both finish at
   1/1 with no gap.

Run it with `.venv/bin/python -m examples.stop_demo`.
