"""
Agent scorecard (phase 53, agent D): scripted agent runs (scripts/agent_sim.py, the real SDK run
recorder, no AI calls) replayed through the run checks (shiftlens.engine.runchecks) at several
window sizes N and cut-offs. Measurement only: nothing here opens an incident, and the cut-offs
are proposed from these numbers, then accepted (or not) by the owner.

Two ways a change is looked for, both replayed here:
  rolling   every STEP runs, the last N runs against up to BASELINE_MAX runs before them
  version   when prompt_version, model_version or tools_version changes: the first N runs on the
            new versions against up to BASELINE_MAX runs before the change, once
One incident per problem: firings of the same (kind, tool) less than N + STEP runs apart are one.

Scoring:
  problem case   caught if an expected (kind, tool) fires at or after the change point; runs to
                 detect = runs after the change until it fires; other signals after the change are
                 listed ("also fired"); anything before the change point is a false incident
  quiet case     every incident is a false incident
  long quiet     --quiet-runs normal runs per seed, for the false-incident rate per 1,000 runs

    python scripts/agent_scorecard.py                         # seeds 1-10, writes docs/AGENT_SCORECARD.md
    python scripts/agent_scorecard.py --seeds 2 --no-write
These are runs the simulator generates: real traffic is messier, so real numbers will be worse.
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "scripts"))

import agent_sim  # noqa: E402
from shiftlens.engine import runchecks  # noqa: E402

NS = (10, 20, 30)
ALPHAS = (0.01, 0.001, 0.0001)
STEP = 10
BASELINE_MAX = 300
FROZEN = (30, 0.001)      # the working setting the owner accepted on 1 Jan 2027 (N, cut-off)
HISTORIES = (300, 40)     # normal runs before the change: a bot with history, and a new one (Part E learns from ~30)
AFTER = 100


def replay(runs, n):
    """Every check point of a stream for window size n: [(run index, mode, candidates)]."""
    f = [runchecks.facts(r) for r in runs]
    points = []
    for end in range(runchecks.MIN_BASELINE_RUNS + n, len(f) + 1, STEP):
        start = end - n
        points.append((end - 1, "rolling", runchecks.check(f[max(0, start - BASELINE_MAX):start], f[start:end])))
    i = 1
    while i < len(f):                                  # version changes
        if f[i]["versions"] != f[i - 1]["versions"]:
            v, grp = f[i]["versions"], []
            for j in range(i, len(f)):
                if f[j]["versions"] == v:
                    grp.append(j)
                    if len(grp) == n:
                        break
            if len(grp) == n:
                points.append((grp[-1], "version", runchecks.check(f[max(0, i - BASELINE_MAX):i], [f[j] for j in grp])))
        i += 1
    return points


def incidents(points, alpha, n):
    """[(key, first index, mode)] after merging firings of one key less than n + STEP runs apart."""
    fired = {}
    for idx, mode, cands in points:
        for s in runchecks.signals(cands, alpha):
            fired.setdefault((s["kind"], s["tool"]), []).append((idx, mode))
    out = []
    for key, hits in fired.items():
        hits.sort(key=lambda h: (h[0], h[1] != "version"))     # a tie is credited to the version check
        last = None
        for idx, mode in hits:
            if last is None or idx - last > n + STEP:
                out.append((key, idx, mode))
            last = idx
    return sorted(out, key=lambda x: x[1])


def expected_hit(key, expected):
    return any(key[0] == k and (t is None or key[1] == t) for k, t in expected)


def score_case(case, streams, change, cases=None, grid=None):
    """{(n, alpha): {...}} for one case over its seeds' streams."""
    expected = (cases or agent_sim.CASES)[case][2]
    out = {}
    grid = grid or [(n, a) for n in NS for a in ALPHAS]
    for n in sorted({g[0] for g in grid}):
        pts = [replay(s, n) for s in streams]
        for a in [g[1] for g in grid if g[0] == n]:
            caught, delays, modes, false, also = 0, [], {}, 0, {}
            for p in pts:
                inc = incidents(p, a, n)
                hit = [x for x in inc if x[1] >= change and expected_hit(x[0], expected)]
                if expected and hit:
                    caught += 1
                    delays.append(hit[0][1] - change + 1)
                    modes[hit[0][2]] = modes.get(hit[0][2], 0) + 1
                for key, idx, _m in inc:
                    if idx < change or not expected:
                        false += 1
                    elif not expected_hit(key, expected):
                        name = key[0] + (f" {key[1]}" if key[1] else "")
                        also[name] = also.get(name, 0) + 1
            out[(n, a)] = {"caught": caught, "seeds": len(streams), "delay": statistics.median(delays) if delays else None,
                           "modes": modes, "false": false, "also": also}
    return out


def quiet_rate(streams, grid=None):
    """False incidents per 1,000 checked runs on long quiet streams, per (n, alpha)."""
    out = {}
    grid = grid or [(n, a) for n in NS for a in ALPHAS]
    for n in sorted({g[0] for g in grid}):
        pts = [replay(s, n) for s in streams]
        checked = sum(len(s) - runchecks.MIN_BASELINE_RUNS - n + 1 for s in streams)
        for a in [g[1] for g in grid if g[0] == n]:
            false = sum(len(incidents(p, a, n)) for p in pts)
            kinds = {}
            for p in pts:
                for key, _i, _m in incidents(p, a, n):
                    kinds[key[0]] = kinds.get(key[0], 0) + 1
            out[(n, a)] = {"false": false, "runs": checked, "per_1000": round(1000 * false / checked, 2), "kinds": kinds}
    return out


def fmt_alpha(a):
    return f"{a:g}"


def case_cell(x, has_expected):
    c = f"{x['caught']}/{x['seeds']}" if has_expected else "-"
    if has_expected and x["delay"] is not None:
        c += f", {x['delay']:g} runs (" + ", ".join(f"{m} {v}" for m, v in sorted(x["modes"].items())) + ")"
    if x["false"]:
        c += f"; **{x['false']} false**"
    if x["also"]:
        c += "; also " + ", ".join(f"{k} {v}" for k, v in sorted(x["also"].items()))
    return c


TIDY = ("**Scripted runs are tidier than real traffic, so the real false-incident rate will be higher than "
        "this.**")


def write_md(res, quiet, args, held=None, held_quiet=None):
    L = ["# Agent scorecard", "",
         "Scripted agent runs, no AI calls: `scripts/agent_sim.py` (the Volt support agent, four tools, the real",
         "SDK run recorder) replayed through `shiftlens.engine.runchecks` by `scripts/agent_scorecard.py`.",
         "Measurement only: no incident code uses these checks yet. **These runs come from a simulator, so they are",
         "cleaner than real traffic; real false-alarm and catch rates will be worse.**", "",
         f"Reproduce: `python scripts/agent_scorecard.py --seeds {args.seeds} --quiet-runs {args.quiet_runs}` "
         "(about a minute; CI regenerates this file and fails if it differs).", "",
         f"Each case: {' or '.join(map(str, HISTORIES))} normal runs, then {AFTER} runs with the change, {args.seeds} seeds. "
         f"Checks need {runchecks.MIN_BASELINE_RUNS}+ runs to compare with. Checks: rolling (every "
         f"{STEP} runs, the last N against up to {BASELINE_MAX} before them) and version (the first N runs on new "
         "versions against the runs before). One incident per problem. Cut-off = the p-value limit per kind of "
         "signal, split over the tools tested; every signal also needs a minimum size of change "
         f"(a tool used in {runchecks.DROP_MIN_SHARE:.0%}+ of runs dropped to half its share or by {runchecks.DROP_MIN_DECREASE:.0%} of runs; "
         f"a new tool in {runchecks.NEW_MIN_RUNS}+ runs; +{runchecks.STEPS_MIN_INCREASE:g} steps per run on average; "
         f"+{runchecks.LOOP_MIN_INCREASE:.0%} of runs with the same call {runchecks.LOOP_REPEAT}+ times; "
         f"+{runchecks.FAIL_MIN_INCREASE:.0%} of a tool's runs failing, tested once {runchecks.FAIL_MIN_RUNS}+ window runs use it).", ""]
    L += ["## Limits (read these first)", "",
          "- Simulated runs: one agent, steady traffic, clean tool outcomes. Real traffic is messier.",
          "- Plain `auto()` (no agent framework, no `shiftlens.run()`) records a run only when the model asks for a "
          "tool: a question answered without any tool is a plain answer. A tool that stops being used entirely then "
          "shows as fewer runs, not as a lower share, and `tool_dropped` can miss it. With the OpenAI Agents SDK, "
          "LangChain / LangGraph or `shiftlens.run()`, every question is a run (checked in `tests/test_agent_sim.py`).",
          f"- Only tools used in {runchecks.DROP_MIN_SHARE:.0%}+ of normal runs are checked for being dropped: "
          "`rare_tool_dropped` is never caught, on purpose (30 runs cannot show that an 8% tool is gone).",
          f"- A rarely used tool's failures are tested only once {runchecks.FAIL_MIN_RUNS}+ runs in the window use it, "
          "so `rare_tool_failing` is caught late or not at all.",
          "- A new bot with few normal runs (the 40-run tables) catches less: the comparison has little to go on.",
          "- Incidents are counted per signal here. One incident per problem would merge signals that fire together "
          "(a loop that also adds steps), so the false-incident numbers are an upper bound.",
          "- Run time is learned and shown, never a signal.", ""]
    L += ["## False incidents on normal runs", "",
          f"Long quiet streams: {args.seeds} seeds x {args.quiet_runs} normal runs. False incidents per 1,000 runs checked. "
          + TIDY, "",
          "| N | " + " | ".join(f"cut-off {fmt_alpha(a)}" for a in ALPHAS) + " |",
          "|---|" + "---|" * len(ALPHAS)]
    for n in NS:
        cells = []
        for a in ALPHAS:
            q = quiet[(n, a)]
            k = ", ".join(f"{v} {kk}" for kk, v in sorted(q["kinds"].items()))
            cells.append(f"{q['per_1000']} ({q['false']} in {q['runs']:,}{'; ' + k if k else ''})")
        L.append(f"| {n} | " + " | ".join(cells) + " |")
    L += ["", "## Cases", "",
          "Caught: seeds where the expected signal fired after the change / seeds. Runs: median runs after the change "
          "until it fired, and which check fired first. False: incidents before the change, or any incident in a "
          "quiet case. Also: other signals after the change (one incident per problem would show them together).", ""]
    for (h, n) in [(h, n) for h in HISTORIES for n in NS]:
        r_h = res[h]
        L += [f"### {h} normal runs before the change, N = {n}", "",
              "| case | what changes | " + " | ".join(f"cut-off {fmt_alpha(a)}" for a in ALPHAS) + " |",
              "|---|---|" + "---|" * len(ALPHAS)]
        for case, r in r_h.items():
            cells = []
            for a in ALPHAS:
                x = r[(n, a)]
                if agent_sim.CASES[case][2]:
                    c = f"{x['caught']}/{x['seeds']}"
                    if x["delay"] is not None:
                        c += f", {x['delay']:g} runs" + (" (" + ", ".join(f"{m} {v}" for m, v in sorted(x["modes"].items())) + ")")
                else:
                    c = "-"
                if x["false"]:
                    c += f"; **{x['false']} false**"
                if x["also"]:
                    c += "; also " + ", ".join(f"{k} {v}" for k, v in sorted(x["also"].items()))
                cells.append(c)
            L.append(f"| {case} | {agent_sim.CASES[case][0]} | " + " | ".join(cells) + " |")
        L.append("")
    if held:
        n, a = FROZEN
        q = held_quiet[FROZEN]
        L += [f"## Held-out agent (travel desk), frozen at N = {n}, cut-off {fmt_alpha(a)}", "",
              "A second scripted agent built after the setting was chosen and never used to choose it: eight tools "
              "with other usage shares (flight search in about 70% of runs, 1 to 4 searches each, so step counts vary "
              "more), other failure rates and another question mix (`agent_sim.plan_travel`). Same cases, same "
              "number of seeds.", "",
              f"False incidents on normal runs: **{q['per_1000']} per 1,000 runs** ({q['false']} in {q['runs']:,}"
              + ("; " + ", ".join(f"{v} {k}" for k, v in sorted(q["kinds"].items())) if q["kinds"] else "")
              + f"). Volt at the same setting: {quiet[FROZEN]['per_1000']} per 1,000. " + TIDY, "",
              "| case | what changes | " + " | ".join(f"{h} normal runs before" for h in HISTORIES) + " |",
              "|---|---|" + "---|" * len(HISTORIES)]
        for case in agent_sim.T_CASES:
            has = bool(agent_sim.T_CASES[case][2])
            L.append(f"| {case} | {agent_sim.T_CASES[case][0]} | "
                     + " | ".join(case_cell(held[h][case][FROZEN], has) for h in HISTORIES) + " |")
        L.append("")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--quiet-runs", type=int, default=5000)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--json", default=None, help="also write the raw numbers here")
    args = ap.parse_args()
    t0 = time.time()
    rec = agent_sim.Recorder()
    try:
        res = {}
        for h in HISTORIES:
            res[h] = {}
            for case in agent_sim.CASES:
                streams = [agent_sim.stream(case, s, h, AFTER, rec) for s in range(1, args.seeds + 1)]
                res[h][case] = score_case(case, streams, h)
                print(h, case, {f"N{n} a{fmt_alpha(a)}": (v["caught"], v["false"]) for (n, a), v in res[h][case].items()},
                      flush=True)
        longq = [agent_sim.stream("quiet", 100 + s, args.quiet_runs, 0, rec) for s in range(1, args.seeds + 1)]
        quiet = quiet_rate(longq)
        print("long quiet", {f"N{n} a{fmt_alpha(a)}": v["per_1000"] for (n, a), v in quiet.items()})
        held = {}
        for h in HISTORIES:
            held[h] = {}
            for case in agent_sim.T_CASES:
                streams = [agent_sim.stream(case, s, h, AFTER, rec, agent="travel") for s in range(1, args.seeds + 1)]
                held[h][case] = score_case(case, streams, h, agent_sim.T_CASES, [FROZEN])
                print("travel", h, case, (held[h][case][FROZEN]["caught"], held[h][case][FROZEN]["false"]), flush=True)
        held_quiet = quiet_rate([agent_sim.stream("quiet", 100 + s, args.quiet_runs, 0, rec, agent="travel")
                                 for s in range(1, args.seeds + 1)], [FROZEN])
        print("travel long quiet", held_quiet[FROZEN]["per_1000"])
    finally:
        rec.close()
    secs = time.time() - t0
    md = write_md(res, quiet, args, held, held_quiet)
    if not args.no_write:
        (ROOT / "docs" / "AGENT_SCORECARD.md").write_text(md, encoding="utf-8", newline="\n")
        print("wrote docs/AGENT_SCORECARD.md")
    if args.json:
        raw = {"cases": {f"{h}|{c}": {f"{n}|{a}": v for (n, a), v in r.items()} for h in res for c, r in res[h].items()},
               "quiet": {f"{n}|{a}": v for (n, a), v in quiet.items()},
               "held_out": {f"{h}|{c}": r[FROZEN] for h in held for c, r in held[h].items()},
               "held_out_quiet": held_quiet[FROZEN]}
        Path(args.json).write_text(json.dumps(raw, indent=1), encoding="utf-8")
    print(f"{secs:.0f} s")


if __name__ == "__main__":
    main()
