"""
One answer, start to finish (moved from the server's main.py in phase 28, L1, unchanged logic):
baseline state, distance to normal, drift CUSUMs, the version check, the incident step.

Storage goes through a `store` object (the server's PgStore over one Postgres connection; local
mode's SQLite store from L2). Side effects are not done here: the caller gets back what happened
(incident actions, the version trigger) and `on_ready` is called when a bot becomes ready, so
the server can start its baseline review, send alerts and schedule investigations as before.

The store must provide (bot_id is the server's company_id):
  output_exists(bot_id, request_id)                     -> bool
  get_learning(bot_id)                                  -> dict or None
  save_learning(bot_id, state, threshold, low, high, anchor_ids)
  accepted_rows(bot_id, limit, older_than_hours=None)   -> [(id, ts, vector, response, latency_ms)]
  rows_by_ids(ids)                                      -> same shape
  incident_open(bot_id)                                 -> bool
  save_output(bot_id, prompt, response, quality_score, is_anomaly, similarity,
              prompt_embedding, response_embedding, meta) -> id, or None if a retry won the race
  save_alert(bot_id, alert_type, message)
  count_version_rows(bot_id, field, value)              -> int
  version_alert_exists(bot_id, field, value)            -> bool
  version_group(bot_id, field, value)                   -> (first_seen, baseline_rows, group_rows)
  current_incident(bot_id, flap_hours)                  -> dict or None
  save_incident(bot_id, incident)                       -> id
  window_counts(bot_id)                                 -> dict (see incidents.severity_for)
"""
import hashlib
import re
from datetime import datetime, timezone

import numpy as np

from . import incidents
from . import quality as day1
from .detector import DistanceCUSUM, RateCUSUM, baseline_stats, is_refusal_or_empty, knn_distance, unit
from .learning import ROLLING_DELAY_H, ROLLING_ROWS, assess
from .versions import check_version_group

REASSESS_LEARNING = 10
REFRESH_EVERY     = 100
REFRESH_SECONDS   = 3600
ASSESS_MAX_ROWS   = 300    # assessment cost grows with rows^2; ~2 s at 300 on Render's 0.1 CPU
VERSION_CHECK_AT  = (10, 30)   # check a new version when it has this many answers
VERSION_FIELDS    = ("prompt_version", "model_version")
HARD_STATUSES     = {"error", "timeout", "failed", "failure"}
SEV_LABEL         = {1: "SEV1", 2: "SEV2", 3: "SEV3"}

_cache = {}   # cache_key(store, bot_id) -> state dict (see build_state); per process, rebuilt from storage


def cache_key(store, bot_id):
    """The state cache's key: which storage plus the bot's id in it. Bot ids are only unique within
    one storage: every local-mode file has bot 1, so two bots in one process must not share a state
    (phase 33). The server's PgStore has no cache_scope (one database), so its key is (None, id)."""
    return (getattr(store, "cache_scope", None), int(bot_id))


def forget(bot_id, store=None):
    """Drop a bot's cached state (rebuilt from storage on its next answer)."""
    _cache.pop(cache_key(store, bot_id), None)


def baseline_rows(store, bot_id, learning):
    """Before ready: the latest accepted answers. Once ready: the frozen anchor plus
    accepted answers older than ROLLING_DELAY_H (not refreshed during an incident)."""
    if learning["state"] != "ready":
        return store.accepted_rows(bot_id, limit=ROLLING_ROWS), False
    anchor = store.rows_by_ids(learning["anchor_ids"] or [])
    if store.incident_open(bot_id):
        cached = _cache.get(cache_key(store, bot_id))
        if cached and cached.get("rows"):
            return cached["rows"], True          # frozen while the incident is open
        rolling = []
    else:
        rolling = store.accepted_rows(bot_id, limit=ROLLING_ROWS, older_than_hours=ROLLING_DELAY_H)
    seen, rows = set(), []
    for r in list(anchor) + list(rolling):
        if r[0] not in seen:
            seen.add(r[0])
            rows.append(r)
    return rows, False


def drift_monitors(vectors, rows, previous=None):
    """M7: CUSUM on the z-score of each answer's kNN distance, and a Bernoulli CUSUM
    on the refusal/empty rate, both against this bot's own baseline. Running
    sums carry over a rebuild so it cannot reset a building alarm."""
    if len(vectors) < 10:
        return {"dist_cusum": None, "rate_cusum": None, "stats": None}
    stats = baseline_stats(vectors, [r[3] for r in rows], [r[4] for r in rows])
    dc = DistanceCUSUM(stats["dist_mean"], stats["dist_sd"])
    rc = RateCUSUM(stats["refusal_rate"])
    if previous:
        if previous.get("dist_cusum"):
            dc.s = previous["dist_cusum"].s
        if previous.get("rate_cusum"):
            rc.s = previous["rate_cusum"].s
    return {"dist_cusum": dc, "rate_cusum": rc, "stats": stats}


def build_state(store, bot_id, previous=None, on_ready=None, log=print, now=None):
    learning = store.get_learning(bot_id) or {"state": "learning", "anchor_ids": None}
    rows, frozen = baseline_rows(store, bot_id, learning)
    rows = sorted(rows, key=lambda r: r[1])[-ASSESS_MAX_ROWS:] if len(rows) > ASSESS_MAX_ROWS else rows
    vectors = np.array([r[2] for r in rows], dtype=np.float32) if rows else np.zeros((0, 384), np.float32)
    a = assess(vectors, [r[1] for r in rows])
    state = "ready" if learning["state"] == "ready" else a["state"]   # once ready, stays ready
    if state != learning["state"] or a["threshold"] != learning.get("threshold"):
        store.save_learning(bot_id, state, a["threshold"], a["low"], a["high"],
                            anchor_ids=[r[0] for r in rows] if state == "ready" else None)
        if state == "ready" and learning["state"] != "ready" and on_ready:
            on_ready(bot_id, [r[0] for r in rows])     # server: baseline review in the background
        if state != learning["state"]:
            log(f"company {bot_id}: {learning['state']} -> {state} "
                f"(n={a['n']}, {a['hours']} h, threshold {a['threshold']} +/- {a['margin_pct']}%)")
    return {
        "state"        : state,
        "assessment"   : a,
        "rows"         : rows,
        "baseline"     : unit(vectors) if len(vectors) else None,
        "threshold"    : a["threshold"],
        "frozen"       : frozen,
        **drift_monitors(vectors, rows, previous),
        "since_build"  : 0,
        "built_at"     : now or datetime.now(timezone.utc),   # the answer's time: a replay's simulated clock
    }


def get_state(store, bot_id, on_ready=None, log=print, now=None):
    """The bot's cached state, rebuilt when due. `now`: the answer's time (a replay passes its simulated
    clock), so "rebuilt at least hourly" means an hour of the bot's traffic, as on the server; it used
    to be an hour of this computer's clock, which a replay never reaches (phase 33)."""
    now = now or datetime.now(timezone.utc)
    key = cache_key(store, bot_id)
    st = _cache.get(key)
    if st is not None:
        st["since_build"] += 1
        due = (st["since_build"] >= REASSESS_LEARNING if st["state"] != "ready"
               else st["since_build"] >= REFRESH_EVERY or (now - st["built_at"]).total_seconds() > REFRESH_SECONDS)
        if not due:
            return st
    _cache[key] = build_state(store, bot_id, previous=st, on_ready=on_ready, log=log, now=now)
    return _cache[key]


def public_state(st):
    a = st["assessment"]
    return {
        "learning_state"   : st["state"],
        "detection_active" : st["state"] != "learning",
        "alerts_to_slack"  : st["state"] == "ready",
        "baseline_answers" : a["n"],
        "hours_of_traffic" : a["hours"],
        "threshold"        : a["threshold"],
        "threshold_margin" : None if a["width"] is None else round(a["width"] / 2, 4),
        "threshold_margin_pct": a["margin_pct"],
        "why"              : a["why"] if st["state"] != "ready" else "ready",
    }


def check_new_version(store, bot_id, meta):
    """Version regression trigger (see versions.check_version_group).
    Returns a trigger dict, or None. Each field/value alerts at most once."""
    for field in VERSION_FIELDS:
        value = meta.get(field)
        if not value or store.count_version_rows(bot_id, field, value) not in VERSION_CHECK_AT:
            continue
        if store.version_alert_exists(bot_id, field, value):
            continue
        first, base, group = store.version_group(bot_id, field, value)
        if first is None or not base:      # nothing earlier to compare with
            continue
        signals = check_version_group(base, group, field, value)
        if signals:
            return {"type": "version_regression", "field": field, "value": value, "first_seen": first,
                    "signals": signals,
                    "message": f"[{field}={value}] answers changed after {field} became '{value}': "
                               + "; ".join(s["signal"].replace("_", " ") for s in signals)}
    return None


def incident_step(store, bot_id, alarms, signal, quality_only=False, now=None, log=print, agent=None):
    """Load the bot's current incident, close it if quiet, apply this answer's signal, store
    it. Returns (actions that need a message, incident). quality_only: a bot still learning;
    only the day-1 quality rates count (M14). agent: (reasons, opens) from the run watch
    (runwatch.incident_reasons): agent reasons count as SEV2, and only open an incident when
    `opens` (a new episode); otherwise they keep a live incident going."""
    now = now or datetime.now(timezone.utc)
    inc = store.current_incident(bot_id, flap_hours=incidents.FLAP_HOURS)
    msgs = []
    inc, actions = incidents.sweep(inc, now)
    if signal:
        window = store.window_counts(bot_id)
        if quality_only:
            reasons = day1.rate_reasons(window["quality_flags"])
            sev = 3 if reasons else None
        else:
            sev, reasons = incidents.severity_for(window, alarms)
        agent_reasons, agent_opens = agent or ((), False)
        if agent_reasons and (agent_opens or inc is not None):
            reasons, sev = list(reasons) + list(agent_reasons), min(sev or 2, 2)
        inc, more = incidents.step(inc, {"severity": sev, "reasons": reasons}, now)
        actions += more
    for a in actions:
        if incidents.slack_allowed(inc, a):
            inc["slack_messages"] += 1      # reserve the slot now; sent after commit
            msgs.append(a)
    # Store every change: an action, or a signal on an open incident (last_signal_at,
    # signal_count and reasons move even when no action results; without this the
    # incident closed 30 min after its first signal).
    if actions or (signal and inc is not None):
        inc["id"] = store.save_incident(bot_id, inc)
    if actions:
        log(f"company {bot_id}: incident #{inc['id']} {', '.join(actions)} "
            f"({SEV_LABEL[inc['severity']]}, {inc['status']})")
    return msgs, inc


_REPO_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~-]+){1,6}")


def clean_repo_url(url):
    """An https repository address without user, password, query or fragment, or None.
    "https://github.com/acme/bot.git/" -> "https://github.com/acme/bot"."""
    url = url.strip().rstrip("/") if isinstance(url, str) else ""
    if url.endswith(".git"):
        url = url[:-4]
    return url if len(url) <= 300 and _REPO_URL.fullmatch(url) else None


def make_meta(bot_id, request_id=None, prompt_version=None, model_version=None, status=None,
              latency_ms=None, session_id=None, release=None, repo_url=None):
    """Optional metadata of one answer, cleaned (moved from main._meta in phase 28). session_id is
    never stored: only SHA-256 of bot id + session id, so it cannot be matched across bots.
    release (phase 44): the deployed commit or deploy id, shown as context only; no check runs on
    it (VERSION_FIELDS does not include it)."""
    clean = lambda v: (v.strip() or None) if isinstance(v, str) else v
    session = clean(session_id)
    status  = clean(status)
    return {
        "request_id"    : clean(request_id),
        "prompt_version": clean(prompt_version),
        "model_version" : clean(model_version),
        "release"       : (str(clean(release))[:128] or None) if clean(release) else None,
        "repo_url"      : clean_repo_url(repo_url),
        "status"        : status.lower() if status else None,
        "latency_ms"    : latency_ms,
        "session_hash"  : hashlib.sha256(f"{bot_id}:{session}".encode()).hexdigest() if session else None,
    }


def prepare(prompt, response, meta, embed):
    """Everything before storage (moved from main._ingest_core in phase 28): non-answer flag,
    embeddings and the day-1 checks. An empty answer or a failed call (status error/timeout/failed)
    is stored and counted (day-1 flags, incident rules), but never embedded, never compared with
    the baseline and never part of it, and never spot-checked. Returns (failed_call, vectors);
    fills meta in place."""
    meta["is_nonanswer"] = is_refusal_or_empty(response)
    failed_call = not response or (meta["status"] or "") in HARD_STATUSES
    if failed_call:
        prompt_vector = response_vector = None
        meta["qa_relevance"] = None
        meta["quality_flags"] = day1.check(prompt, response, None, meta["status"])
    else:
        prompt_vector, response_vector = embed([prompt, response])
        # M14 day-1 checks: no baseline needed (both vectors are L2-normalised, so dot = cosine)
        meta["qa_relevance"] = round(float(np.dot(prompt_vector, response_vector)), 4)
        meta["quality_flags"] = day1.check(prompt, response, meta["qa_relevance"], meta["status"])
    meta["source"] = "live"
    return failed_call, (prompt_vector, response_vector)


def fmt_score(score):
    """As main._fmt_score before phase 28: "n/a", or the client's score as sent."""
    return "n/a" if score is None else score


def process_answer(store, bot_id, prompt, response, meta, vectors, quality_score=None,
                   after_save=None, on_ready=None, log=print, now=None, after_run=None):
    """Everything that happens to one answer inside one storage transaction. `meta` already
    has the day-1 flags; `vectors` is (prompt_vector, response_vector), or (None, None) for a
    failed call or an empty answer. Returns a dict; `duplicate` is True for a client retry.
    `now`: the incident clock (a replay's simulated time); None means the real time, as on the server.
    after_run(now): for an agent run, called once after_save has stored the run; returns the run
    watch's (reasons, opens) (runwatch.incident_reasons), which join this answer's incident step."""
    if store.output_exists(bot_id, meta["request_id"]):
        return {"duplicate": True}
    prompt_vector, response_vector = vectors
    failed_call = response_vector is None
    state = get_state(store, bot_id, on_ready=on_ready, log=log, now=now)
    level = state["state"]                     # learning | provisional | ready
    ready = level == "ready"

    # Per-answer detection (provisional and ready): distance to the 5th-nearest
    # baseline answer above the bot's threshold.
    distance = similarity = None
    is_anomaly = False
    if level != "learning" and state["baseline"] is not None and not failed_call:
        distance   = knn_distance(state["baseline"], response_vector)
        similarity = round(1.0 - distance, 4)
        is_anomaly = distance > state["threshold"]

    # M7 drift (system-computed, not the client's quality_score): CUSUM on the
    # distance z-score, and on the refusal/empty rate.
    cusum_result = {"alert": False, "message": ""}
    if level != "learning" and state["dist_cusum"] is not None and distance is not None:
        dist_alarm, z = state["dist_cusum"].update(distance)
        refusal_alarm = state["rate_cusum"].update(is_refusal_or_empty(response))
        if dist_alarm:
            cusum_result = {"alert": True, "type": "drift",
                            "message": (f"Answers are drifting away from normal: the running sum of distance "
                                        f"z-scores crossed {state['dist_cusum'].h:g} (this answer z = {z:.1f})")}
        elif refusal_alarm:
            cusum_result = {"alert": True, "type": "refusal_drift",
                            "message": (f"Refusals or empty answers are rising above this bot's usual "
                                        f"{state['rate_cusum'].p0:.0%}")}
    drift_alert = cusum_result["alert"]

    output_id = store.save_output(bot_id, prompt=prompt, response=response, quality_score=quality_score,
                                  is_anomaly=int(is_anomaly), similarity=similarity,
                                  prompt_embedding=prompt_vector, response_embedding=response_vector, meta=meta)
    if output_id is None:   # lost a race with an identical retry
        is_anomaly = drift_alert = False
    extra = after_save(output_id) if (after_save and output_id is not None) else None
    agent_reasons, agent_opens = after_run(now) if (after_run and output_id is not None) else ([], False)

    # Every alarm is stored for the dashboard (provisional and ready).
    if is_anomaly:
        msg = f"Distance {distance:.3f} to the 5th-nearest normal answer is above the threshold {state['threshold']:.3f}"
        store.save_alert(bot_id, "anomaly", f"Score: {fmt_score(quality_score)} | {msg}")
    if drift_alert:
        store.save_alert(bot_id, cusum_result["type"], cusum_result["message"])
    version_trigger = check_new_version(store, bot_id, meta) if ready and output_id is not None else None
    if version_trigger:
        store.save_alert(bot_id, "version_regression", version_trigger["message"])

    # M8: alarms become incidents. Messages go only through the incident: opened (with
    # the investigation note), escalated, resolved. Drift and version alarms need a
    # ready baseline; M14 day-1 quality reasons work from the first answer.
    incident_msgs, incident = [], None
    if ready and output_id is not None:
        alarms = ({cusum_result["type"]} if drift_alert else set()) | (
            {"version_regression"} if version_trigger else set())
        signal = (is_anomaly or bool(alarms) or meta["is_nonanswer"] or (meta["status"] or "") in HARD_STATUSES
                  or bool(meta["quality_flags"]) or bool(agent_reasons))
        incident_msgs, incident = incident_step(store, bot_id, alarms, signal, log=log, now=now,
                                                agent=(agent_reasons, agent_opens))
    elif output_id is not None and (meta["quality_flags"] or agent_reasons):
        incident_msgs, incident = incident_step(store, bot_id, set(), True, quality_only=True, log=log, now=now,
                                                agent=(agent_reasons, agent_opens))

    return {"duplicate": False, "state": state, "level": level, "ready": ready, "output_id": output_id,
            "distance": distance, "similarity": similarity, "is_anomaly": is_anomaly, "drift_alert": drift_alert,
            "version_trigger": version_trigger, "incident_msgs": incident_msgs, "incident": incident, "extra": extra,
            "agent_reasons": agent_reasons}


AGENT_PREFIX = "agent runs: "


def agent_only(incident):
    """An incident whose reasons all come from agent runs: no investigation (it reads answers)."""
    return bool(incident and incident["reasons"]) and all(r.startswith(AGENT_PREFIX) for r in incident["reasons"])
