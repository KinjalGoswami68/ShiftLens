# Agent scorecard

Scripted agent runs, no AI calls (`scripts/agent_sim.py`, through the real SDK run recorder), replayed through the production run path by `scripts/agent_scorecard.py`: each run is stored by the local store at its simulated time and `shiftlens.engine.runwatch` decides what to check, with the same time rules as the answer checks (runs join the normal runs after 6 hours; the normal runs are rebuilt every hour of the bot's traffic). Measurement only: no incident code uses these checks yet. **Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than this.**

Reproduce: `python scripts/agent_scorecard.py --seeds 10 --quiet-runs 5000` (CI regenerates this file and fails if it differs).

**Setting (frozen):** version check: the first 30 runs on new versions against up to 300 runs before them, cut-off 0.001; rolling check: every 10 runs, the last 50 runs against the normal runs, cut-off 0.0001. Each cut-off is split over the tools tested. Minimum size of change: a tool used in 20%+ of runs dropped to half its share or by 20% of runs; a new tool in 2+ runs; steps per run up by at least 1 and at least 0.5 x the bot's normal spread (standard deviation); +10% of runs with the same call 3+ times (a retry after a failed call is not counted); +15% of a tool's runs failing, tested once 5+ window runs use it.

Each case: the history (below), then 100 runs with the change, one per minute; 10 seeds. Volt and travel are the **tuning set**: the setting was chosen on them, so their numbers are optimistic. The held-out agent was built after the setting was frozen.

## Limits (read these first)

- Simulated runs: steady traffic, clean tool outcomes. Real traffic is messier.
- Plain `auto()` records a question answered without a tool as a run only when the request offered the app's own function tools (see the SDK README). A side call that offers no tools is a plain answer.
- Only tools used in 20%+ of normal runs are checked for being dropped: a rarely used tool that disappears is not caught, on purpose.
- A rarely used tool's failures are tested only once 5+ runs in the window use it.
- The rolling check compares with runs at least 6 hours old: a new bot gets no rolling check in its first hours, only the version check.
- A version check needs the new versions' first runs to arrive without the old versions in between (a gradual rollout that mixes both is not compared).
- Incidents are counted per signal here; one incident per problem would merge signals that fire together, so the false-incident numbers are an upper bound.
- Run time is learned and shown, never a signal.

## False incidents on normal runs

10 seeds x 5000 normal runs 5 minutes apart per agent. **Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than this.**

The last column counts every normal run the scorecard replays: the long quiet streams, the history before every change (all three histories) and the quiet cases. It is the number to quote.

| agent | role | long quiet streams | every normal run, all cases |
|---|---|---|---|
| volt | tuning | 0 per 1,000 (0 in 50,000) | **0.007 per 1,000** (1 in 135,800) |
| travel | tuning | 0 per 1,000 (0 in 50,000) | **0 per 1,000** (0 in 135,800) |
| helpdesk | held-out | 0 per 1,000 (0 in 50,000) | **0 per 1,000** (0 in 135,800) |

## volt (tuning)

Caught: seeds where the expected signal fired after the change / seeds, median runs after the change until it fired, and which check fired first. False: incidents before the change, or any in a quiet case. Also: other signals after the change.

| case | what changes | 300 runs over 1 day | 300 runs over 7 days | new bot: 40 runs |
|---|---|---|---|---|
| quiet | nothing changes | - | - | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | - | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | - | -; **1 false** | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 9/10, 30 runs (rolling 5, version 4) | 9/10, 30 runs (rolling 4, version 5) | 2/10, 30 runs (version 2) |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 10/10, 30 runs (rolling 2, version 8) | 10/10, 30 runs (rolling 1, version 9) | 7/10, 30 runs (version 7) |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 10/10, 30 runs (rolling 2, version 8) | 10/10, 30 runs (rolling 3, version 7) | 6/10, 30 runs (version 6) |
| failure_jump | no version change: the order system fails 35% of searches | 10/10, 35 runs (rolling 10) | 10/10, 35 runs (rolling 10) | 0/10 |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 10/10, 60 runs (rolling 8, version 2) | 10/10, 60 runs (rolling 8, version 2) | 6/10, 30 runs (version 6) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 10/10, 30 runs (rolling 2, version 8); also more_steps 1 | 10/10, 30 runs (rolling 2, version 8) | 7/10, 30 runs (version 7) |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 10/10, 30 runs (rolling 10) | 10/10, 30 runs (rolling 10) | 0/10 |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10 | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 4/10, 90 runs (rolling 4) | 6/10, 65 runs (rolling 6) | 0/10 |

## travel (tuning)

Caught: seeds where the expected signal fired after the change / seeds, median runs after the change until it fired, and which check fired first. False: incidents before the change, or any in a quiet case. Also: other signals after the change.

| case | what changes | 300 runs over 1 day | 300 runs over 7 days | new bot: 40 runs |
|---|---|---|---|---|
| quiet | nothing changes | - | - | - |
| quiet_mix | the question mix shifts (bookings 20% -> 30%, searches 40% -> 30%) | - | - | - |
| quiet_version_bump | model a -> model c, same behaviour | - | - | - |
| dropped_tool | prompt v2: 90% of the time the agent quotes fares without get_fare_rules | 10/10, 50 runs (rolling 6, version 4) | 10/10, 50 runs (rolling 6, version 4) | 1/10, 30 runs (version 1) |
| wrong_tool | prompt v2: 70% of the time check_seat_map instead of get_fare_rules | 1/10, 30 runs (version 1) | 2/10, 45 runs (rolling 1, version 1) | 0/10 |
| loop | model b: 25% of runs repeat one search 3 times with the same arguments | 10/10, 30 runs (rolling 1, version 9) | 10/10, 25 runs (rolling 5, version 5) | 3/10, 30 runs (version 3) |
| failure_jump | no version change: the flight search fails 30% of calls | 9/10, 50 runs (rolling 9) | 9/10, 50 runs (rolling 9) | 0/10 |
| more_steps | model b: 60% of runs search 2-3 more dates | 3/10, 60 runs (rolling 2, version 1) | 3/10, 50 runs (rolling 2, version 1) | 0/10 |
| tool_definition_change | tools-2: get_fare_rules' new schema makes 50% of calls fail | 7/10, 30 runs (rolling 2, version 5) | 8/10, 30 runs (rolling 3, version 5) | 0/10 |
| new_tool | no version change: 15% of runs call rebook_flight, never used before | 9/10, 40 runs (rolling 9) | 10/10, 45 runs (rolling 10) | 0/10 |
| rare_tool_dropped | prompt v2: visa questions (10%) answered without check_visa | 0/10 | 0/10; also more_steps 1 | 0/10 |
| rare_tool_failing | no version change: send_itinerary fails 60% of calls (about 20% of runs) | 7/10, 50 runs (rolling 7) | 9/10, 50 runs (rolling 9) | 0/10 |

## helpdesk (held-out)

Caught: seeds where the expected signal fired after the change / seeds, median runs after the change until it fired, and which check fired first. False: incidents before the change, or any in a quiet case. Also: other signals after the change.

| case | what changes | 300 runs over 1 day | 300 runs over 7 days | new bot: 40 runs |
|---|---|---|---|---|
| quiet | nothing changes | - | - | - |
| quiet_mix | the question mix shifts (outages 20% -> 30%, how-to 35% -> 25%) | - | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | - | - | - |
| dropped_tool | prompt v2: 85% of how-to questions answered without search_kb | 10/10, 30 runs (rolling 3, version 7) | 10/10, 30 runs (rolling 3, version 7) | 2/10, 30 runs (version 2) |
| wrong_tool | model b: 70% of account questions call check_status instead of get_user | 1/10, 90 runs (rolling 1) | 2/10, 80 runs (rolling 2) | 0/10 |
| loop | model b: 25% of runs repeat one knowledge-base search 3 times with the same arguments | 10/10, 30 runs (rolling 4, version 6); also more_steps 4 | 10/10, 25 runs (rolling 5, version 5); also more_steps 4 | 5/10, 30 runs (version 5); also more_steps 2 |
| failure_jump | no version change: the user directory fails 35% of lookups | 3/10, 70 runs (rolling 3) | 4/10, 50 runs (rolling 4) | 0/10 |
| more_steps | model b: 60% of runs add 2-3 extra searches or diagnostics | 10/10, 30 runs (rolling 3, version 7) | 10/10, 30 runs (rolling 3, version 7) | 9/10, 30 runs (version 9) |
| tool_definition_change | tools-2: create_ticket's new schema makes 50% of calls fail | 2/10, 55 runs (rolling 2) | 2/10, 55 runs (rolling 2) | 0/10 |
| new_tool | no version change: 15% of runs call escalate_oncall, never used before | 9/10, 40 runs (rolling 9) | 10/10, 40 runs (rolling 10) | 0/10 |
| rare_tool_dropped | prompt v2: get_logs (about 4% of runs) no longer called | 0/10 | 0/10 | 0/10 |
| rare_tool_failing | no version change: update_ticket fails 60% of calls (about 5% of runs) | 0/10 | 0/10 | 0/10 |

