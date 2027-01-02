"""
Agent scorecard (phase 53, agent D): scripted agent runs (scripts/agent_sim.py, the real SDK run
recorder, no AI calls) replayed through the production run path: each run is stored by the local
store (SqliteStore.save_run, the same shape as the server's agent_runs) at its simulated time, then
shiftlens.engine.runwatch.after_run decides what to check, with the time rules production uses (runs
join the normal runs only after learning.ROLLING_DELAY_H hours; the normal runs are rebuilt every
hour of the bot's traffic or every pipeline.REFRESH_EVERY runs; checks start after
runchecks.MIN_BASELINE_RUNS runs over learning.MIN_HOURS clock hours). Measurement only: nothing
here opens an incident. The answer checks are not part of what is measured here (they are in
scripts/m10_scorecard.py).

Timing (as scripts/m10_scorecard.py): the history runs 5 minutes apart ("1 day", about 25 hours
for 300 runs) or 34 minutes apart ("7 days"); a new bot has 40 runs 5 minutes apart; then the
case's runs arrive one per minute. Long quiet streams: normal runs 5 minutes apart.

Scoring:
  problem case   caught if an expected (kind, tool) fires at or after the change point; runs to
                 detect = runs after the change until it fires; other signals after the change are
                 listed ("also"); anything before the change point is a false incident
  quiet case     every incident is a false incident
One incident per problem: firings of one (kind, tool) less than ROLLING_N + ROLLING_STEP runs apart
are one incident.

Agents: volt and travel are the tuning set (the setting was chosen on them); the held-out agent was
built after the setting was frozen and never used to choose it.

    python scripts/agent_scorecard.py                 # writes docs/AGENT_SCORECARD.md (a few minutes)
    python scripts/agent_scorecard.py --seeds 2 --no-write
These are runs the simulator generates: real traffic is messier, so real numbers will be worse.
"""
import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "scripts"))

import agent_sim  # noqa: E402
from shiftlens.engine import runchecks as rc  # noqa: E402
from shiftlens.engine import runwatch  # noqa: E402
from shiftlens.engine.sqlite_store import SqliteStore  # noqa: E402

AFTER = 100
PROFILES = {"300 runs over 1 day": (300, 5), "300 runs over 7 days": (300, 34), "new bot: 40 runs": (40, 5)}
ROLES = {"volt": "tuning", "travel": "tuning", "helpdesk": "held-out"}
START = datetime(2027, 1, 4, 3, 30, tzinfo=timezone.utc)
TIDY = ("**Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than "
        "this.**")


def times(before, after, spacing_min):
    t = [START + timedelta(minutes=spacing_min * i) for i in range(before)]
    last = t[-1] if t else START
    return t + [last + timedelta(minutes=1 + i) for i in range(after)]


def replay(runs, ts):
    """Store each run at its time and ask runwatch what fires: [(index, mode, kind, tool)]."""
    clock = {"t": ts[0]}
    store = SqliteStore(":memory:", clock=lambda: clock["t"], log=lambda *a: None)
    bot = store.create_bot("scorecard")
    runwatch.forget()
    hits = []
    for i, (r, t) in enumerate(zip(runs, ts)):
        clock["t"] = t
        store.save_run(bot, None, r)
        for mode, s in runwatch.after_run(store, bot, now=t):
            hits.append((i, mode, s["kind"], s["tool"]))
    store.conn.close()
    return hits


def incidents(hits):
    """[(key, first index, mode)]: firings of one key less than ROLLING_N + ROLLING_STEP runs apart are one."""
    fired = {}
    for i, mode, kind, tool in hits:
        fired.setdefault((kind, tool), []).append((i, mode))
    out = []
    for key, hs in fired.items():
        hs.sort(key=lambda h: (h[0], h[1] != "version"))          # a tie is credited to the version check
        last = None
        for i, mode in hs:
            if last is None or i - last > rc.ROLLING_N + rc.ROLLING_STEP:
                out.append((key, i, mode))
            last = i
    return sorted(out, key=lambda x: x[1])


def expected_hit(key, expected):
    return any(key[0] == k and (t is None or key[1] == t) for k, t in expected)


def score(expected, per_seed, change):
    caught, delays, modes, false, also = 0, [], {}, 0, {}
    for inc in per_seed:
        hit = [x for x in inc if x[1] >= change and expected_hit(x[0], expected)]
        if expected and hit:
            caught += 1
            delays.append(hit[0][1] - change + 1)
            modes[hit[0][2]] = modes.get(hit[0][2], 0) + 1
        for key, i, _m in inc:
            if i < change or not expected:
                false += 1
            elif not expected_hit(key, expected):
                name = key[0] + (f" {key[1]}" if key[1] else "")
                also[name] = also.get(name, 0) + 1
    return {"caught": caught, "seeds": len(per_seed), "delay": statistics.median(delays) if delays else None,
            "modes": modes, "false": false, "also": also}


def run_agent(agent, seeds, quiet_runs, rec, profiles=PROFILES):
    cases = agent_sim.AGENTS[agent][2]
    res = {p: {} for p in profiles}
    streams = {}
    every = {"false": 0, "runs": 0}            # every normal run of every stream: before a change, quiet cases
    for case in cases:
        for p, (before, spacing) in profiles.items():
            per_seed = []
            for s in range(1, seeds + 1):
                k = (case, s, before)
                if k not in streams:
                    streams[k] = agent_sim.stream(case, s, before, AFTER, rec, agent=agent)
                per_seed.append(incidents(replay(streams[k], times(before, AFTER, spacing))))
            res[p][case] = score(cases[case][2], per_seed, before)
            every["false"] += res[p][case]["false"]
            every["runs"] += seeds * (before if cases[case][2] else before + AFTER)
        print(agent, case, {p: (res[p][case]["caught"], res[p][case]["false"]) for p in profiles}, flush=True)
    false, runs, kinds = 0, 0, {}
    for s in range(1, seeds + 1):
        st = agent_sim.stream("quiet", 100 + s, quiet_runs, 0, rec, agent=agent)
        inc = incidents(replay(st, times(quiet_runs, 0, 5)))
        false += len(inc)
        runs += quiet_runs
        for key, _i, _m in inc:
            kinds[key[0]] = kinds.get(key[0], 0) + 1
    quiet = {"false": false, "runs": runs, "per_1000": round(1000 * false / runs, 3), "kinds": kinds,
             "all_false": false + every["false"], "all_runs": runs + every["runs"]}
    quiet["all_per_1000"] = round(1000 * quiet["all_false"] / quiet["all_runs"], 3)
    print(agent, "long quiet", quiet["per_1000"], flush=True)
    return res, quiet


def cell(x, has_expected):
    c = f"{x['caught']}/{x['seeds']}" if has_expected else "-"
    if has_expected and x["delay"] is not None:
        c += f", {x['delay']:g} runs (" + ", ".join(f"{m} {v}" for m, v in sorted(x["modes"].items())) + ")"
    if x["false"]:
        c += f"; **{x['false']} false**"
    if x["also"]:
        c += "; also " + ", ".join(f"{k} {v}" for k, v in sorted(x["also"].items()))
    return c


def setting_text():
    return (f"version check: the first {rc.VERSION_N} runs on new versions against up to {runwatch.BASELINE_RUNS} runs "
            f"before them, cut-off {rc.VERSION_ALPHA:g}; rolling check: every {rc.ROLLING_STEP} runs, the last "
            f"{rc.ROLLING_N} runs against the normal runs, cut-off {rc.ROLLING_ALPHA:g}. Each cut-off is split over the "
            "tools tested. Minimum size of change: a tool used in "
            f"{rc.DROP_MIN_SHARE:.0%}+ of runs dropped to half its share or by {rc.DROP_MIN_DECREASE:.0%} of runs; a new "
            f"tool in {rc.NEW_MIN_RUNS}+ runs; steps per run up by at least {rc.STEPS_MIN_INCREASE:g} and at least "
            f"{rc.STEPS_MIN_SPREAD:g} x the bot's normal spread (standard deviation); +{rc.LOOP_MIN_INCREASE:.0%} of "
            f"runs with the same call {rc.LOOP_REPEAT}+ times (a retry after a failed call is not counted); "
            f"+{rc.FAIL_MIN_INCREASE:.0%} of a tool's runs failing, tested once {rc.FAIL_MIN_RUNS}+ window runs use it.")


def write_md(results, args):
    L = ["# Agent scorecard", "",
         "Scripted agent runs, no AI calls (`scripts/agent_sim.py`, through the real SDK run recorder), replayed "
         "through the production run path by `scripts/agent_scorecard.py`: each run is stored by the local store at "
         "its simulated time and `shiftlens.engine.runwatch` decides what to check, with the same time rules as the "
         f"answer checks (runs join the normal runs after {runwatch.ROLLING_DELAY_H} hours; the normal runs are rebuilt "
         "every hour of the bot's traffic). Measurement only: no incident code uses these checks yet. "
         + TIDY, "",
         f"Reproduce: `python scripts/agent_scorecard.py --seeds {args.seeds} --quiet-runs {args.quiet_runs}` "
         "(CI regenerates this file and fails if it differs).", "",
         "**Setting (frozen):** " + setting_text(), "",
         "Each case: the history (below), then 100 runs with the change, one per minute; "
         f"{args.seeds} seeds. Volt and travel are the **tuning set**: the setting was chosen on them, so their "
         "numbers are optimistic. The held-out agent was built after the setting was frozen.", "",
         "## Limits (read these first)", "",
         "- Simulated runs: steady traffic, clean tool outcomes. Real traffic is messier.",
         "- Plain `auto()` records a question answered without a tool as a run only when the request offered the "
         "app's own function tools (see the SDK README). A side call that offers no tools is a plain answer.",
         f"- Only tools used in {rc.DROP_MIN_SHARE:.0%}+ of normal runs are checked for being dropped: a rarely used "
         "tool that disappears is not caught, on purpose.",
         f"- A rarely used tool's failures are tested only once {rc.FAIL_MIN_RUNS}+ runs in the window use it.",
         f"- The rolling check compares with runs at least {runwatch.ROLLING_DELAY_H} hours old: a new bot gets no "
         "rolling check in its first hours, only the version check.",
         "- A version check needs the new versions' first runs to arrive without the old versions in between "
         "(a gradual rollout that mixes both is not compared).",
         "- Incidents are counted per signal here; one incident per problem would merge signals that fire together, "
         "so the false-incident numbers are an upper bound.",
         "- Run time is learned and shown, never a signal.", ""]
    L += ["## False incidents on normal runs", "",
          f"{args.seeds} seeds x {args.quiet_runs} normal runs 5 minutes apart per agent. " + TIDY, "",
          "The last column counts every normal run the scorecard replays: the long quiet streams, the history "
          "before every change (all three histories) and the quiet cases. It is the number to quote.", "",
          "| agent | role | long quiet streams | every normal run, all cases |", "|---|---|---|---|"]
    for agent, (res, q) in results.items():
        k = ", ".join(f"{v} {kk}" for kk, v in sorted(q["kinds"].items()))
        L.append(f"| {agent} | {ROLES.get(agent, 'held-out')} | {q['per_1000']:g} per 1,000 ({q['false']} in {q['runs']:,}"
                 + (f"; {k}" if k else "") + f") | **{q['all_per_1000']:g} per 1,000** ({q['all_false']} in {q['all_runs']:,}) |")
    L.append("")
    for agent, (res, q) in results.items():
        cases = agent_sim.AGENTS[agent][2]
        L += [f"## {agent} ({ROLES.get(agent, 'held-out')})", "",
              "Caught: seeds where the expected signal fired after the change / seeds, median runs after the change "
              "until it fired, and which check fired first. False: incidents before the change, or any in a quiet "
              "case. Also: other signals after the change.", "",
              "| case | what changes | " + " | ".join(PROFILES) + " |", "|---|---|" + "---|" * len(PROFILES)]
        for case in cases:
            L.append(f"| {case} | {cases[case][0]} | " + " | ".join(cell(res[p][case], bool(cases[case][2])) for p in PROFILES) + " |")
        L.append("")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--quiet-runs", type=int, default=5000)
    ap.add_argument("--agents", default=None, help="comma list (default: every agent in agent_sim.AGENTS)")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--json", default=None, help="also write the raw numbers here")
    args = ap.parse_args()
    t0 = time.time()
    rec = agent_sim.Recorder()
    try:
        agents = args.agents.split(",") if args.agents else list(agent_sim.AGENTS)
        results = {a: run_agent(a, args.seeds, args.quiet_runs, rec) for a in agents}
    finally:
        rec.close()
    if not args.no_write:
        (ROOT / "docs" / "AGENT_SCORECARD.md").write_text(write_md(results, args), encoding="utf-8", newline="\n")
        print("wrote docs/AGENT_SCORECARD.md")
    if args.json:
        Path(args.json).write_text(json.dumps({a: {"cases": {p: r for p, r in res.items()}, "quiet": q}
                                               for a, (res, q) in results.items()}, indent=1, default=str), encoding="utf-8")
    print(f"{time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
