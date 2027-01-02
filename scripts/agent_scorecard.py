"""
Agent scorecard (phase 53, agents C1/C2/D): scripted agent runs (scripts/agent_sim.py, the real SDK
run recorder, no AI calls) replayed through the production run path with a simulated clock:

  each run   SqliteStore.save_run (the same shape as the server's agent_runs) at its simulated time
  checks     shiftlens.engine.runwatch.after_run: the version check, and the rolling check once the
             bot has runwatch.LEARN_RUNS runs over runwatch.LEARN_HOURS hours; runs join the normal
             runs after learning.ROLLING_DELAY_H hours, the normal runs are rebuilt every hour of
             the bot's traffic or every pipeline.REFRESH_EVERY runs
  incidents  runwatch.reasons_from (only runwatch.SHIPPED kinds; a new episode opens, a continuing
             one only keeps a live incident going) then pipeline.incident_step, the same function
             the server and local mode call, so opening, merging, the 30-minute quiet close and
             flapping are the real ones

The answers are not embedded here (no model on the runner): each run's answer goes through the
incident step without answer signals, so only agent reasons open incidents. The answer checks
have their own scorecards (scripts/m10_scorecard.py, the golden replays).

Scoring:
  shipped checks   caught if an incident opened after the change carries the expected (kind, tool);
                   runs to catch = runs after the change until that reason joined an incident;
                   incidents per problem = incidents opened after the change; an incident opened
                   before the change is a false incident
  other checks     not incidents (owner's decision, 2 Jan 2027): measured as signals, as before
                   (caught if the expected signal fires after the change), listed under misses
  quiet cases      every incident is a false incident

Agents: volt and travel are the tuning set (the setting was chosen on them); the helpdesk agent was
built after the setting was frozen. Which checks ship was decided on all three agents, helpdesk
included, so its numbers for the shipped checks are a little kind to us.

    python scripts/agent_scorecard.py                  # writes docs/AGENT_SCORECARD.md (CI: GitHub Actions)
    python scripts/agent_scorecard.py --seeds 1 --shipped-seeds 1 --quiet-runs 300 --agents volt --no-write
These are runs the simulator generates: real traffic is messier, so real numbers will be worse.
"""
import argparse
import json
import multiprocessing
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "scripts"))

import agent_sim  # noqa: E402
from shiftlens.engine import pipeline, runwatch  # noqa: E402
from shiftlens.engine import runchecks as rc  # noqa: E402
from shiftlens.engine.learning import MIN_HOURS  # noqa: E402
from shiftlens.engine.sqlite_store import SqliteStore  # noqa: E402

AFTER = 100
# name -> (runs before the change, minutes between them, minutes between the runs after the change)
PROFILES = {
    "300 runs over 1 day": (300, 5, 1),
    "300 runs over 7 days": (300, 34, 1),
    "200 runs over 12 h": (200, 720 / 199, 1),
    "600 runs over 12 h": (600, 720 / 599, 1),
    "900 runs over 24 h": (900, 1440 / 899, 1),
    "20 a day: 200 runs (10 days)": (200, 72, 72),
    "20 a day: 300 runs (15 days)": (300, 72, 72),
    "new bot: 40 runs over 3 h": (40, 5, 1),
}
# the learning rule: each candidate measured at exactly that point, for a fast bot, and for a slow one
RULES = {
    f"{200} runs and 12 h (shipped)": ("200 runs over 12 h", "600 runs over 12 h", "20 a day: 200 runs (10 days)"),
    f"{300} runs and 24 h (measured, not picked)": ("300 runs over 1 day", "900 runs over 24 h", "20 a day: 300 runs (15 days)"),
}
SHAPES = ("exactly at the rule", "fast bot", "slow bot")
OTHER_PROFILES = ("300 runs over 1 day", "300 runs over 7 days", "new bot: 40 runs over 3 h")
SHIPPED_CASES = {"tool_dropped": "dropped_tool", "loop": "loop", "tool_new": "new_tool"}
NOT_SHIPPED = ("failure_jump", "tool_definition_change", "wrong_tool", "more_steps")
ROLES = {"volt": "tuning", "travel": "tuning", "helpdesk": "held-out"}
START = datetime(2027, 1, 4, 3, 30, tzinfo=timezone.utc)
QUIET_SPACING = 5
TIDY = ("**Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than "
        "this.**")
KIND = ("The choice of which checks open incidents was made on all three agents, the held-out helpdesk agent "
        "included, so the helpdesk numbers for those checks are a little kind to us.")


def times(before, spacing, after, after_spacing):
    t = [START + timedelta(minutes=spacing * i) for i in range(before)]
    last = t[-1] if t else START
    return t + [last + timedelta(minutes=after_spacing * (1 + i)) for i in range(after)]


def replay(runs, ts):
    """Each run through the store, the run watch and the incident step at its time.
    Returns (signals [(i, mode, kind, tool)], joined [(i, incident id, kind, tool)], opened
    {incident id: i}, messages [(i, action)])."""
    clock = {"t": ts[0]}
    store = SqliteStore(":memory:", clock=lambda: clock["t"], log=lambda *a: None)
    bot = store.create_bot("scorecard")
    runwatch.forget()
    pipeline.forget(bot, store)
    signals, joined, opened, msgs = [], [], {}, []
    quiet = lambda *a: None  # noqa: E731
    for i, (r, t) in enumerate(zip(runs, ts)):
        clock["t"] = t
        store.save_run(bot, None, r)
        found = runwatch.after_run(store, bot, now=t)
        signals += [(i, m, s["kind"], s["tool"]) for m, s in found]
        reasons, opens = runwatch.reasons_from(store, bot, found)
        actions, inc = pipeline.incident_step(store, bot, set(), bool(reasons), quality_only=True, now=t,
                                              log=quiet, agent=(reasons, opens))
        msgs += [(i, a) for a in actions]
        if reasons and inc is not None and inc.get("id") is not None and inc["status"] == "open":
            opened.setdefault(inc["id"], i)
            joined += [(i, inc["id"], s["kind"], s["tool"]) for _m, s in found if s["kind"] in runwatch.SHIPPED]
    store.conn.close()
    return signals, joined, opened, msgs


def merged(signals):
    """Signals as incidents would merge them (the other checks' rows): firings of one key less
    than ROLLING_N + ROLLING_STEP runs apart are one. [(key, first index, mode)]."""
    fired = {}
    for i, mode, kind, tool in signals:
        fired.setdefault((kind, tool), []).append((i, mode))
    out = []
    for key, hs in fired.items():
        hs.sort(key=lambda h: (h[0], h[1] != "version"))
        last = None
        for i, mode in hs:
            if last is None or i - last > rc.ROLLING_N + rc.ROLLING_STEP:
                out.append((key, i, mode))
            last = i
    return sorted(out, key=lambda x: x[1])


def expected_hit(kind, tool, expected):
    return any(kind == k and (t is None or tool == t) for k, t in expected)


# ---- one task: (agent, case, profile, seed) -> a small summary -----------------------------------
_REC = None


def _init():
    global _REC
    _REC = agent_sim.Recorder()
    multiprocessing.util.Finalize(None, _REC.close, exitpriority=10)


def task(job):
    agent, case, profile, seed = job
    global _REC
    if _REC is None:
        _init()
    cases = agent_sim.AGENTS[agent][2]
    if profile == "long quiet":
        before, spacing, after, after_spacing = job_quiet_runs(seed), QUIET_SPACING, 0, 1
    else:
        (before, spacing, after_spacing), after = PROFILES[profile], AFTER
    expected = cases[case][2] if case in cases else []
    runs = agent_sim.stream(case, seed, before, after, _REC, agent=agent)
    signals, joined, opened, msgs = replay(runs, times(before, spacing, after, after_spacing))
    change = before if expected else len(runs)
    false_keys = []
    for inc_id, i in opened.items():
        if i < change:
            first = [(k, t) for j, iid, k, t in joined if iid == inc_id and j == i]
            false_keys.append(first[0] if first else ("?", None))
    hit = [j for j, iid, k, t in joined if j >= change and opened[iid] >= 0 and expected_hit(k, t, expected)]
    sig = merged(signals)
    sig_hit = [(i, m) for (k, t), i, m in sig if i >= change and expected_hit(k, t, expected)]
    return {"job": job, "normal_runs": change, "false_keys": false_keys,
            "caught": bool(hit), "delay": (min(hit) - change + 1) if hit else None, "after_spacing": after_spacing,
            "incidents_after": sum(1 for i in opened.values() if i >= change),
            "messages_after": sum(1 for i, _a in msgs if i >= change),
            "sig_caught": bool(sig_hit), "sig_delay": (sig_hit[0][0] - change + 1) if sig_hit else None,
            "sig_mode": sig_hit[0][1] if sig_hit else None,
            "sig_false": sum(1 for _k, i, _m in sig if i < change or not expected)}


_QUIET_RUNS = {"n": 5000}


def job_quiet_runs(_seed):
    return _QUIET_RUNS["n"]


def _pool_init(quiet_runs):
    _QUIET_RUNS["n"] = quiet_runs
    _init()


# ---- putting it together ---------------------------------------------------------------------------
def jobs_for(agent, seeds, shipped_seeds):
    out = []
    for case in agent_sim.AGENTS[agent][2]:
        if case in SHIPPED_CASES.values():
            out += [(agent, case, p, s) for p in PROFILES for s in range(1, shipped_seeds + 1)]
        else:
            out += [(agent, case, p, s) for p in OTHER_PROFILES for s in range(1, seeds + 1)]
    out += [(agent, "quiet", "long quiet", 100 + s) for s in range(1, seeds + 1)]
    return out


def summarize(results):
    """results: task() dicts -> {agent: {"cells": {(case, profile): {...}}, "false": {...}}}."""
    out = {}
    for r in results:
        agent, case, profile, _seed = r["job"]
        a = out.setdefault(agent, {"cells": {}, "false_keys": {}, "false": 0, "normal_runs": 0,
                                   "quiet_false": 0, "quiet_runs": 0})
        c = a["cells"].setdefault((case, profile), {"seeds": 0, "caught": 0, "delays": [], "hours": [],
                                                     "incidents": [], "messages": [], "false": 0,
                                                     "sig_caught": 0, "sig_delays": [], "sig_modes": {}, "sig_false": 0})
        c["seeds"] += 1
        c["caught"] += r["caught"]
        if r["delay"] is not None:
            c["delays"].append(r["delay"])
            c["hours"].append(r["delay"] * r["after_spacing"] / 60)
        c["incidents"].append(r["incidents_after"])
        c["messages"].append(r["messages_after"])
        c["false"] += len(r["false_keys"])
        c["sig_caught"] += r["sig_caught"]
        c["sig_false"] += r["sig_false"]
        if r["sig_delay"] is not None:
            c["sig_delays"].append(r["sig_delay"])
            c["sig_modes"][r["sig_mode"]] = c["sig_modes"].get(r["sig_mode"], 0) + 1
        a["false"] += len(r["false_keys"])
        a["normal_runs"] += r["normal_runs"]
        for k, _t in r["false_keys"]:
            a["false_keys"][k] = a["false_keys"].get(k, 0) + 1
        if profile == "long quiet":
            a["quiet_false"] += len(r["false_keys"])
            a["quiet_runs"] += r["normal_runs"]
    return out


def med(v):
    return statistics.median(v) if v else None


def per_1000(n, runs):
    return f"{1000 * n / runs:.3f}".rstrip("0").rstrip(".") if runs else "-"


def span(hours):
    if hours < 1:
        return f"{hours * 60:.0f} min"
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days"


def shipped_cell(c):
    s = f"{c['caught']}/{c['seeds']}"
    if c["delays"]:
        s += f", {med(c['delays']):g} runs ({span(med(c['hours']))}), {statistics.mean(c['incidents']):.1f} incidents"
    if c["false"]:
        s += f"; **{c['false']} false**"
    return s


def signal_cell(c, has_expected):
    s = f"{c['sig_caught']}/{c['seeds']}" if has_expected else "-"
    if has_expected and c["sig_delays"]:
        s += f", {med(c['sig_delays']):g} runs (" + ", ".join(f"{m} {v}" for m, v in sorted(c["sig_modes"].items())) + ")"
    return s


def setting_text():
    return (f"version check: the first {rc.VERSION_N} runs on new versions against up to {runwatch.BASELINE_RUNS} runs "
            f"before them, cut-off {rc.VERSION_ALPHA:g}; rolling check: every {rc.ROLLING_STEP} runs, the last "
            f"{rc.ROLLING_N} runs against the normal runs, cut-off {rc.ROLLING_ALPHA:g}. Each cut-off is split over the "
            "tools tested. Minimum size of change: a tool used in "
            f"{rc.DROP_MIN_SHARE:.0%}+ of runs dropped to half its share or by {rc.DROP_MIN_DECREASE:.0%} of runs; a new "
            f"tool in {rc.NEW_MIN_RUNS}+ runs; +{rc.LOOP_MIN_INCREASE:.0%} of runs with the same call {rc.LOOP_REPEAT}+ "
            "times (a retry after a failed call is not counted). Measured, not shipped: steps per run up by at least "
            f"{rc.STEPS_MIN_INCREASE:g} and {rc.STEPS_MIN_SPREAD:g} x the bot's normal spread; +{rc.FAIL_MIN_INCREASE:.0%} "
            f"of a tool's runs failing, tested once {rc.FAIL_MIN_RUNS}+ window runs use it.")


def status_examples():
    ex = [{"state": "learning", "runs": 83, "runs_needed": runwatch.LEARN_RUNS, "hours": 5.2,
           "hours_needed": runwatch.LEARN_HOURS, "version_check": True},
          {"state": "learning", "runs": 20, "runs_needed": runwatch.LEARN_RUNS, "hours": 14,
           "hours_needed": runwatch.LEARN_HOURS, "version_check": False},
          {"state": "ready"}]
    return [runwatch.status_text(s) for s in ex]


def write_md(summary, args):
    agents = [a for a in agent_sim.AGENTS if a in summary]
    one_day = "300 runs over 1 day"
    L = ["# Agent scorecard", "",
         "Scripted agent runs, no AI calls (`scripts/agent_sim.py`, through the real SDK run recorder), replayed "
         "through the production run path with a simulated clock by `scripts/agent_scorecard.py`: each run is stored "
         "by the local store at its time, `shiftlens.engine.runwatch` decides what to check (the hourly rebuild, runs "
         f"joining the normal runs after {runwatch.ROLLING_DELAY_H} hours), and `pipeline.incident_step`, the function "
         "the server and local mode call, opens, merges and closes the incidents. The answers are not embedded in this "
         "replay, so only agent reasons open incidents here. " + TIDY, "",
         f"Reproduce: `python scripts/agent_scorecard.py --seeds {args.seeds} --shipped-seeds {args.shipped_seeds} "
         f"--quiet-runs {args.quiet_runs}` (GitHub Actions runs it and fails if this file differs).", "",
         "## What opens an incident", "",
         "**Tool dropped, loop (the same call 3+ times) and new tool** (owner's decision, 2 Jan 2027), as one SEV2 "
         "reason each in the bot's incident. Failure jump, tool definition change, wrong tool and more steps do not "
         "open incidents: they are measured below and listed under misses. " + KIND, "",
         "**Setting (frozen):** " + setting_text(), "",
         f"**Learning:** the version check starts once a bot has {rc.MIN_BASELINE_RUNS} runs over {MIN_HOURS} clock "
         f"hours; the everyday (rolling) check starts at **{runwatch.LEARN_RUNS} runs and {runwatch.LEARN_HOURS} hours "
         "since the first run**. Until then the status says so:", ""] + [f"- {t}" for t in status_examples()] + [""]
    L += ["## The learning rule", "",
          "Each rule measured at exactly the point it is met (the change starts there), for a fast bot (3 times the "
          "runs in the same hours) and for a bot with 20 runs a day. Caught out of "
          f"{args.shipped_seeds}, incidents through the pipeline; each cell is volt / travel / helpdesk. The stricter "
          "rule gains a little on most rows, does not fix the weakest (a dropped tool on travel), and makes a bot with "
          "20 runs a day wait 15 days instead of 10, so it was not picked.", "",
          "| rule | history | " + " | ".join(SHIPPED_CASES.values()) + " |", "|---|---|" + "---|" * len(SHIPPED_CASES)]
    for rule, profiles in RULES.items():
        for shape, prof in zip(SHAPES, profiles):
            row = []
            for case in SHIPPED_CASES.values():
                row.append(" / ".join(str(summary[a]["cells"][(case, prof)]["caught"]) if (case, prof) in summary[a]["cells"]
                                      else "-" for a in agents))
            L.append(f"| {rule} | {shape}: {prof} | " + " | ".join(row) + " |")
    L.append("")

    # summary: every check, 1 day of history
    L += ["## Summary (300 runs of history over 1 day)", "",
          f"Shipped checks: incidents through the pipeline, {args.shipped_seeds} seeds. Not shipped: signals, "
          f"{args.seeds} seeds. False incidents per 1,000 normal runs count every normal run replayed for that agent "
          "(all cases, all histories, the long quiet streams). " + TIDY, "",
          "| check | opens incidents | " + " | ".join(f"caught: {a}" for a in agents) + " | "
          + " | ".join(f"median runs: {a}" for a in agents) + " | "
          + " | ".join(f"false per 1,000: {a}" for a in agents) + " |",
          "|---|---|" + "---|" * (3 * len(agents))]
    for kind, case in list(SHIPPED_CASES.items()) + [(None, c) for c in NOT_SHIPPED]:
        caught, delays, false = [], [], []
        for a in agents:
            c = summary[a]["cells"].get((case, one_day))
            if c is None:
                caught.append("-"); delays.append("-"); false.append("-")
                continue
            if kind:
                caught.append(f"{c['caught']}/{c['seeds']}")
                delays.append(f"{med(c['delays']):g}" if c["delays"] else "-")
                n = summary[a]["false_keys"].get(kind, 0)
                false.append(f"{per_1000(n, summary[a]['normal_runs'])} ({n})")
            else:
                caught.append(f"{c['sig_caught']}/{c['seeds']}")
                delays.append(f"{med(c['sig_delays']):g}" if c["sig_delays"] else "-")
                false.append("no incidents")
        L.append(f"| {case} | {'yes' if kind else 'no (miss)'} | " + " | ".join(caught + delays + false) + " |")
    L.append("")

    L += ["## False incidents on normal runs", "",
          "| agent | role | long quiet streams | every normal run, all cases |", "|---|---|---|---|"]
    for a in agents:
        s = summary[a]
        k = ", ".join(f"{v} {kk}" for kk, v in sorted(s["false_keys"].items()))
        L.append(f"| {a} | {ROLES.get(a, 'held-out')} | {per_1000(s['quiet_false'], s['quiet_runs'])} per 1,000 "
                 f"({s['quiet_false']} in {s['quiet_runs']:,}) | **{per_1000(s['false'], s['normal_runs'])} per 1,000** "
                 f"({s['false']} in {s['normal_runs']:,}" + (f"; {k}" if k else "") + ") |")
    L += ["", f"Long quiet streams: {args.seeds} seeds x {args.quiet_runs} normal runs {QUIET_SPACING} minutes apart per "
          "agent. " + TIDY, ""]

    L += ["## Misses (read these)", "",
          "- **A dropped tool on an agent whose runs vary** (travel) is caught in about 2 of 3 to 9 of 10 cases "
          "depending on the history (20 to 27 of 30 below); the other shipped checks are caught in 24 of 30 or more "
          "once the bot has learned.",
          "- **Failure jump, tool definition change, wrong tool, more steps** do not open incidents. Each held on some "
          "agents and failed on others (tables below): failure jump and tool definition change miss when the tool is "
          "used in a minority of runs (helpdesk); wrong tool and more steps miss on agents whose runs vary a lot "
          "(travel). The Runs page shows counts per tool instead, marked as counts, not checks.",
          "- **The early version check is weak**: before the everyday check starts, a version change is compared "
          f"with the few runs before it (the \"new bot\" column: {rc.VERSION_N} new runs against 40), and new tools "
          "are not checked at all until then.",
          f"- **Rarely used tools**: a tool used in less than {rc.DROP_MIN_SHARE:.0%} of runs is not checked for "
          "being dropped, on purpose; a rarely used tool's failures are not checked at all now.",
          f"- **Slow bots** (the \"20 a day\" columns): the everyday check starts after about "
          f"{runwatch.LEARN_RUNS // 20} days; a change takes days to show; its runs join the normal runs after "
          f"{runwatch.ROLLING_DELAY_H} hours (only a few runs at this pace), so a change not caught in its first few "
          "checks becomes normal and is not caught at all. An incident closes after "
          f"{pipeline.incidents.QUIET_MINUTES} minutes without a new signal even if the change lasts, and the same "
          f"change does not open a second incident while it keeps firing ({runwatch.EPISODE_RUNS} runs without firing "
          "start a new episode).",
          "- A version check needs the new versions' first runs to arrive without the old versions in between (a "
          "gradual rollout that mixes both is not compared).",
          "- Simulated runs: steady traffic, clean tool outcomes. Real traffic is messier.",
          "- Plain `auto()` records a question answered without a tool as a run only when the request offered the "
          "app's own function tools (see the SDK README).",
          "- Run time is learned and shown, never a signal.", ""]

    for a in agents:
        cases = agent_sim.AGENTS[a][2]
        cells = summary[a]["cells"]
        L += [f"## {a} ({ROLES.get(a, 'held-out')})", "",
              f"**Shipped checks (incidents, {args.shipped_seeds} seeds).** Caught: seeds where an incident opened "
              "after the change with the expected reason / seeds; median runs (and hours) after the change until "
              "then; incidents opened after the change per seed (1.0 = one incident per problem). False: incidents "
              "opened before the change.", "",
              "| case | what changes | " + " | ".join(PROFILES) + " |", "|---|---|" + "---|" * len(PROFILES)]
        for case in SHIPPED_CASES.values():
            L.append(f"| {case} | {cases[case][0]} | "
                     + " | ".join(shipped_cell(cells[(case, p)]) for p in PROFILES) + " |")
        L += ["", f"**Not shipped (signals only, {args.seeds} seeds), and quiet cases (incidents).** Caught: seeds "
              "where the expected signal fired after the change, median runs, which check fired first.", "",
              "| case | what changes | " + " | ".join(OTHER_PROFILES) + " |", "|---|---|" + "---|" * len(OTHER_PROFILES)]
        for case in cases:
            if case in SHIPPED_CASES.values():
                continue
            row = []
            for p in OTHER_PROFILES:
                c = cells[(case, p)]
                cell = signal_cell(c, bool(cases[case][2]))
                if c["false"]:
                    cell += f"; **{c['false']} false incident{'s' if c['false'] > 1 else ''}**"
                row.append(cell)
            L.append(f"| {case} | {cases[case][0]} | " + " | ".join(row) + " |")
        L.append("")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=10, help="seeds for the checks that do not ship, quiet cases, long quiet")
    ap.add_argument("--shipped-seeds", type=int, default=30, help="seeds for the shipped checks")
    ap.add_argument("--quiet-runs", type=int, default=5000)
    ap.add_argument("--agents", default=None, help="comma list (default: every agent in agent_sim.AGENTS)")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--json", default=None, help="also write the raw numbers here")
    args = ap.parse_args()
    t0 = time.time()
    agents = args.agents.split(",") if args.agents else list(agent_sim.AGENTS)
    jobs = [j for a in agents for j in jobs_for(a, args.seeds, args.shipped_seeds)]
    jobs.sort(key=lambda j: -(j[2] == "long quiet"))          # the long ones first
    with multiprocessing.Pool(args.jobs, initializer=_pool_init, initargs=(args.quiet_runs,)) as pool:
        results = []
        for k, r in enumerate(pool.imap_unordered(task, jobs, chunksize=1), 1):
            results.append(r)
            if k % 200 == 0 or k == len(jobs):
                print(f"{k}/{len(jobs)} replays, {time.time() - t0:.0f} s", flush=True)
        pool.close()
        pool.join()
    results.sort(key=lambda r: r["job"])
    summary = summarize(results)
    for a in agents:
        s = summary[a]
        print(f"{a}: long quiet {s['quiet_false']} in {s['quiet_runs']}; every normal run {s['false']} in {s['normal_runs']}",
              flush=True)
    if not args.no_write:
        (ROOT / "docs" / "AGENT_SCORECARD.md").write_text(write_md(summary, args), encoding="utf-8", newline="\n")
        print("wrote docs/AGENT_SCORECARD.md")
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
    print(f"{time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
