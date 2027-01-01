# Agent scorecard

Scripted agent runs, no AI calls: `scripts/agent_sim.py` (the Volt support agent, four tools, the real
SDK run recorder) replayed through `shiftlens.engine.runchecks` by `scripts/agent_scorecard.py`.
Measurement only: no incident code uses these checks yet. **These runs come from a simulator, so they are
cleaner than real traffic; real false-alarm and catch rates will be worse.**

Reproduce: `python scripts/agent_scorecard.py --seeds 10 --quiet-runs 5000` (about a minute; CI regenerates this file and fails if it differs).

Each case: 300 or 40 normal runs, then 100 runs with the change, 10 seeds. Checks need 30+ runs to compare with. Checks: rolling (every 10 runs, the last N against up to 300 before them) and version (the first N runs on new versions against the runs before). One incident per problem. Cut-off = the p-value limit per kind of signal, split over the tools tested; every signal also needs a minimum size of change (a tool used in 20%+ of runs dropped to half its share or by 20% of runs; a new tool in 2+ runs; +1 steps per run on average; +10% of runs with the same call 3+ times; +15% of a tool's runs failing, tested once 5+ window runs use it).

## Limits (read these first)

- Simulated runs: one agent, steady traffic, clean tool outcomes. Real traffic is messier.
- Plain `auto()` (no agent framework, no `shiftlens.run()`) records a run only when the model asks for a tool: a question answered without any tool is a plain answer. A tool that stops being used entirely then shows as fewer runs, not as a lower share, and `tool_dropped` can miss it. With the OpenAI Agents SDK, LangChain / LangGraph or `shiftlens.run()`, every question is a run (checked in `tests/test_agent_sim.py`).
- Only tools used in 20%+ of normal runs are checked for being dropped: `rare_tool_dropped` is never caught, on purpose (30 runs cannot show that an 8% tool is gone).
- A rarely used tool's failures are tested only once 5+ runs in the window use it, so `rare_tool_failing` is caught late or not at all.
- A new bot with few normal runs (the 40-run tables) catches less: the comparison has little to go on.
- Incidents are counted per signal here. One incident per problem would merge signals that fire together (a loop that also adds steps), so the false-incident numbers are an upper bound.
- Run time is learned and shown, never a signal.

## False incidents on normal runs

Long quiet streams: 10 seeds x 5000 normal runs. False incidents per 1,000 runs checked. **Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than this.**

| N | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|
| 10 | 0.52 (26 in 49,610; 16 failures_up, 1 more_steps, 9 tool_dropped) | 0.08 (4 in 49,610; 1 failures_up, 1 more_steps, 2 tool_dropped) | 0.04 (2 in 49,610; 1 more_steps, 1 tool_dropped) |
| 20 | 0.59 (29 in 49,510; 10 failures_up, 19 tool_dropped) | 0.04 (2 in 49,510; 1 failures_up, 1 tool_dropped) | 0.02 (1 in 49,510; 1 tool_dropped) |
| 30 | 0.63 (31 in 49,410; 8 failures_up, 22 tool_dropped, 1 tool_new) | 0.02 (1 in 49,410; 1 tool_dropped) | 0.02 (1 in 49,410; 1 tool_dropped) |

## Cases

Caught: seeds where the expected signal fired after the change / seeds. Runs: median runs after the change until it fired, and which check fired first. False: incidents before the change, or any incident in a quiet case. Also: other signals after the change (one incident per problem would show them together).

### 300 normal runs before the change, N = 10

| case | what changes | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|---|
| quiet | nothing changes | -; **2 false** | -; **1 false** | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | -; **2 false** | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | -; **1 false** | - | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 9/10, 30 runs (rolling 7, version 2); **1 false** | 6/10, 25 runs (rolling 4, version 2) | 2/10, 35 runs (rolling 2) |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 10/10, 15 runs (rolling 5, version 5); **2 false** | 8/10, 15 runs (rolling 4, version 4) | 6/10, 15 runs (rolling 3, version 3) |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 10/10, 20 runs (rolling 6, version 4); **3 false**; also failures_up search_orders 1, more_steps 9, tool_dropped search_orders 1 | 10/10, 20 runs (rolling 6, version 4); also more_steps 6 | 4/10, 15 runs (rolling 2, version 2); also more_steps 1 |
| failure_jump | no version change: the order system fails 35% of searches | 10/10, 20 runs (rolling 10); also more_steps 2 | 9/10, 20 runs (rolling 9); also more_steps 2 | 5/10, 20 runs (rolling 5) |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 10/10, 10 runs (rolling 4, version 6) | 9/10, 30 runs (rolling 5, version 4) | 7/10, 50 runs (rolling 4, version 3) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 10/10, 10 runs (rolling 2, version 8); **2 false**; also more_steps 6 | 9/10, 20 runs (rolling 5, version 4); also more_steps 1 | 5/10, 20 runs (rolling 3, version 2) |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 8/10, 10 runs (rolling 8); also more_steps 2, tool_dropped search_orders 2 | 8/10, 10 runs (rolling 8); also more_steps 2 | 1/10, 20 runs (rolling 1); also more_steps 1 |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10; **1 false** | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 0/10; **1 false**; also more_steps 1 | 0/10; also more_steps 1 | 0/10 |

### 300 normal runs before the change, N = 20

| case | what changes | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|---|
| quiet | nothing changes | -; **3 false** | - | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | -; **3 false** | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | -; **1 false** | - | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 9/10, 20 runs (rolling 3, version 6); **2 false** | 9/10, 30 runs (rolling 5, version 4) | 5/10, 40 runs (rolling 3, version 2) |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 10/10, 20 runs (rolling 5, version 5) | 10/10, 20 runs (rolling 4, version 6) | 10/10, 25 runs (rolling 7, version 3) |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 10/10, 20 runs (rolling 5, version 5); **3 false**; also more_steps 2, tool_dropped search_orders 1 | 10/10, 20 runs (rolling 4, version 6); **1 false**; also more_steps 2 | 9/10, 30 runs (rolling 6, version 3) |
| failure_jump | no version change: the order system fails 35% of searches | 10/10, 20 runs (rolling 10); **1 false**; also more_steps 1 | 10/10, 20 runs (rolling 10); also more_steps 1 | 9/10, 20 runs (rolling 9); also more_steps 1 |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 10/10, 35 runs (rolling 8, version 2); **3 false** | 10/10, 35 runs (rolling 8, version 2) | 9/10, 50 runs (rolling 7, version 2) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 10/10, 15 runs (rolling 5, version 5); **1 false**; also more_steps 2, tool_dropped get_refund_policy 1 | 10/10, 20 runs (rolling 2, version 8); also more_steps 1 | 10/10, 20 runs (rolling 4, version 6); also more_steps 1 |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 10/10, 10 runs (rolling 10); **3 false**; also failures_up search_orders 1, tool_dropped search_orders 1 | 10/10, 20 runs (rolling 10) | 6/10, 20 runs (rolling 6) |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10 | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 5/10, 50 runs (rolling 5); **1 false**; also more_steps 1 | 2/10, 55 runs (rolling 2); also more_steps 1 | 1/10, 20 runs (rolling 1); also more_steps 1 |

### 300 normal runs before the change, N = 30

| case | what changes | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|---|
| quiet | nothing changes | -; **2 false** | - | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | -; **3 false** | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | -; **2 false** | - | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 10/10, 30 runs (rolling 6, version 4) | 9/10, 30 runs (rolling 4, version 5) | 8/10, 40 runs (rolling 5, version 3) |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 10/10, 20 runs (rolling 7, version 3); **1 false** | 10/10, 25 runs (rolling 5, version 5) | 10/10, 30 runs (rolling 4, version 6) |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 10/10, 20 runs (rolling 8, version 2); **2 false**; also more_steps 1, tool_dropped search_orders 2 | 10/10, 20 runs (rolling 8, version 2); also more_steps 1 | 10/10, 30 runs (rolling 5, version 5) |
| failure_jump | no version change: the order system fails 35% of searches | 10/10, 20 runs (rolling 10); **1 false**; also tool_dropped get_refund_policy 1 | 10/10, 25 runs (rolling 10); **1 false** | 10/10, 30 runs (rolling 10) |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 9/10, 50 runs (rolling 9); **1 false** | 9/10, 50 runs (rolling 9) | 9/10, 60 runs (rolling 9) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 10/10, 20 runs (rolling 10); also more_steps 1 | 10/10, 20 runs (rolling 6, version 4); also more_steps 1 | 10/10, 30 runs (rolling 3, version 7); also more_steps 1 |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 10/10, 10 runs (rolling 10); **1 false** | 10/10, 20 runs (rolling 10) | 10/10, 20 runs (rolling 10) |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10; **1 false** | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 10/10, 55 runs (rolling 10); also more_steps 1 | 5/10, 50 runs (rolling 5); also more_steps 1 | 1/10, 20 runs (rolling 1); also more_steps 1 |

### 40 normal runs before the change, N = 10

| case | what changes | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|---|
| quiet | nothing changes | - | - | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | - | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | -; **1 false** | - | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 6/10, 30 runs (rolling 5, version 1) | 2/10, 60 runs (rolling 2) | 0/10 |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 8/10, 15 runs (rolling 4, version 4); **1 false** | 2/10, 20 runs (rolling 1, version 1) | 0/10 |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 8/10, 10 runs (rolling 2, version 6); also more_steps 6 | 2/10, 10 runs (version 2) | 0/10 |
| failure_jump | no version change: the order system fails 35% of searches | 6/10, 15 runs (rolling 6); also more_steps 1 | 2/10, 10 runs (rolling 2) | 1/10, 10 runs (rolling 1) |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 8/10, 15 runs (rolling 4, version 4) | 3/10, 10 runs (rolling 1, version 2) | 2/10, 10 runs (version 2) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 9/10, 10 runs (rolling 3, version 6); also more_steps 6 | 7/10, 10 runs (rolling 3, version 4); also more_steps 1 | 1/10, 10 runs (version 1) |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 3/10, 10 runs (rolling 3) | 3/10, 10 runs (rolling 3) | 0/10 |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10; also tool_dropped search_orders 1 | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 0/10; also failures_up search_orders 1, more_steps 1 | 0/10 | 0/10 |

### 40 normal runs before the change, N = 20

| case | what changes | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|---|
| quiet | nothing changes | -; **2 false** | - | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | - | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | -; **1 false** | - | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 7/10, 30 runs (rolling 4, version 3) | 4/10, 55 runs (rolling 3, version 1) | 2/10, 50 runs (rolling 1, version 1) |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 9/10, 20 runs (rolling 3, version 6) | 7/10, 20 runs (rolling 2, version 5) | 3/10, 20 runs (rolling 1, version 2) |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 10/10, 20 runs (rolling 2, version 8); also more_steps 1 | 5/10, 20 runs (rolling 2, version 3); also more_steps 1 | 2/10, 45 runs (rolling 1, version 1) |
| failure_jump | no version change: the order system fails 35% of searches | 6/10, 15 runs (rolling 6) | 4/10, 25 runs (rolling 4) | 2/10, 25 runs (rolling 2) |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 7/10, 20 runs (rolling 2, version 5) | 6/10, 20 runs (rolling 2, version 4) | 2/10, 20 runs (version 2) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 10/10, 20 runs (rolling 3, version 7); also more_steps 1 | 8/10, 20 runs (rolling 2, version 6) | 2/10, 25 runs (rolling 1, version 1) |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 6/10, 20 runs (rolling 6) | 4/10, 20 runs (rolling 4) | 1/10, 20 runs (rolling 1) |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10 | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 0/10 | 0/10 | 0/10 |

### 40 normal runs before the change, N = 30

| case | what changes | cut-off 0.01 | cut-off 0.001 | cut-off 0.0001 |
|---|---|---|---|---|
| quiet | nothing changes | -; **1 false** | - | - |
| quiet_mix | the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%) | - | - | - |
| quiet_version_bump | prompt v1 -> v2, same behaviour | -; **2 false** | - | - |
| dropped_tool | prompt v2: 70% of order questions are answered without search_orders | 7/10, 30 runs (rolling 3, version 4) | 7/10, 40 runs (rolling 6, version 1) | 2/10, 55 runs (rolling 1, version 1) |
| wrong_tool | prompt v2: 60% of order questions call get_refund_policy instead of search_orders | 10/10, 30 runs (rolling 2, version 8) | 8/10, 30 runs (rolling 2, version 6) | 7/10, 30 runs (rolling 2, version 5) |
| loop | model b: 30% of searches repeat 3-4 times with the same arguments | 10/10, 30 runs (rolling 4, version 6); also more_steps 1 | 8/10, 30 runs (rolling 2, version 6) | 1/10, 70 runs (rolling 1) |
| failure_jump | no version change: the order system fails 35% of searches | 9/10, 30 runs (rolling 9) | 5/10, 40 runs (rolling 5) | 2/10, 35 runs (rolling 2) |
| more_steps | model b: 60% of runs add two extra lookups (other arguments) | 6/10, 30 runs (rolling 2, version 4) | 6/10, 30 runs (rolling 1, version 5) | 4/10, 30 runs (version 4) |
| tool_definition_change | tools-2: search_orders' new argument schema makes 40% of calls fail | 10/10, 30 runs (rolling 5, version 5) | 8/10, 30 runs (rolling 2, version 6) | 4/10, 30 runs (version 4) |
| new_tool | no version change: 20% of runs call escalate_to_human, never used before | 6/10, 30 runs (rolling 6) | 3/10, 30 runs (rolling 3) | 2/10, 30 runs (rolling 2) |
| rare_tool_dropped | prompt v2: warranty questions (8%) answered without check_warranty | 0/10 | 0/10 | 0/10 |
| rare_tool_failing | no version change: the ticket system fails 60% of create_ticket calls (12% of runs) | 0/10 | 0/10 | 0/10 |

## Held-out agent (travel desk), frozen at N = 30, cut-off 0.001

A second scripted agent built after the setting was chosen and never used to choose it: eight tools with other usage shares (flight search in about 70% of runs, 1 to 4 searches each, so step counts vary more), other failure rates and another question mix (`agent_sim.plan_travel`). Same cases, same number of seeds.

False incidents on normal runs: **0.16 per 1,000 runs** (8 in 49,410; 6 more_steps, 2 tool_dropped). Volt at the same setting: 0.02 per 1,000. **Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than this.**

| case | what changes | 300 normal runs before | 40 normal runs before |
|---|---|---|---|
| quiet | nothing changes | -; **1 false** | - |
| quiet_mix | the question mix shifts (bookings 20% -> 30%, searches 40% -> 30%) | - | - |
| quiet_version_bump | model a -> model c, same behaviour | -; **2 false** | -; **2 false** |
| dropped_tool | prompt v2: 90% of the time the agent quotes fares without get_fare_rules | 9/10, 40 runs (rolling 5, version 4); **1 false** | 3/10, 30 runs (rolling 2, version 1) |
| wrong_tool | prompt v2: 70% of the time check_seat_map instead of get_fare_rules | 1/10, 30 runs (version 1); **1 false**; also more_steps 1 | 0/10 |
| loop | model b: 25% of runs repeat one search 3 times with the same arguments | 10/10, 20 runs (rolling 10) | 4/10, 30 runs (rolling 1, version 3) |
| failure_jump | no version change: the flight search fails 30% of calls | 8/10, 30 runs (rolling 8); **1 false** | 2/10, 35 runs (rolling 2) |
| more_steps | model b: 60% of runs search 2-3 more dates | 3/10, 40 runs (rolling 2, version 1) | 2/10, 65 runs (rolling 2) |
| tool_definition_change | tools-2: get_fare_rules' new schema makes 50% of calls fail | 8/10, 30 runs (rolling 5, version 3); **1 false** | 0/10 |
| new_tool | no version change: 15% of runs call rebook_flight, never used before | 8/10, 20 runs (rolling 8) | 2/10, 40 runs (rolling 2) |
| rare_tool_dropped | prompt v2: visa questions (10%) answered without check_visa | 0/10 | 0/10 |
| rare_tool_failing | no version change: send_itinerary fails 60% of calls (about 20% of runs) | 7/10, 30 runs (rolling 7) | 1/10, 70 runs (rolling 1) |

