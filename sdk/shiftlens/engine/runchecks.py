"""
Run checks (agent C1, phase 53): compare a window of recent agent runs with the bot's normal runs.
Math only, no model: exact tests for small samples, a Bonferroni split over tools, and a minimum
size of change on top of every test, so a tiny but "significant" shift never counts.

What is learned from the normal runs: the share of runs that call each tool, steps per run, the
share of runs with a failed step (per tool), the share of runs that call one tool with the same
arguments LOOP_REPEAT times or more, and run time (shown, never a signal).

Signals (kind, tool):
  tool_dropped   a tool used in at least DROP_MIN_SHARE of normal runs is now used in at most
                 DROP_RATIO of that share, or in DROP_MIN_DECREASE fewer of the runs (Fisher's exact
                 test, one-sided, over tools)
  tool_new       a tool no normal run used appears in at least NEW_MIN_RUNS runs (Fisher)
  more_steps     steps per run went up on average by at least STEPS_MIN_INCREASE and by at least
                 STEPS_MIN_SPREAD times the bot's own normal spread (standard deviation of steps
                 per run in the normal runs), so a bot whose step counts vary a lot needs a bigger
                 rise (Mann-Whitney U, one-sided, normal approximation with ties)
  loop           more runs call one tool with the same arguments LOOP_REPEAT+ times (Fisher; at
                 least LOOP_MIN_INCREASE more of the runs); a retry right after the same call
                 failed is not counted, so a failing tool shows as failures_up, not as a loop
  failures_up    more runs have a failed step of a tool (Fisher per tool; at least
                 FAIL_MIN_INCREASE more of the runs that use that tool; only tools that FAIL_MIN_RUNS+
                 normal runs used, so a brand-new tool is reported as tool_new only)

check() returns every candidate with its p-value; signals(found, alpha) keeps the ones below the
cut-off (alpha is per kind; split over the tools tested for that kind). The cut-offs are chosen
from measured numbers (scripts/agent_scorecard.py, docs/AGENT_SCORECARD.md), not guessed.
Nothing here opens an incident.

Two uses, with their own settings (option A, 1 Jan 2027):
  version check  once per new prompt/model/tools version: its first VERSION_N runs against the runs
                 before it, cut-off VERSION_ALPHA (one test per change, so it does not pile up)
  rolling check  every ROLLING_STEP runs: the last ROLLING_N runs against the bot's normal runs,
                 cut-off ROLLING_ALPHA (it runs about 1000 / ROLLING_STEP times per 1,000 runs, so
                 its cut-off is stricter)
"""
from math import erf, exp, lgamma, sqrt

MIN_BASELINE_RUNS = 30        # as the chatbot version check (VERSION_CHECK_MIN_BASELINE)
DROP_MIN_SHARE = 0.20
DROP_RATIO = 0.5
DROP_MIN_DECREASE = 0.20     # as the chatbot version check's RATE_INCREASE
NEW_MIN_RUNS = 2
STEPS_MIN_INCREASE = 1.0
STEPS_MIN_SPREAD = 0.5       # x the standard deviation of steps per run in the normal runs
LOOP_REPEAT = 3
LOOP_MIN_INCREASE = 0.10
FAIL_MIN_INCREASE = 0.15
FAIL_MIN_RUNS = 5            # runs in the window that use the tool, before its failures are tested
EXAMPLES = 3                 # example run ids kept per signal

VERSION_N, VERSION_ALPHA = 30, 0.001
ROLLING_N, ROLLING_ALPHA, ROLLING_STEP = 50, 0.0001, 10

KINDS = ("tool_dropped", "tool_new", "more_steps", "loop", "failures_up")


# ---- one run -> the facts the checks use ------------------------------------------------------
def _step(st):
    """(tool, ok, args_hash) from a step dict {tool, ok, ...} or a stored list [tool, ok, ms, source, hash]."""
    if isinstance(st, dict):
        return st.get("tool"), st.get("ok"), st.get("args_hash")
    return st[0], st[1], (st[4] if len(st) > 4 else None)


def facts(run):
    """What the checks need from one run (a /runs payload, a stored run or a run page dict)."""
    steps = [_step(s) for s in (run.get("steps") or [])]
    repeat, last_failed = {}, {}
    for tool, ok, h in steps:            # a retry after a failed call is not a loop: it is not counted
        if h is None:
            continue
        key = (tool, h)
        if not last_failed.get(key):
            repeat[key] = repeat.get(key, 0) + 1
        last_failed[key] = ok is False
    return {"id": run.get("id", run.get("request_id")),
            "tools": {t for t, _o, _h in steps},
            "failed_tools": {t for t, ok, _h in steps if ok is False},
            "steps": len(steps),
            "loop": max(repeat.values(), default=0) >= LOOP_REPEAT,
            "duration_ms": run.get("duration_ms"),
            "versions": (run.get("prompt_version"), run.get("model_version"), run.get("tools_version"))}


# ---- exact small-sample tests ------------------------------------------------------------------
def _lcomb(n, k):
    return lgamma(n + 1) - lgamma(k + 1) - lgamma(n - k + 1)


def _hyper(k, n_w, n_b, total):
    """P(window has k of the `total` runs with the feature), window n_w runs, baseline n_b runs."""
    return exp(_lcomb(n_w, k) + _lcomb(n_b, total - k) - _lcomb(n_w + n_b, total))


def fisher_more(k_w, n_w, k_b, n_b):
    """One-sided Fisher exact p: the window has MORE runs with the feature than chance allows."""
    total = k_w + k_b
    hi = min(n_w, total)
    return min(1.0, sum(_hyper(k, n_w, n_b, total) for k in range(k_w, hi + 1)))


def fisher_fewer(k_w, n_w, k_b, n_b):
    """One-sided Fisher exact p: the window has FEWER runs with the feature than chance allows."""
    total = k_w + k_b
    lo = max(0, total - n_b)
    return min(1.0, sum(_hyper(k, n_w, n_b, total) for k in range(lo, k_w + 1)))


def mann_whitney_more(window, base):
    """One-sided Mann-Whitney U p that `window` values are larger (normal approximation with the
    tie correction and a continuity correction)."""
    n1, n2 = len(window), len(base)
    if not n1 or not n2:
        return 1.0
    allv = sorted([(v, 0) for v in window] + [(v, 1) for v in base])
    ranks, ties, i = {}, 0.0, 0
    r_w = 0.0
    while i < len(allv):
        j = i
        while j + 1 < len(allv) and allv[j + 1][0] == allv[i][0]:
            j += 1
        avg = (i + j) / 2 + 1
        t = j - i + 1
        ties += t ** 3 - t
        r_w += avg * sum(1 for k in range(i, j + 1) if allv[k][1] == 0)
        i = j + 1
    u = r_w - n1 * (n1 + 1) / 2
    n = n1 + n2
    var = n1 * n2 / 12 * ((n + 1) - ties / (n * (n - 1)))
    if var <= 0:
        return 1.0
    z = (u - n1 * n2 / 2 - 0.5) / sqrt(var)
    return 0.5 * (1 - erf(z / sqrt(2)))


# ---- the checks --------------------------------------------------------------------------------
def _share(rows, pred):
    return sum(1 for r in rows if pred(r)) / len(rows) if rows else 0.0


def _examples(rows, pred):
    return [r["id"] for r in rows if pred(r)][:EXAMPLES]


def check(baseline, window):
    """Every candidate signal for `window` against `baseline` (lists of runs or facts()), with
    its p-value, the number of tests it shares the cut-off with (`tests`), before/after values
    and example run ids. Empty if the baseline is too small. Use signals() to apply a cut-off."""
    base = [r if "tools" in r and isinstance(r["tools"], set) else facts(r) for r in baseline]
    win = [r if "tools" in r and isinstance(r["tools"], set) else facts(r) for r in window]
    if len(base) < MIN_BASELINE_RUNS or not win:
        return []
    nb, nw = len(base), len(win)
    out = []
    base_tools = set().union(*(r["tools"] for r in base))
    win_tools = set().union(*(r["tools"] for r in win))

    # tool use: dropped (often used before) and new (never used before)
    dropped = []
    for t in sorted(base_tools):
        kb = sum(1 for r in base if t in r["tools"])
        if kb / nb < DROP_MIN_SHARE:
            continue
        kw = sum(1 for r in win if t in r["tools"])
        dropped.append((t, kw, kb, fisher_fewer(kw, nw, kb, nb), kw / nw <= DROP_RATIO * kb / nb or kb / nb - kw / nw >= DROP_MIN_DECREASE))
    for t, kw, kb, p, big in dropped:
        out.append({"kind": "tool_dropped", "tool": t, "p": p, "tests": len(dropped), "big_enough": big,
                    "before": round(kb / nb, 3), "after": round(kw / nw, 3), "unit": "share of runs using it",
                    "examples": _examples(win, lambda r, t=t: t not in r["tools"])})
    new = [t for t in sorted(win_tools - base_tools)]
    for t in new:
        kw = sum(1 for r in win if t in r["tools"])
        out.append({"kind": "tool_new", "tool": t, "p": fisher_more(kw, nw, 0, nb), "tests": len(new),
                    "big_enough": kw >= NEW_MIN_RUNS, "before": 0.0, "after": round(kw / nw, 3),
                    "unit": "share of runs using it", "examples": _examples(win, lambda r, t=t: t in r["tools"])})

    # steps per run
    sw, sb = [r["steps"] for r in win], [r["steps"] for r in base]
    mw, mb = sum(sw) / nw, sum(sb) / nb
    sd = (sum((x - mb) ** 2 for x in sb) / max(1, nb - 1)) ** 0.5
    out.append({"kind": "more_steps", "tool": None, "p": mann_whitney_more(sw, sb), "tests": 1,
                "big_enough": mw - mb >= max(STEPS_MIN_INCREASE, STEPS_MIN_SPREAD * sd),
                "before": round(mb, 2), "after": round(mw, 2), "spread": round(sd, 2),
                "unit": "steps per run (mean)",
                "examples": [r["id"] for r in sorted(win, key=lambda r: -r["steps"])][:EXAMPLES]})

    # loops
    kw, kb = sum(1 for r in win if r["loop"]), sum(1 for r in base if r["loop"])
    out.append({"kind": "loop", "tool": None, "p": fisher_more(kw, nw, kb, nb), "tests": 1,
                "big_enough": kw / nw - kb / nb >= LOOP_MIN_INCREASE, "before": round(kb / nb, 3),
                "after": round(kw / nw, 3), "unit": f"share of runs with the same call {LOOP_REPEAT}+ times",
                "examples": _examples(win, lambda r: r["loop"])})

    # failures, per tool, among the runs that use it
    fails = []
    for t in sorted(win_tools):
        uw = [r for r in win if t in r["tools"]]
        if len(uw) < FAIL_MIN_RUNS:
            continue
        ub = [r for r in base if t in r["tools"]]
        if len(ub) < FAIL_MIN_RUNS:        # a tool (almost) new to this bot: that is tool_new's signal
            continue
        fw = sum(1 for r in uw if t in r["failed_tools"])
        fb = sum(1 for r in ub if t in r["failed_tools"])
        rb = fb / len(ub) if ub else 0.0
        fails.append((t, fw, len(uw), fb, len(ub), rb))
    for t, fw, n_uw, fb, n_ub, rb in fails:
        out.append({"kind": "failures_up", "tool": t, "p": fisher_more(fw, n_uw, fb, n_ub),
                    "tests": len(fails), "big_enough": fw / n_uw - rb >= FAIL_MIN_INCREASE,
                    "before": round(rb, 3), "after": round(fw / n_uw, 3), "unit": "share of its runs with it failing",
                    "examples": _examples(win, lambda r, t=t: t in r["failed_tools"])})
    return out


def signals(found, alpha):
    """The candidates that count at cut-off `alpha` (per kind, split over that kind's tests)."""
    return [s for s in found if s["big_enough"] and s["p"] <= alpha / max(1, s["tests"])]


def run_time(rows):
    """Median run time in ms of runs or facts() (shown next to the signals, never one itself)."""
    v = sorted(r["duration_ms"] for r in (x if isinstance(x.get("tools"), set) else facts(x) for x in rows)
               if r.get("duration_ms") is not None)
    return None if not v else (v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2)


__all__ = ["check", "signals", "facts", "run_time", "fisher_more", "fisher_fewer", "mann_whitney_more", "KINDS"]
