"""
Run watch (agent C1, phase 53): when and on which runs the run checks (runchecks.py) run, from the
runs a bot has stored. Measurement only for now: it returns signals and opens no incident (the
incident step wires it in after the owner has seen the numbers measured through this code).

The same time rules as the answer checks (learning.py, pipeline.get_state):
  - the rolling check's normal runs are the last BASELINE_RUNS runs at least ROLLING_DELAY_H hours
    old, so a change has time to be compared before it becomes "normal"; that list is rebuilt when
    an hour of the bot's traffic has passed or REFRESH_EVERY runs have arrived (the hourly rebuild)
  - checks start once the normal runs number runchecks.MIN_BASELINE_RUNS or more, spread over at
    least learning.MIN_HOURS clock hours
  - the version check compares the first VERSION_N runs on new versions with the runs just before
    them (no delay: as the answers' version check)
`now` is the run's time: a replay passes its simulated clock, so "hourly" means an hour of the
bot's traffic, as on the server.
"""
from datetime import datetime, timezone

from . import runchecks as rc
from .learning import MIN_HOURS, ROLLING_DELAY_H, distinct_hours
from .pipeline import REFRESH_EVERY, REFRESH_SECONDS

BASELINE_RUNS = 300
_cache = {}


def forget(bot_id=None):
    if bot_id is None:
        _cache.clear()
    else:
        for k in [k for k in _cache if k[1] == bot_id]:
            del _cache[k]


def _versions(r):
    return (r.get("prompt_version"), r.get("model_version"), r.get("tools_version"))


def _ready(rows):
    return len(rows) >= rc.MIN_BASELINE_RUNS and distinct_hours([r["created_at"] for r in rows]) >= MIN_HOURS


def _baseline(store, bot_id, now):
    key = (getattr(store, "cache_key", id(store)), bot_id)     # the server makes a new store per request
    st = _cache.get(key)
    if st is not None:
        st["since"] += 1
        st["count"] += 1
        if st["since"] < REFRESH_EVERY and (now - st["built_at"]).total_seconds() <= REFRESH_SECONDS:
            return st
    rows = store.run_rows(bot_id, BASELINE_RUNS, older_than_hours=ROLLING_DELAY_H)
    _cache[key] = st = {"rows": rows, "facts": [rc.facts(r) for r in rows], "ready": _ready(rows),
                        "built_at": now, "since": 0, "count": store.count_runs(bot_id)}
    return st


def after_run(store, bot_id, now=None):
    """Call after each stored run. Returns [(mode, signal)] that count at the working setting
    (mode "version" or "rolling"); empty most of the time."""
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
                out += [("version", s) for s in rc.signals(found, rc.VERSION_ALPHA)]

    # rolling check: every ROLLING_STEP runs, the last ROLLING_N against the normal runs
    if base["ready"] and base["count"] % rc.ROLLING_STEP == 0:     # counted here, recounted at each rebuild
        window = store.run_rows(bot_id, rc.ROLLING_N)
        ids = {r["id"] for r in window}
        normal = [f for r, f in zip(base["rows"], base["facts"]) if r["id"] not in ids]
        found = rc.check(normal, [rc.facts(r) for r in window])
        out += [("rolling", s) for s in rc.signals(found, rc.ROLLING_ALPHA)]
    return out
