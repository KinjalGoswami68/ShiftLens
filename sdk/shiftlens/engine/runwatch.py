"""
Run watch (agent C1, phase 53): when and on which runs the run checks (runchecks.py) run, from the
runs a bot has stored, and which of their signals open incidents (C2).

The same time rules as the answer checks (learning.py, pipeline.get_state):
  - the rolling check's normal runs are the last BASELINE_RUNS runs at least ROLLING_DELAY_H hours
    old, so a change has time to be compared before it becomes "normal"; that list is rebuilt when
    an hour of the bot's traffic has passed or REFRESH_EVERY runs have arrived (the hourly rebuild)
  - the version check compares the first VERSION_N runs on new versions with the runs just before
    them (no delay: as the answers' version check), once those earlier runs number
    runchecks.MIN_BASELINE_RUNS or more over at least learning.MIN_HOURS clock hours
  - the rolling check (everyday changes) starts once the bot has LEARN_RUNS runs and its first run
    is LEARN_HOURS hours old: the rule measured in docs/AGENT_SCORECARD.md ("still learning" until then)
`now` is the run's time: a replay passes its simulated clock, so "hourly" means an hour of the
bot's traffic, as on the server.

Incidents (owner's decision, 2 Jan 2027): only SHIPPED kinds open one (tool dropped, loop, new
tool); the other signals are measured on the scorecard and listed there as misses. One firing of a
kind and tool starts a new episode only if the same kind and tool did not fire within the last
EPISODE_RUNS runs (every firing is stored as an `agent_run` alert, so this survives a restart): a
change that lasts keeps an open incident open, and never opens a second one.
"""
from datetime import datetime, timezone

from . import runchecks as rc
from .learning import MIN_HOURS, ROLLING_DELAY_H, distinct_hours
from .pipeline import REFRESH_EVERY, REFRESH_SECONDS, cache_key

BASELINE_RUNS = 300
LEARN_RUNS, LEARN_HOURS = 200, 12
SHIPPED = ("tool_dropped", "loop", "tool_new")
EPISODE_RUNS = rc.ROLLING_N + rc.ROLLING_STEP
ALERT_TYPE = "agent_run"
_cache = {}


def forget(bot_id=None, store=None):
    if bot_id is None:
        _cache.clear()
    else:
        _cache.pop(cache_key(store, bot_id), None)


def _versions(r):
    return (r.get("prompt_version"), r.get("model_version"), r.get("tools_version"))


def _ready(rows):
    return len(rows) >= rc.MIN_BASELINE_RUNS and distinct_hours([r["created_at"] for r in rows]) >= MIN_HOURS


def _hours(first, now):
    return 0.0 if first is None else max(0.0, (now - first).total_seconds() / 3600)


def _baseline(store, bot_id, now):
    key = cache_key(store, bot_id)
    st = _cache.get(key)
    if st is not None:
        st["since"] += 1
        st["count"] += 1
        if st["since"] < REFRESH_EVERY and (now - st["built_at"]).total_seconds() <= REFRESH_SECONDS:
            return st
    rows = store.run_rows(bot_id, BASELINE_RUNS, older_than_hours=ROLLING_DELAY_H)
    count, first = store.run_span(bot_id)
    _cache[key] = st = {"rows": rows, "facts": [rc.facts(r) for r in rows], "ready": _ready(rows),
                        "built_at": now, "since": 0, "count": count, "first": first}
    return st


def after_run(store, bot_id, now=None):
    """Call after each stored run. Returns [(mode, signal)] that count at the working setting
    (mode "version" or "rolling"), every kind; empty most of the time. A signal also carries
    "n" (runs compared) and, from the version check, "versions" (the new prompt/model/tools)."""
    now = now or datetime.now(timezone.utc)
    out = []
    base = _baseline(store, bot_id, now)

    # version check: the latest VERSION_N runs share new versions and the run before them did not
    recent = store.run_rows(bot_id, rc.VERSION_N + 1)
    if len(recent) == rc.VERSION_N + 1:
        v = _versions(recent[0])
        group, before = recent[:rc.VERSION_N], recent[rc.VERSION_N]
        if all(_versions(r) == v for r in group) and _versions(before) != v:
            prior = store.run_rows(bot_id, BASELINE_RUNS, before_id=group[-1]["id"])
            if _ready(prior):
                found = rc.check([rc.facts(r) for r in prior], [rc.facts(r) for r in group])
                out += [("version", dict(s, n=len(group), versions=v)) for s in rc.signals(found, rc.VERSION_ALPHA)]

    # rolling check: every ROLLING_STEP runs, the last ROLLING_N against the normal runs, once learned
    learned = base["count"] >= LEARN_RUNS and _hours(base["first"], now) >= LEARN_HOURS
    if base["ready"] and learned and base["count"] % rc.ROLLING_STEP == 0:   # counted here, recounted at each rebuild
        window = store.run_rows(bot_id, rc.ROLLING_N)
        ids = {r["id"] for r in window}
        normal = [f for r, f in zip(base["rows"], base["facts"]) if r["id"] not in ids]
        found = rc.check(normal, [rc.facts(r) for r in window])
        out += [("rolling", dict(s, n=len(window))) for s in rc.signals(found, rc.ROLLING_ALPHA)]
    return out


def _runs(ids):
    return ", ".join(f"#{i}" for i in ids[:rc.EXAMPLES])


def reason(mode, s):
    """One plain line for the incident and its messages."""
    if mode == "version":
        names = ("prompt", "model", "tools")
        new = ", ".join(f"{n} {v}" for n, v in zip(names, s["versions"]) if v) or "new versions"
        where = f"the first {s['n']} runs on {new}"
    else:
        where = f"the last {s['n']} runs"
    ex = f" (e.g. runs {_runs(s['examples'])})" if s.get("examples") else ""
    if s["kind"] == "tool_dropped":
        return f"agent runs: {s['tool']} used in {s['after']:.0%} of {where}, usually {s['before']:.0%}{ex}"
    if s["kind"] == "tool_new":
        return f"agent runs: new tool {s['tool']} used in {s['after']:.0%} of {where}, never before{ex}"
    if s["kind"] == "loop":
        return (f"agent runs: {s['after']:.0%} of {where} repeat one call with the same arguments "
                f"{rc.LOOP_REPEAT}+ times, usually {s['before']:.0%}{ex}")
    return f"agent runs: {s['kind']} {s.get('tool') or ''}".rstrip()


def incident_reasons(store, bot_id, now=None):
    """After each stored run: (reasons, opens). reasons: one line per SHIPPED signal that fired
    now (each also stored as an alert); opens: True if one of them is a new episode, so it may
    open an incident. A firing that continues an episode only keeps a live incident going."""
    now = now or datetime.now(timezone.utc)
    return reasons_from(store, bot_id, after_run(store, bot_id, now=now))


def reasons_from(store, bot_id, found):
    """incident_reasons() for signals already computed by after_run() (the scorecard keeps them all)."""
    fired = [(m, s) for m, s in found if s["kind"] in SHIPPED]
    if not fired:
        return [], False
    back = store.run_rows(bot_id, EPISODE_RUNS + 1)
    since = back[-1]["created_at"] if len(back) > EPISODE_RUNS else None
    reasons, opens, seen = [], False, set()
    for mode, s in fired:
        marker = f"[{s['kind']}:{s['tool'] or '-'}]"
        if marker in seen:                  # the version and rolling checks on the same run: one line
            continue
        seen.add(marker)
        text = reason(mode, s)
        if not store.agent_alert_since(bot_id, marker, since):
            opens = True
        store.save_alert(bot_id, ALERT_TYPE, f"{marker} {text}")
        reasons.append(text)
    return reasons, opens


def status(store, bot_id, now=None):
    """What the agent checks can do for this bot now, for the status line and the Runs page."""
    now = now or datetime.now(timezone.utc)
    count, first = store.run_span(bot_id)
    hours = _hours(first, now)
    learned = count >= LEARN_RUNS and hours >= LEARN_HOURS
    version = _ready(store.run_rows(bot_id, BASELINE_RUNS)) if count >= rc.MIN_BASELINE_RUNS else False
    return {"state": "ready" if learned else ("learning" if count else "no runs"),
            "runs": count, "runs_needed": LEARN_RUNS,
            "hours": round(hours, 1), "hours_needed": LEARN_HOURS,
            "version_check": version, "checks": list(SHIPPED)}


def status_text(st):
    """Plain wording of status(): one line."""
    if st["state"] == "no runs":
        return "Agent checks: no runs yet."
    if st["state"] == "ready":
        return "Agent checks: on (tool dropped, new tool, repeated calls)."
    hours = min(int(st["hours"]), st["hours_needed"])
    version = ("version changes are already checked" if st["version_check"]
               else f"version changes are checked from {rc.MIN_BASELINE_RUNS} runs over {MIN_HOURS} hours")
    return (f"Agent checks: still learning ({min(st['runs'], st['runs_needed'])} of {st['runs_needed']} runs, "
            f"{hours} of {st['hours_needed']} hours); {version}.")
