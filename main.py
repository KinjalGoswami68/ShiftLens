# main.py

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import psycopg2
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
import hashlib
import uuid
from starlette.concurrency import run_in_threadpool
import re
from collections import deque
import os
import threading
import time
import numpy as np
import warnings
warnings.filterwarnings("ignore")

# Local-dev only, before anything makes HTTPS calls. No-op unless
# SHIFTLENS_DEV_TRUSTSTORE=1 (never set on Render or Actions).
import dev_truststore
dev_truststore.maybe_enable()


import budget
import tryit
import quality as day1     # M14 day-1 checks ("quality" is a local name in ingest)
import ask as ask_agent
import spotcheck
import review
import digest
import importer
import munito    # M15: Munito AI, new optional features only (off without MUNITO_API_KEY)
import munito_coverage
import munito_topics
import munito_weekly
from embeddings       import embed, get_model, model_state, MODEL_NAME
from detector         import (knn_distance, unit, baseline_stats, DistanceCUSUM, RateCUSUM,
                              is_refusal_or_empty)
from learning         import assess, ROLLING_ROWS, ROLLING_DELAY_H
from database import (
    list_digests,
    get_baseline_review,
    get_slack_webhook,
    set_slack_webhook,
    get_alert_destination,
    set_alert_destination,
    get_webhook_secret,
    save_run,
    list_runs,
    get_run,
    get_past_investigations,
    fetch_window,
    record_llm_usage, llm_usage_today,
    registrations_last_24h,
    connection,
    create_tables,
    ping,
    safe_error,
    ssl_mode,
    output_exists,
    delete_company,
    current_incident,
    save_incident,
    open_incidents,
    window_counts,
    link_investigation,
    company_name_by_id,
    list_incidents,
    get_incident,
    distance_series,
    version_timeline,
    bot_counts,
    get_learning,
    save_learning,
    accepted_rows,
    rows_by_ids,
    incident_open,
    count_version_rows,
    version_group,
    version_alert_exists,
    VERSION_FIELDS,
    register_company,
    get_company_by_api_key,
    save_output,
    save_alert,
    get_company_outputs,
    get_company_alerts,
    get_recent_scores,
    get_company_stats,
    bots_for_user,
    owned_bot,
    claim_bot,
    set_bot_key,
    new_api_key,
    add_account_event,
    add_account_event_once,
    list_account_events,
)
from alerts import send_slack_text
import alerts as alert_send
import safe_webhook
import auth
import secretbox
import incidents
import demo_feed
from investigation import run_investigation, check_version_group


# ---------------------------------------------------------------------------
# Database state
#
# The DB is checked at startup (inside lifespan, NOT at import time) and then
# re-checked at most once every DB_RECHECK_SECONDS, in a background thread
# started by /health, so /health itself never waits on the database. A DB
# failure is recorded here instead of crashing the process, because
# restarting the process cannot fix a database that is down.
# ---------------------------------------------------------------------------
DB_RECHECK_SECONDS = 30

# Reported by /health so a check from outside can tell which build is live
# (Render sets RENDER_GIT_COMMIT on every deploy; empty when run locally) and
# whether the process restarted (started_at changes on every start).
GIT_COMMIT = os.environ.get("RENDER_GIT_COMMIT", "")
STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")

db_state = {
    "status"      : "unknown",   # "ok" | "error: <ExceptionClass>" | "unknown"
    "checked_at"  : None,        # ISO-8601 UTC string of last check
    "checked_mono": 0.0,         # time.monotonic() of last check, for the TTL
    "tables_ready": False,       # True once create_tables() has succeeded
}
_db_check_lock = threading.Lock()


def _check_database():
    """
    Run one DB check and record the result in db_state.
    Until create_tables() has succeeded once, the check IS create_tables()
    (CREATE TABLE IF NOT EXISTS is safe to repeat), so the app heals itself
    when the DB comes back. After that, a plain SELECT 1 is enough.
    """
    try:
        if db_state["tables_ready"]:
            ping()
        else:
            create_tables()
            db_state["tables_ready"] = True
        new_status = "ok"
    except Exception as e:
        new_status = f"error: {type(e).__name__}"
        # One clear line, no URL. Only logged on a change to avoid log spam.
        if db_state["status"] != new_status:
            print(f"DATABASE UNAVAILABLE: {safe_error(e)}", flush=True)

    if new_status == "ok" and db_state["status"] not in ("ok", "unknown"):
        print("DATABASE RECOVERED", flush=True)

    db_state["status"]       = new_status
    db_state["checked_at"]   = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db_state["checked_mono"] = time.monotonic()


def _recheck_in_background():
    """Runs in a daemon thread; the caller already holds _db_check_lock."""
    try:
        _check_database()
    finally:
        _db_check_lock.release()


def _load_model():
    t0 = time.monotonic()
    try:
        get_model()
        embed(["warm-up"])   # first run allocates ONNX Runtime buffers
        print(f"Embedding model {MODEL_NAME} ready in {time.monotonic() - t0:.1f}s, "
              f"rss {_memory_mb()['rss_mb']} MB", flush=True)
    except Exception as e:
        print(f"EMBEDDING MODEL FAILED TO LOAD: {safe_error(e)}", flush=True)


def _memory_mb():
    """Current and peak resident memory in MB from /proc (Linux, i.e. Render);
    None elsewhere. Render's free instance has 512 MB."""
    out = {"rss_mb": None, "peak_rss_mb": None}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    out["rss_mb"] = round(int(line.split()[1]) / 1024)
                elif line.startswith("VmHWM:"):
                    out["peak_rss_mb"] = round(int(line.split()[1]) / 1024)
    except OSError:
        pass
    return out


@asynccontextmanager
async def lifespan(app):
    # Startup: try the DB once. Whatever happens, the server keeps starting.
    _check_database()
    # Load the embedding model in the background so /health answers at once;
    # the first /ingest waits for it (get_model() holds a lock while loading).
    threading.Thread(target=_load_model, name="model-load", daemon=True).start()
    threading.Thread(target=_incident_sweeper, name="incident-sweeper", daemon=True).start()
    demo_feed.start()   # Volt demo answers every 10 min, 09:00-21:00 IST (only if VOLT_API_KEY is set)
    digest.start(lambda cid, text: _notify(cid, text, {"type": "digest"}))  # M14: one digest per bot per day at DIGEST_AT_IST (20:30 IST)
    munito_weekly.start(lambda cid, text: _notify_own(cid, text, {"type": "weekly_report"}))   # M15: weekly report; nothing unless MUNITO_API_KEY + MUNITO_WEEKLY_REPORT=1
    print(f"Startup complete. database: {db_state['status']}", flush=True)
    yield
    # Shutdown: nothing to clean up (connections are opened per request).


app = FastAPI(
    lifespan = lifespan,
    title       = "ShiftLens",
    description = (
        "LLM Quality Monitoring. "
        "Detects when your AI starts giving wrong answers "
        "before your users notice."
    ),
    version = "2.0.0",

)


# CORS for the static UI on GitHub Pages (M11). Read-only GETs from listed origins.
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "https://shiftlens.pages.dev,https://kinjalgoswami68.github.io").split(",")
                if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET"],
                   allow_headers=["X-API-Key"], allow_credentials=False, max_age=600)


# The cross-origin writes the Pages site needs; every other write stays same-origin only.
CORS_WRITE_PATHS = re.compile(r"^/(register|try|bot/slack|bot/alerts|bot/alerts/test|incidents/\d+/ask|demo/volt/incidents/\d+/ask)$")


@app.middleware("http")
async def register_cors(request: Request, call_next):
    """POST from the Pages origin to CORS_WRITE_PATHS (/register, /try, the ask endpoints).
    Added after CORSMiddleware, so it runs first and answers their preflight itself."""
    origin = request.headers.get("origin")
    if not CORS_WRITE_PATHS.match(request.url.path) or origin not in CORS_ORIGINS:
        return await call_next(request)
    if request.method == "OPTIONS":
        return Response(status_code=200, headers={
            "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": "Content-Type, X-API-Key", "Access-Control-Max-Age": "600", "Vary": "Origin"})
    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Expose-Headers"] = "Retry-After"
    response.headers["Vary"] = "Origin"
    return response


# Registration limits (POST /register is public and reachable from the browser).
REGISTER_PER_IP_HOUR = int(os.environ.get("REGISTER_PER_IP_HOUR", "5"))
REGISTER_PER_DAY     = int(os.environ.get("REGISTER_PER_DAY", "50"))
_ip_source_logged = False


class HourlyLimiter:
    """At most `limit` hits per client IP per rolling hour. Memory only (a restart resets it);
    addresses are never stored elsewhere or logged."""

    def __init__(self, limit):
        self.limit, self.hits, self.lock = limit, {}, threading.Lock()

    def wait(self, ip):
        """Seconds until this IP may go again (0 = allowed now)."""
        now = time.monotonic()
        with self.lock:
            q = self.hits.setdefault(ip, deque())
            while q and now - q[0] > 3600:
                q.popleft()
            return 0 if len(q) < self.limit else int(3600 - (now - q[0])) + 1

    def record(self, ip):
        with self.lock:
            self.hits.setdefault(ip, deque()).append(time.monotonic())
            if len(self.hits) > 10_000:          # bound memory: drop IPs with no recent hit
                for k in [k for k, q in self.hits.items() if not q or time.monotonic() - q[-1] > 3600]:
                    self.hits.pop(k, None)


_register_limit = HourlyLimiter(REGISTER_PER_IP_HOUR)


def _client_ip(request: Request):
    """Client IP behind Render's proxy. CF-Connecting-IP / True-Client-IP are set by the
    edge (a client cannot forge them through it); X-Forwarded-For's first entry and the
    socket address are fallbacks. Logs which header was used once, never the address."""
    global _ip_source_logged
    for h in ("cf-connecting-ip", "true-client-ip", "x-forwarded-for"):
        v = request.headers.get(h)
        if v:
            src, ip = h, v.split(",")[0].strip()
            break
    else:
        src, ip = "socket", (request.client.host if request.client else "unknown")
    if not _ip_source_logged:
        _ip_source_logged = True
        print(f"client ip taken from {src}", flush=True)
    return ip


def _register_ip_wait(ip):
    return _register_limit.wait(ip)


def _register_ip_record(ip):
    _register_limit.record(ip)


@app.exception_handler(psycopg2.OperationalError)
async def database_unavailable(request: Request, exc: psycopg2.OperationalError):
    """
    A DB failure that survived the connect retry is a temporary outage, not
    a bug: answer 503 + Retry-After so clients know to retry, and log one
    redacted line instead of a 60-line traceback. The transaction was
    already rolled back by database.connection().
    """
    print(f"DB UNAVAILABLE on {request.method} {request.url.path}: {safe_error(exc)}", flush=True)
    return JSONResponse(
        status_code = 503,
        content     = {"detail": "Database temporarily unavailable. Retry shortly."},
        headers     = {"Retry-After": "5"},
    )


# ---------------------------------------------------------------------------
# Learning state per company (M6, learning.py):
#   learning -> provisional (flags on the dashboard only) -> ready (Slack + investigations)
# Per-answer detection: distance to the 5th-nearest baseline answer above the
# company's threshold (99th percentile of the baseline's own kNN distances).
# The state is rebuilt from stored vectors (never re-embedded) every
# REASSESS_LEARNING accepted answers while not ready, and every REFRESH_EVERY
# answers or REFRESH_SECONDS once ready.
# ---------------------------------------------------------------------------
REASSESS_LEARNING = 10
REFRESH_EVERY     = 100
REFRESH_SECONDS   = 3600
ASSESS_MAX_ROWS   = 300    # assessment cost grows with rows^2; ~2 s at 300 on Render's 0.1 CPU

_cache = {}   # company_id -> state dict (see _build_state)


def _baseline_rows(conn, company_id, learning):
    """Before ready: the latest accepted answers. Once ready: the frozen anchor plus
    accepted answers older than ROLLING_DELAY_H (not refreshed during an incident)."""
    if learning["state"] != "ready":
        return accepted_rows(conn, company_id, limit=ROLLING_ROWS), False
    anchor = rows_by_ids(conn, learning["anchor_ids"] or [])
    if incident_open(conn, company_id):
        cached = _cache.get(company_id)
        if cached and cached.get("rows"):
            return cached["rows"], True          # frozen while the incident is open
        rolling = []
    else:
        rolling = accepted_rows(conn, company_id, limit=ROLLING_ROWS, older_than_hours=ROLLING_DELAY_H)
    seen, rows = set(), []
    for r in list(anchor) + list(rolling):
        if r[0] not in seen:
            seen.add(r[0])
            rows.append(r)
    return rows, False


def _drift_monitors(vectors, rows, previous=None):
    """M7: CUSUM on the z-score of each answer's kNN distance, and a Bernoulli CUSUM
    on the refusal/empty rate, both against this company's own baseline. Running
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


def _build_state(conn, company_id, previous=None):
    learning = get_learning(conn, company_id) or {"state": "learning", "anchor_ids": None}
    rows, frozen = _baseline_rows(conn, company_id, learning)
    rows = sorted(rows, key=lambda r: r[1])[-ASSESS_MAX_ROWS:] if len(rows) > ASSESS_MAX_ROWS else rows
    vectors = np.array([r[2] for r in rows], dtype=np.float32) if rows else np.zeros((0, 384), np.float32)
    a = assess(vectors, [r[1] for r in rows])
    state = "ready" if learning["state"] == "ready" else a["state"]   # once ready, stays ready
    if state != learning["state"] or a["threshold"] != learning.get("threshold"):
        save_learning(conn, company_id, state, a["threshold"], a["low"], a["high"],
                      anchor_ids=[r[0] for r in rows] if state == "ready" else None)
        if state == "ready" and learning["state"] != "ready":
            # M14 step 5: review what is about to be frozen as normal (background, never blocks ingest)
            threading.Thread(target=review.run, args=(company_id, None, [r[0] for r in rows], lambda cid, text: _notify(cid, text, {"type": "baseline_review"})),
                             daemon=True, name="baseline-review").start()
        if state != learning["state"]:
            print(f"company {company_id}: {learning['state']} -> {state} "
                  f"(n={a['n']}, {a['hours']} h, threshold {a['threshold']} +/- {a['margin_pct']}%)", flush=True)
    return {
        "state"        : state,
        "assessment"   : a,
        "rows"         : rows,
        "baseline"     : unit(vectors) if len(vectors) else None,
        "threshold"    : a["threshold"],
        "frozen"       : frozen,
        **_drift_monitors(vectors, rows, previous),
        "since_build"  : 0,
        "built_at"     : time.monotonic(),
    }


def _get_state(conn, company_id):
    st = _cache.get(company_id)
    if st is not None:
        st["since_build"] += 1
        due = (st["since_build"] >= REASSESS_LEARNING if st["state"] != "ready"
               else st["since_build"] >= REFRESH_EVERY or time.monotonic() - st["built_at"] > REFRESH_SECONDS)
        if not due:
            return st
    _cache[company_id] = _build_state(conn, company_id, previous=st)
    return _cache[company_id]


def _public_state(st):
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


class RegisterData(BaseModel):
    company_name: str


class OutputData(BaseModel):
    """
    One chatbot exchange. Only prompt and response are required; every other
    field is optional and stored as NULL (= unknown) when missing, so old
    clients keep working.
    """
    prompt        : str
    response      : str
    quality_score : Optional[float] = Field(None, ge=0.0, le=10.0,
                                            description="Display only (client's own rating).")
    request_id    : Optional[str] = Field(None, max_length=128,
                                          description="Client id for this exchange; a repeat is ignored (safe retries).")
    prompt_version: Optional[str] = Field(None, max_length=128)
    model_version : Optional[str] = Field(None, max_length=128)
    status        : Optional[str] = Field(None, max_length=32,
                                          description="e.g. ok, error, timeout, refused.")
    latency_ms    : Optional[int] = Field(None, ge=0, le=3_600_000)
    session_id    : Optional[str] = Field(None, max_length=256,
                                          description="Stored only as a hash.")
    context       : Optional[str] = Field(None, max_length=20000,
                                          description="Documents the answer should be grounded in. Used for a spot-check, never stored or logged.")


@app.get("/")
def root():
    return {
        "system" : "ShiftLens",
        "version": "2.0.0",
        "status" : "running",
        "docs"   : "/docs",
        "quickstart": [
            "Step 1: POST /register  with {company_name}",
            "Step 2: Copy api_key from response",
            "Step 3: POST /ingest with X-API-Key header; ShiftLens learns what normal looks like (learning -> provisional -> ready)",
            "Step 4: GET  /dashboard with X-API-Key to see monitoring data"
        ]
    }

# Any company registers here.
# Receives unique API key.
# Uses that key for all future requests.
# ---- "Try without code" (M13): same detection + investigation on pasted answers ----------
# Nothing is stored except the count in llm_usage; answer text is never logged.
_try_limit = HourlyLimiter(budget.TRIES_PER_IP_HOUR)
_try_busy = threading.Lock()          # one try at a time: Render free has 0.1 CPU


def _try_in_thread(before, after):
    import investigation as _inv
    _inv.usage_start()
    try:
        return tryit.run(before, after), _inv.usage_take()
    except Exception:
        _inv.usage_take()
        raise


@app.post("/try")
async def try_without_code(request: Request):
    body = await request.body()
    if len(body) > tryit.MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"Too large: at most {tryit.MAX_BYTES // 1000} KB per try.")
    try:
        import json as _json
        before, after = tryit.validate(_json.loads(body or b"null"))
    except (ValueError, tryit.TryInvalid) as e:
        raise HTTPException(status_code=400, detail=str(e) if isinstance(e, tryit.TryInvalid) else "Body is not valid JSON.")
    ip = _client_ip(request)
    wait = _try_limit.wait(ip)
    if wait:
        return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
            "detail": f"At most {budget.TRIES_PER_IP_HOUR} tries per hour from one address.", "retry_after_s": wait})
    if not _try_busy.acquire(blocking=False):
        return JSONResponse(status_code=429, headers={"Retry-After": "60"}, content={
            "detail": "Someone else's try is running (the free server does one at a time). Try again in a minute.",
            "retry_after_s": 60})
    try:
        with connection() as conn:
            tokens = llm_usage_today(conn, model=budget.ASK_MODEL)["tokens"]
            tries = llm_usage_today(conn, kind="try")["units"]
        ok, msg, retry_after = budget.decide("try", tokens, tries)
        if not ok:
            return JSONResponse(status_code=429, headers={"Retry-After": str(retry_after)},
                                content={"detail": msg, "retry_after_s": retry_after})
        _try_limit.record(ip)
        try:
            result, calls = await run_in_threadpool(_try_in_thread, before, after)
        except tryit.TryInvalid as e:
            raise HTTPException(status_code=400, detail=str(e))
        with connection() as conn:
            record_llm_usage(conn, budget.ASK_MODEL, "try", 0, units=1, requests=len(calls),
                             tokens=sum(t for _, t in calls))
        t = result["timings_s"]
        print(f"try: {len(before)}+{len(after)} answers, embed {t['embed']}s, total {t['total']}s, "
              f"incident={'yes' if result['incident'] else 'no'}, llm calls {len(calls)}", flush=True)
        return result
    finally:
        _try_busy.release()


# ---- History import (M14 step 7) ----------------------------------------------------------
class ImportAnswer(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=20000)
    response: str = Field(..., min_length=1, max_length=20000)
    t: Optional[str] = Field(None, max_length=40, description="ISO time of the original answer")
    request_id: Optional[str] = Field(None, max_length=128)
    prompt_version: Optional[str] = Field(None, max_length=128)
    model_version: Optional[str] = Field(None, max_length=128)


class ImportBody(BaseModel):
    answers: list[ImportAnswer] = Field(..., min_length=1, max_length=importer.BATCH_MAX)


def _after_import(company_id):
    """Re-assess learning on the imported answers (may make the bot ready -> baseline review)."""
    try:
        _cache.pop(company_id, None)
        with connection() as conn:
            _build_state(conn, company_id)
    except Exception as e:
        print(f"re-assess after import failed for company {company_id}: {type(e).__name__}", flush=True)


@app.post("/ingest/batch", status_code=202)
def ingest_batch(data: ImportBody, x_api_key: Optional[str] = Header(None)):
    """Import past answers to build the baseline at once. Never opens incidents or sends Slack."""
    _require_api_key(x_api_key)
    company = _authenticate(x_api_key)
    if importer.queue_full():
        return JSONResponse(status_code=429, headers={"Retry-After": "60"}, content={
            "detail": "The import queue is full. Try again in a minute.", "retry_after_s": 60})
    # check the cap and count the rows in one transaction BEFORE queuing: if the DB is down the
    # client gets a 503 and nothing was queued, so retrying the same batch cannot import it twice
    with connection() as conn:
        done_today = llm_usage_today(conn, kind="import", company_id=company["id"])["units"]
        room = importer.IMPORT_PER_BOT_DAY - done_today
        rows = [a.model_dump() for a in data.answers][:max(0, room)]
        if rows:
            record_llm_usage(conn, "-", "import", company["id"], units=len(rows))
    if not rows:
        wait = budget.seconds_to_reset()
        return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
            "detail": f"At most {importer.IMPORT_PER_BOT_DAY} imported answers per bot per day.", "retry_after_s": wait})
    if not importer.submit(company["id"], rows, _after_import):   # filled up meanwhile (rare): rows stay counted
        return JSONResponse(status_code=429, headers={"Retry-After": "60"}, content={
            "detail": "The import queue is full. Try again in a minute.", "retry_after_s": 60})
    return {"accepted": len(rows), "skipped_over_daily_cap": len(data.answers) - len(rows),
            "imported_today": done_today + len(rows), "daily_cap": importer.IMPORT_PER_BOT_DAY}


@app.post("/register")
def register(data: RegisterData, request: Request):
    name = data.company_name.strip() if data.company_name else ""

    if not name:
        raise HTTPException(
            status_code = 400,
            detail      = "company_name cannot be empty"
        )

    if len(name) < 2:
        raise HTTPException(
            status_code = 400,
            detail      = "company_name must be at least 2 characters"
        )

    if len(name) > 100:
        raise HTTPException(
            status_code = 400,
            detail      = "company_name must be under 100 characters"
        )

    ip = _client_ip(request)
    wait = _register_ip_wait(ip)
    if wait:
        return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
            "detail": f"Too many registrations from this address: at most {REGISTER_PER_IP_HOUR} per hour.",
            "retry_after_s": wait})
    with connection() as conn:
        count, oldest = registrations_last_24h(conn)
        if count >= REGISTER_PER_DAY:
            wait = 3600 if oldest is None else max(
                60, int((oldest + timedelta(hours=24) - datetime.now(timezone.utc)).total_seconds()) + 1)
            print(f"/register: daily cap reached ({count}/{REGISTER_PER_DAY})", flush=True)
            return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
                "detail": f"Registration is paused: at most {REGISTER_PER_DAY} new companies per day. Try later.",
                "retry_after_s": wait})
        result = register_company(conn, name)
    _register_ip_record(ip)

    return {
        "success"     : True,
        "company_name": name,
        "company_id"  : result["company_id"],
        "api_key"     : result["api_key"],
        "next_steps"  : {
            "1_save_key" : "Save your api_key — it cannot be retrieved again",
            "2_send_data": f"POST to /ingest with header X-API-Key: {result['api_key']}",
            "3_learning" : "After 30+ answers over 2+ hours with a stable threshold, Slack alerts start (state: ready)",
            "4_dashboard": "GET /dashboard with your API key to see monitoring data"
        }
    }

@app.get("/health")
def health():
    """
    Always 200 while the process is alive. The body reports the database.

    Why 200 even when the DB is down: if this returned 500, Render would
    restart a process whose code is fine, which cannot fix Supabase and
    turns a DB outage into a restart loop. The "database" field makes the
    outage visible to anyone reading the body (dashboard, test_real.py, you).

    Never touches the database itself: it returns the cached db_state. If
    the cache is older than DB_RECHECK_SECONDS, it starts ONE background
    re-check (full CONNECT_TIMEOUT, since a connect alone can take seconds)
    and still answers immediately with the cached value. The next call after
    the re-check finishes sees the new result.
    """
    stale = time.monotonic() - db_state["checked_mono"] > DB_RECHECK_SECONDS
    if stale and _db_check_lock.acquire(blocking=False):
        try:
            threading.Thread(
                target=_recheck_in_background, name="db-recheck", daemon=True
            ).start()
        except Exception:
            _db_check_lock.release()   # thread never started, free the lock
            raise

    db_ok = db_state["status"] == "ok"
    return {
        "status"             : "healthy" if db_ok else "degraded",
        "version"            : "2.0.0",
        "database"           : db_state["status"],
        "database_checked_at": db_state["checked_at"],
        "commit"             : GIT_COMMIT,
        "started_at"         : STARTED_AT,
        "embedding_model"    : model_state["status"],
        "db_ssl"             : ssl_mode(),
        "data_key"           : "ok" if secretbox.available() else "missing",   # never any part of the key
        **_memory_mb(),
        "timestamp"          : datetime.now(timezone.utc).isoformat(timespec="seconds")
    }




def _require_api_key(x_api_key):
    if not x_api_key:
        raise HTTPException(
            status_code = 401,
            detail      = "Missing X-API-Key header"
        )


def _company_or_401(conn, x_api_key):
    company = get_company_by_api_key(conn, x_api_key)
    if not company:
        raise HTTPException(
            status_code = 401,
            detail      = "Invalid API key"
        )
    return company


def _authenticate(x_api_key):
    """Company for this key (one short DB connection, no cache: a rotated or revoked key stops
    working at once); else 401. `_scope` makes the key routes' reads run as the app role limited
    to this one bot (database.connection(scope=...))."""
    with connection() as conn:
        company = _company_or_401(conn, x_api_key)
    return {**company, "_scope": ("bot", company["id"])}


# One DB connection per request: opened by `with connection()`, shared by
# every query, committed and closed when the block ends. Slack alerts are
# collected during the block and sent only after it, so a slow Slack call
# never holds a DB connection open.

@app.post("/ingest")
def ingest(
    data      : OutputData,
    x_api_key : Optional[str] = Header(None)
):
    # Validation that needs no database runs before a connection is opened.
    _require_api_key(x_api_key)

    prompt   = data.prompt.strip()   if data.prompt   else ""
    response = data.response.strip() if data.response else ""

    if not prompt:
        raise HTTPException(
            status_code = 400,
            detail      = "prompt cannot be empty"
        )

    # Key first (cheap), then the expensive embedding with NO connection open,
    # then one connection for all reads and writes.
    return _ingest_core(_authenticate(x_api_key), data)


def _ingest_core(company, data, after_save=None):
    """One answer, after the key check: store, detect, incident. `after_save(conn, output_id)`
    runs inside the same transaction once the answer is stored (POST /runs stores the run
    there); its result is returned under "run"."""
    prompt   = data.prompt.strip()   if data.prompt   else ""
    response = data.response.strip() if data.response else ""
    quality    = data.quality_score   # optional, display only
    company_id = company["id"]
    meta       = _meta(data, company_id)
    meta["is_nonanswer"] = is_refusal_or_empty(response)
    # Phase 25: an empty answer or a failed call (status error/timeout/failed) is stored and
    # counted (day-1 flags, incident rules), but never embedded, never compared with the
    # baseline and never part of it (database.accepted_rows), and never spot-checked.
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

    with connection() as conn:
        # A client retry with the same request_id: already stored, do nothing.
        if output_exists(conn, company_id, meta["request_id"]):
            return {"status": "duplicate", "request_id": meta["request_id"],
                    "message": "Already received; nothing stored."}

        state = _get_state(conn, company_id)
        level = state["state"]                     # learning | provisional | ready
        ready = level == "ready"

        # Per-answer detection (provisional and ready): distance to the 5th-nearest
        # baseline answer above the company's threshold.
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

        output_id = save_output(
            conn,
            company_id    = company_id,
            prompt        = prompt,
            response      = response,
            quality_score = quality,
            is_anomaly    = int(is_anomaly),
            similarity    = similarity,
            prompt_embedding   = prompt_vector,
            response_embedding = response_vector,
            meta          = meta,
        )
        if output_id is None:   # lost a race with an identical retry
            is_anomaly = drift_alert = False
        extra = after_save(conn, output_id) if (after_save and output_id is not None) else None

        # Every alarm is stored for the dashboard (provisional and ready).
        if is_anomaly:
            msg = f"Distance {distance:.3f} to the 5th-nearest normal answer is above the threshold {state['threshold']:.3f}"
            save_alert(conn, company_id=company_id, alert_type="anomaly",
                       message=f"Score: {_fmt_score(quality)} | {msg}")
        if drift_alert:
            save_alert(conn, company_id=company_id, alert_type=cusum_result["type"], message=cusum_result["message"])
        version_trigger = _check_new_version(conn, company_id, meta) if ready and output_id is not None else None
        if version_trigger:
            save_alert(conn, company_id=company_id, alert_type="version_regression",
                       message=version_trigger["message"])

        # M8: alarms become incidents. Slack goes only through the incident: opened (with
        # the investigation note), escalated, resolved. Drift and version alarms need a
        # ready baseline; M14 day-1 quality reasons work from the first answer.
        incident_msgs, incident = [], None
        if ready and output_id is not None:
            alarms = ({cusum_result["type"]} if drift_alert else set()) | (
                {"version_regression"} if version_trigger else set())
            signal = (is_anomaly or bool(alarms) or meta["is_nonanswer"] or (meta["status"] or "") in HARD_STATUSES
                      or bool(meta["quality_flags"]))
            incident_msgs, incident = _incident_step(conn, company_id, alarms, signal)
        elif output_id is not None and meta["quality_flags"]:
            incident_msgs, incident = _incident_step(conn, company_id, set(), True, quality_only=True)
    # <- transaction committed and connection closed here

    # M14 step 4: a fixed sample of answers gets an LLM spot-check in the background; the
    # context (RAG documents) goes only into that in-memory queue and is never stored.
    if output_id is not None and not failed_call and spotcheck.sampled(company_id, meta["request_id"] or output_id):
        spotcheck.submit(output_id, company_id, prompt, response, data.context)
    # M15 (Munito, off unless MUNITO_API_KEY and MUNITO_FULL_COVERAGE=1): answers with context
    # that the sample above did NOT pick; stored in coverage_check, never in spot_check.
    if output_id is not None and not failed_call and munito_coverage.wanted(company_id, meta["request_id"] or output_id, data.context):
        munito_coverage.submit(output_id, company_id, prompt, response, data.context)

    for action in incident_msgs:
        if action == "open" and ready:
            _schedule_investigation(company_id, company["company_name"], trigger=version_trigger,
                                    incident=incident)
        else:   # not ready yet: no baseline to investigate against, the reasons say what is wrong
            _notify(company_id, _incident_text(company["company_name"], incident, action),
                    _incident_event(company["company_name"], incident, action))

    return {
        "status"          : level,
        **_public_state(state),
        "is_anomaly"      : bool(is_anomaly),
        "quality_flags"   : meta["quality_flags"],
        "qa_relevance"    : meta["qa_relevance"],
        "drift_alert"     : bool(drift_alert),
        "distance"        : None if distance is None else round(distance, 4),
        "similarity"      : similarity,
        "incident"        : None if not incident else {"id": incident["id"], "status": incident["status"],
                                                       "severity": incident["severity"]},
        "company"         : company["company_name"],
        "id"              : output_id,
        "request_id"      : meta["request_id"],
        "timestamp"       : datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **({"run": extra} if after_save else {}),
    }


# ---------------------------------------------------------------------------
# Phase 25: agent runs. One run = one user question: model calls, tool steps, one final answer.
# Tool arguments and results are never sent or stored: per step only the tool name, ok/error,
# duration, whether that status was exact or guessed by the SDK, and a keyed hash of the
# arguments (made on the client with a secret the server never sees).
# ---------------------------------------------------------------------------
RUN_MAX_STEPS = 100


class RunStep(BaseModel):
    tool         : str = Field(..., min_length=1, max_length=100)
    ok           : Optional[bool] = Field(None, description="true / false; null when unknown")
    ms           : Optional[int] = Field(None, ge=0, le=3_600_000, description="duration; approximate when guessed")
    status_source: Literal["exact", "guessed"] = Field("exact", description="exact: from your code; guessed: by the SDK")
    args_hash    : Optional[str] = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
                                         description="keyed hash of the arguments, to spot repeated calls")


class RunBody(BaseModel):
    question      : str = Field(..., min_length=1, max_length=20000)
    answer        : str = Field("", max_length=20000, description="the final answer; may be empty")
    steps         : list[RunStep] = Field(default_factory=list, max_length=RUN_MAX_STEPS)
    model_calls   : int = Field(1, ge=0, le=1000)
    status        : Literal["ok", "error", "timeout", "incomplete"] = "ok"
    duration_ms   : Optional[int] = Field(None, ge=0, le=3_600_000)
    request_id    : Optional[str] = Field(None, max_length=128)
    prompt_version: Optional[str] = Field(None, max_length=128)
    model_version : Optional[str] = Field(None, max_length=128)
    tools_version : Optional[str] = Field(None, max_length=128)
    session_id    : Optional[str] = Field(None, max_length=256)
    context       : Optional[str] = Field(None, max_length=20000)


def run_summary(steps):
    """(failed_steps, max_repeat): calls that failed, and the most calls of one tool with the
    same arguments (same tool when no argument hash was sent) in this run."""
    failed = sum(1 for st in steps if st.ok is False)
    counts = {}
    for st in steps:
        key = (st.tool, st.args_hash)
        counts[key] = counts.get(key, 0) + 1
    return failed, max(counts.values(), default=0)


@app.post("/runs")
def post_run(data: RunBody, x_api_key: Optional[str] = Header(None)):
    """One agent run: its final answer is checked exactly like POST /ingest (same row in
    outputs, same detection), and the run with its steps is stored in the same transaction."""
    _require_api_key(x_api_key)
    if not data.question.strip():
        raise HTTPException(status_code=400, detail="question cannot be empty")
    company = _authenticate(x_api_key)
    rid = (data.request_id or "").strip() or f"run-{uuid.uuid4()}"
    failed, repeat = run_summary(data.steps)
    run = {"request_id": rid, "status": data.status, "prompt_version": data.prompt_version,
           "model_version": data.model_version, "tools_version": data.tools_version,
           "model_calls": data.model_calls, "steps_count": len(data.steps), "failed_steps": failed,
           "max_repeat": repeat, "duration_ms": data.duration_ms,
           "steps": [[st.tool, st.ok, st.ms, st.status_source, st.args_hash] for st in data.steps]}
    answer = OutputData(prompt=data.question, response=data.answer, request_id=rid,
                        prompt_version=data.prompt_version, model_version=data.model_version,
                        status=data.status, latency_ms=data.duration_ms, session_id=data.session_id,
                        context=data.context)

    def store(conn, output_id):
        run_id = save_run(conn, company["id"], output_id, run)
        return {"id": run_id, "steps": run["steps_count"], "failed_steps": failed, "max_repeat": repeat}
    return _ingest_core(company, answer, after_save=store)


def _runs_for(company, limit):
    with connection(scope=company.get("_scope")) as conn:
        return {"company": company["company_name"], "runs": list_runs(conn, company["id"], max(1, min(int(limit), 200)))}


def _run_for(company, run_id):
    with connection(scope=company.get("_scope")) as conn:
        run = get_run(conn, company["id"], run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return {"company": company["company_name"], "run": run}


@app.get("/runs")
def runs_list(x_api_key: Optional[str] = Header(None), limit: int = 50):
    _require_api_key(x_api_key)
    return _runs_for(_authenticate(x_api_key), limit)


@app.get("/runs/{run_id}")
def run_detail(run_id: int, x_api_key: Optional[str] = Header(None)):
    _require_api_key(x_api_key)
    return _run_for(_authenticate(x_api_key), run_id)


def _meta(data, company_id):
    """Optional metadata from the request, cleaned. session_id is never stored:
    only SHA-256 of company id + session id, so it cannot be matched across companies."""
    clean = lambda v: (v.strip() or None) if isinstance(v, str) else v
    session = clean(data.session_id)
    status  = clean(data.status)
    return {
        "request_id"    : clean(data.request_id),
        "prompt_version": clean(data.prompt_version),
        "model_version" : clean(data.model_version),
        "status"        : status.lower() if status else None,
        "latency_ms"    : data.latency_ms,
        "session_hash"  : hashlib.sha256(f"{company_id}:{session}".encode()).hexdigest() if session else None,
    }


# ---------------------------------------------------------------------------
# M9: investigation trigger. Runs inside this process in a background thread.
# Caps (1 per company per 30 min, 20 per day) live in the database
# (database.claim_investigation_slot), so they hold across restarts.
# ---------------------------------------------------------------------------
INVESTIGATION_SETTLE_S  = int(os.environ.get("INVESTIGATION_SETTLE_SECONDS", "60"))
INVESTIGATIONS_ENABLED  = os.environ.get("INVESTIGATIONS_ENABLED", "1") == "1"
_pending_investigations = set()
_pending_lock           = threading.Lock()


VERSION_CHECK_AT = (10, 30)   # check a new version when it has this many answers


def _check_new_version(conn, company_id, meta):
    """Version regression trigger (see investigation.check_version_group).
    Returns a trigger dict, or None. Each field/value alerts at most once."""
    for field in VERSION_FIELDS:
        value = meta.get(field)
        if not value or count_version_rows(conn, company_id, field, value) not in VERSION_CHECK_AT:
            continue
        if version_alert_exists(conn, company_id, field, value):
            continue
        first, base, group = version_group(conn, company_id, field, value)
        if first is None or not base:      # nothing earlier to compare with
            continue
        signals = check_version_group(base, group, field, value)
        if signals:
            return {"type": "version_regression", "field": field, "value": value, "first_seen": first,
                    "signals": signals,
                    "message": f"[{field}={value}] answers changed after {field} became '{value}': "
                               + "; ".join(s["signal"].replace("_", " ") for s in signals)}
    return None


def _schedule_investigation(company_id, company_name, trigger=None, incident=None):
    """Background thread: wait for more of the incident to arrive, investigate, then
    send the incident's 'opened' Slack message with the investigation note in it
    (one message, not two). If the investigation is skipped (caps, disabled), the
    'opened' message is sent without a note."""
    with _pending_lock:
        if company_id in _pending_investigations:
            return
        _pending_investigations.add(company_id)

    def work():
        try:
            time.sleep(INVESTIGATION_SETTLE_S)
            result = None
            if INVESTIGATIONS_ENABLED:
                start = incident["opened_at"] - timedelta(minutes=incidents.WINDOW_MINUTES) if incident else None
                result = run_investigation(company_id, company_name, send_slack=None, trigger=trigger, start=start)
                if result:      # M15 (Munito, off by default): name new-topic clusters, after the note
                    munito_topics.submit(result["id"], company_id)
            if incident:
                text = _incident_text(company_name, incident, "open", note=result["text"] if result else None)
                sent = _notify(company_id, text, _incident_event(company_name, incident, "open", result))
                if result:
                    with connection() as conn:
                        link_investigation(conn, result["id"], incident["id"], sent)
        except Exception as e:
            print(f"Investigation thread error: {safe_error(e)}", flush=True)
        finally:
            with _pending_lock:
                _pending_investigations.discard(company_id)

    threading.Thread(target=work, name=f"investigate-{company_id}", daemon=True).start()
    print(f"Investigation scheduled for company {company_id} in {INVESTIGATION_SETTLE_S}s", flush=True)


# ---------------------------------------------------------------------------
# M8: incidents (state machine in incidents.py)
# ---------------------------------------------------------------------------
HARD_STATUSES   = {"error", "timeout", "failed", "failure"}
SWEEP_SECONDS   = int(os.environ.get("INCIDENT_SWEEP_SECONDS", "120"))
SEV_LABEL       = {1: "SEV1", 2: "SEV2", 3: "SEV3"}


# Alert routing. Phase 24: one destination per bot (Slack or Discord), set by the bot's owner; it
# gets incidents, the daily digest, baseline reviews and the weekly report. Without one, the owner's
# SLACK_WEBHOOK_URL for the owner's bots only (OWNER_COMPANY_IDS, Volt by default); every other bot
# is dashboard only (owner's decision, 2026-11-12). At most 3 messages per incident, whatever the
# destination (incidents.slack_allowed).
OWNER_COMPANY_IDS = {int(x) for x in os.environ.get("OWNER_COMPANY_IDS", "12").split(",") if x.strip()}
_webhooks = {}                      # company_id -> ((destination, url) or (None, None), fetched at); 60 s, memory only


def _bot_alerts(company_id):
    """(destination, url) of a bot's alerts; 60 s cache in memory."""
    return _bot_alert_settings(company_id)[:2]


def _bot_alert_settings(company_id):
    """(destination, url, webhook signing secret or None); 60 s cache in memory only."""
    hit = _webhooks.get(company_id)
    if hit and time.monotonic() - hit[1] < 60:
        return hit[0]
    try:
        with connection() as conn:
            dest, url = get_alert_destination(conn, company_id)
            secret = get_webhook_secret(conn, company_id) if dest == "webhook" else None
        value = (dest, url, secret)
    except Exception:
        value = hit[0] if hit else (None, None, None)
    _webhooks[company_id] = (value, time.monotonic())
    return value


def _bot_webhook(company_id):
    """The bot's own Slack webhook, if Slack is its destination (old callers)."""
    dest, url = _bot_alerts(company_id)
    return url if dest == "slack" else None


def _alerts_view(company_id):
    dest, url = _bot_alerts(company_id)
    return {"slack": {"connected": dest == "slack", "ends_with": url[-4:] if dest == "slack" else None},
            "alerts": {"destination": dest, "ends_with": url[-4:] if url else None,
                       "available": list(ALERT_CHOICES)}}


def _notify(company_id, text, event=None):
    """One message to the bot's own destination, else the owner's Slack for the owner's bots.
    event: {"type": ..., structured fields}; only the plain webhook uses it."""
    dest, url, secret = _bot_alert_settings(int(company_id))
    if dest:
        return alert_send.send(dest, url, text, event=event, secret=secret, company_id=int(company_id))
    if int(company_id) in OWNER_COMPANY_IDS:
        return send_slack_text(text)
    return False


def _notify_own(company_id, text, event=None):
    """M15 weekly report: the bot's own destination only (never the owner's fallback)."""
    dest, url, secret = _bot_alert_settings(int(company_id))
    return alert_send.send(dest, url, text, event=event, secret=secret, company_id=int(company_id)) if dest else False


APP_INCIDENT_URL = os.environ.get("APP_URL", "https://shiftlens.pages.dev/app/").rstrip("/") + "/#/incidents/{id}"


def _incident_event(company_name, inc, action, result=None):
    """Structured fields of an incident message for the plain webhook (docs/API.md)."""
    kind = {"open": "incident.opened", "escalate": "incident.escalated", "resolve": "incident.resolved"}[action]
    iso = lambda t: t.isoformat(timespec="seconds") if t else None
    event = {"type": kind, "bot_name": company_name, "incident": {
        "id": inc["id"], "severity": SEV_LABEL[inc["severity"]], "status": inc["status"],
        "reasons": list(inc["reasons"]), "opened_at": iso(inc["opened_at"]), "closed_at": iso(inc.get("closed_at")),
        "flapping": bool(inc.get("flapping")), "url": APP_INCIDENT_URL.format(id=inc["id"])}}
    if result and result.get("report"):
        r = result["report"]
        event["note"] = {"investigation_id": result.get("id"), "cause": r.get("cause"),
                         "confidence": r.get("confidence"), "headline": r.get("headline"),
                         "claims": [{"text": c.get("text"), "evidence_ids": c.get("evidence_ids", [])}
                                    for c in r.get("claims", [])],
                         "example_request_ids": r.get("example_ids", []),
                         "suggested_check": r.get("suggested_check"), "written_by": result.get("written_by")}
    return event


def _incident_step(conn, company_id, alarms, signal, quality_only=False):
    """Load the company's current incident, close it if quiet, apply this answer's
    signal, store it. Returns (actions that need a Slack message, incident).
    quality_only: a bot still learning; only the day-1 quality rates count (M14)."""
    now = datetime.now(timezone.utc)
    inc = current_incident(conn, company_id, flap_hours=incidents.FLAP_HOURS)
    msgs = []
    inc, actions = incidents.sweep(inc, now)
    if signal:
        window = window_counts(conn, company_id)
        if quality_only:
            reasons = day1.rate_reasons(window["quality_flags"])
            sev = 3 if reasons else None
        else:
            sev, reasons = incidents.severity_for(window, alarms)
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
        inc["id"] = save_incident(conn, company_id, inc)
    if actions:
        print(f"company {company_id}: incident #{inc['id']} {', '.join(actions)} "
              f"({SEV_LABEL[inc['severity']]}, {inc['status']})", flush=True)
    return msgs, inc


def _incident_text(company_name, inc, action, note=None):
    sev = SEV_LABEL[inc["severity"]]
    reasons = "\n".join(f"- {r}" for r in inc["reasons"][:5])
    if action == "open":
        head = f"*Incident #{inc['id']} opened ({sev}): {company_name}*\n{reasons}"
        return head + ("\n\n" + note if note else "\n\n_No investigation note (daily cap reached or disabled)._")
    if action == "escalate":
        return f"*Incident #{inc['id']} escalated to {sev}: {company_name}*\n{reasons}"
    minutes = int((inc["closed_at"] - inc["opened_at"]).total_seconds() // 60)
    flap = f" It reopened {inc['reopen_count']} time(s) (flapping)." if inc["flapping"] else ""
    return (f"*Incident #{inc['id']} resolved: {company_name}*\nNo new signal for {incidents.QUIET_MINUTES} min; "
            f"open for {minutes} min, worst {sev}.{flap}")


def _incident_sweeper():
    """Resolve quiet incidents even when no traffic arrives (every SWEEP_SECONDS)."""
    while True:
        time.sleep(SWEEP_SECONDS)
        try:
            to_send = []
            with connection() as conn:
                for inc in open_incidents(conn):
                    inc2, actions = incidents.sweep(inc, datetime.now(timezone.utc))
                    if "resolve" in actions:
                        if incidents.slack_allowed(inc2, "resolve"):
                            inc2["slack_messages"] += 1
                            to_send.append((inc2["company_id"], company_name_by_id(conn, inc2["company_id"]), inc2))
                        save_incident(conn, inc2["company_id"], inc2)
                        print(f"company {inc2['company_id']}: incident #{inc2['id']} resolved", flush=True)
            for cid, name, inc2 in to_send:
                _notify(cid, _incident_text(name, inc2, "resolve"), _incident_event(name, inc2, "resolve"))
        except Exception as e:
            print(f"incident sweeper: {safe_error(e)}", flush=True)


def _fmt_score(score):
    return "n/a" if score is None else score


@app.delete("/company")
def delete_my_company(x_api_key: Optional[str] = Header(None)):
    """Delete the calling company and all its outputs and alerts (cannot be undone)."""
    _require_api_key(x_api_key)
    with connection() as conn:
        company = _company_or_401(conn, x_api_key)
        counts  = delete_company(conn, company["id"])
    _cache.pop(company["id"], None)
    return {"deleted": company["company_name"], "company_id": company["id"], "rows": counts}



@app.get("/dashboard")
def dashboard_data(x_api_key: Optional[str] = Header(None)):
    _require_api_key(x_api_key)

    with connection() as conn:
        company    = _company_or_401(conn, x_api_key)
        company_id = company["id"]
        state      = _get_state(conn, company_id)
        stats      = get_company_stats(conn, company_id)
        outputs    = get_company_outputs(conn, company_id, limit=100)
        alerts     = get_company_alerts(conn, company_id, limit=50)
        scores     = get_recent_scores(conn, company_id, limit=50)

    output_list = []
    for row in outputs:
        id_, prompt, response, score, anomaly, sim, timestamp = row
        output_list.append({
            "id"           : id_,
            "prompt"       : prompt,
            "response"     : response,
            "quality_score": score,
            "is_anomaly"   : bool(anomaly),
            "similarity"   : sim,
            "timestamp"    : timestamp
        })

    alert_list = []
    for row in alerts:
        id_, alert_type, message, timestamp = row
        alert_list.append({
            "id"        : id_,
            "alert_type": alert_type,
            "message"   : message,
            "timestamp" : timestamp
        })

    return {
        "company"          : company["company_name"],
        **_public_state(state),
        "threshold_display": (None if state["threshold"] is None else
                              f"{state['threshold']:.3f} +/- {state['assessment']['width'] / 2:.3f} "
                              f"({state['assessment']['margin_pct']}%)"),
        "stats"            : stats,
        "recent_outputs"   : output_list,
        "recent_alerts"    : alert_list,
        "score_history"    : scores
    }



# ---------------------------------------------------------------------------
# Read API for the UI (M8). All scoped to the caller's API key. docs/API.md.
# ---------------------------------------------------------------------------

def _learning_view(learning):
    thr, lo, hi = learning.get("threshold"), learning.get("threshold_low"), learning.get("threshold_high")
    margin = None if thr is None or lo is None or hi is None else round((hi - lo) / 2, 4)
    return {"learning_state": learning.get("state"), "ready_at": learning.get("ready_at"),
            "threshold": thr, "threshold_margin": margin,
            "threshold_margin_pct": None if margin is None or not thr else round(margin / thr * 100, 1)}


def _bot_health_for(company):
    with connection(scope=company.get("_scope")) as conn:
        learning = get_learning(conn, company["id"]) or {}
        counts = bot_counts(conn, company["id"])
        review_body = get_baseline_review(conn, company["id"])
        # M15: sampled vs full coverage, last 24 h; only with MUNITO_API_KEY (else the answer is as before)
        extra = ({"checks": munito_coverage.counts(conn, company["id"]),
                  "weekly": munito_weekly.latest(conn, company["id"])} if munito.api_key() else {})
    return {"company": company["company_name"], **_learning_view(learning), **counts, "baseline_review": review_body,
            **extra}


def _incidents_for(company, limit):
    with connection(scope=company.get("_scope")) as conn:
        rows = list_incidents(conn, company["id"], limit=max(1, min(limit, 200)))
    for r in rows:
        r["severity_label"] = SEV_LABEL[r["severity"]]
    return {"company": company["company_name"], "incidents": rows}


def _incident_detail_for(company, incident_id):
    with connection(scope=company.get("_scope")) as conn:
        inc = get_incident(conn, company["id"], incident_id)
        if not inc:
            raise HTTPException(status_code=404, detail="Incident not found")
        start = inc["opened_at"] - timedelta(hours=2)
        end = (inc["closed_at"] or datetime.now(timezone.utc)) + timedelta(minutes=30)
        series = distance_series(conn, company["id"], start, end)
        versions = version_timeline(conn, company["id"])
        learning = get_learning(conn, company["id"]) or {}
        # M15: topic names, only with MUNITO_API_KEY (else the answer is as before)
        extra = ({"new_topics": munito_topics.names(conn, (inc.get("investigation") or {}).get("id"))}
                 if munito.api_key() else {})
    inv = inc.pop("investigation")
    stored = (inv or {}).get("report") or {}
    pack = stored.get("pack") or {}
    return {
        "company": company["company_name"],
        "incident": {**inc, "severity_label": SEV_LABEL[inc["severity"]]},
        "note": None if not inv else {
            "investigation_id": inv["id"], "cause": inv["cause"], "confidence": inv["confidence"],
            "written_by": inv["written_by"], "fallback_reason": inv["fallback_reason"],
            "report": stored.get("report"), "slack_text": stored.get("slack_text"),
            "labels": ask_agent.evidence_labels(pack.get("evidence", []))},       # chips: "length 1.5×", not "S1"
        "evidence": {"flagged_examples": pack.get("flagged_examples", []),
                     "baseline_examples": pack.get("baseline_examples", []),
                     "items": pack.get("evidence", [])},
        "distance_series": {"threshold": learning.get("threshold"), "points": series},
        "version_timeline": versions,
        **extra,
    }


class SlackBody(BaseModel):
    webhook: Optional[str] = Field(None, max_length=300, description="Slack incoming-webhook URL; null removes it.")


@app.post("/bot/slack")
def bot_slack(data: SlackBody, x_api_key: Optional[str] = Header(None)):
    """Connect (test message first) or remove this bot's own Slack webhook. The URL is never
    returned or logged; the answer only says whether one is connected and its last 4 characters."""
    _require_api_key(x_api_key)
    return _set_slack_for(_authenticate(x_api_key), data.webhook)


def _set_slack_for(company, webhook):
    url = (webhook or "").strip() or None
    if url:
        from alerts import SLACK_WEBHOOK_RE
        if not SLACK_WEBHOOK_RE.match(url):
            raise HTTPException(status_code=400, detail="That is not a Slack incoming-webhook URL (https://hooks.slack.com/services/...).")
        if not secretbox.available():   # webhooks are stored encrypted only
            raise HTTPException(status_code=503, detail="Connecting Slack is not available on this server yet.")
        if not send_slack_text(f"*ShiftLens is connected for {company['company_name']}.* Incidents, investigation notes "
                               "and the daily digest for this bot will be posted here.", webhook=url):
            raise HTTPException(status_code=400, detail="Slack did not accept a test message on that webhook.")
    with connection(scope=company.get("_scope")) as conn:
        set_slack_webhook(conn, company["id"], url)
    _webhooks.pop(company["id"], None)
    return {"connected": bool(url), "ends_with": url[-4:] if url else None}


ALERT_CHOICES = ("slack", "discord", "webhook")
ALERT_NAMES   = {"slack": "Slack", "discord": "Discord", "webhook": "Your webhook"}
ALERT_HINT    = {"slack": "a Slack incoming-webhook URL (https://hooks.slack.com/services/...)",
                 "discord": "a Discord webhook URL (https://discord.com/api/webhooks/...)",
                 "webhook": "an https URL on a public address (port 443, no user name or password)"}
_alert_tests  = HourlyLimiter(int(os.environ.get("ALERT_TESTS_PER_HOUR", "10")))   # per bot


class AlertsBody(BaseModel):
    destination: Optional[Literal["slack", "discord", "webhook"]] = Field(
        None, description="Where this bot's alerts go; null removes the destination.")
    url: Optional[str] = Field(None, max_length=safe_webhook.MAX_URL, description="The destination's URL.")


def _set_alerts_for(company, destination, url):
    """Choose where a bot's alerts go. A test message must arrive first, then the URL is stored
    encrypted; the answer never contains it (last 4 characters only), and it is never logged.
    For the plain webhook a new signing secret is made and returned in this answer only."""
    url = (url or "").strip() or None
    secret, extra = None, {}
    if destination:
        if destination == "webhook":
            try:
                safe_webhook.resolve(safe_webhook.check_url(url)[0])
            except safe_webhook.Refused as e:
                raise HTTPException(status_code=400, detail=f"That webhook URL is not allowed: {e}.")
        elif not alert_send.valid_url(destination, url):
            raise HTTPException(status_code=400, detail=f"That is not {ALERT_HINT[destination]}.")
        if not secretbox.available():   # webhooks are stored encrypted only
            raise HTTPException(status_code=503, detail="Connecting alerts is not available on this server yet.")
        text = (f"*ShiftLens is connected for {company['company_name']}.* Incidents, investigation "
                "notes and the daily digest for this bot will be posted here.")
        if destination == "webhook":
            secret = safe_webhook.new_secret()
            payload = alert_send.webhook_payload(text, {"type": "connected", "bot_name": company["company_name"]},
                                                 company["id"])
            try:
                status, reason = safe_webhook.post(url, payload, secret, "connected")
            except safe_webhook.Refused as e:
                raise HTTPException(status_code=400, detail=f"That webhook URL is not allowed: {e}.")
            # The receiver cannot know the new secret yet: 401/403 (it checks signatures) also
            # proves the address is right. "Send test alert" afterwards needs a 2xx.
            if status is None or not (200 <= status < 300 or status in (401, 403)):
                raise HTTPException(status_code=400, detail=f"The webhook did not accept the test message: {reason}.")
            extra = {"signing_secret": secret,
                     "signing_note": "Shown once. Check X-ShiftLens-Signature with it (docs/API.md)."}
        elif not alert_send.send(destination, url, text):
            raise HTTPException(status_code=400,
                                detail=f"{ALERT_NAMES[destination]} did not accept a test message on that URL.")
    with connection(scope=company.get("_scope")) as conn:
        set_alert_destination(conn, company["id"], destination, url if destination else None, secret)
    _webhooks.pop(company["id"], None)
    return {"destination": destination, "ends_with": url[-4:] if destination else None, **extra}


def _test_alert_for(company):
    """"Send test alert": one message to the saved destination (read fresh, not from the cache).
    At most ALERT_TESTS_PER_HOUR per bot. A plain webhook must answer 2xx."""
    key = f"bot:{company['id']}"
    wait = _alert_tests.wait(key)
    if wait:
        raise _too_many(wait, "test alerts")
    with connection(scope=company.get("_scope")) as conn:
        dest, url = get_alert_destination(conn, company["id"])
        secret = get_webhook_secret(conn, company["id"]) if dest == "webhook" else None
    if not dest:
        raise HTTPException(status_code=409, detail="This bot has no alert destination yet.")
    _alert_tests.record(key)
    text = (f"*Test alert from ShiftLens: {company['company_name']}.* "
            "Incidents for this bot will be posted here like this message.")
    if not alert_send.send(dest, url, text, event={"type": "test", "bot_name": company["company_name"]},
                           secret=secret, company_id=company["id"]):
        raise HTTPException(status_code=502, detail=f"{ALERT_NAMES[dest]} did not accept the test message.")
    return {"sent": True, "destination": dest}


@app.post("/bot/alerts")
def bot_alerts(data: AlertsBody, x_api_key: Optional[str] = Header(None)):
    """Set (after a test message) or remove where this bot's alerts go."""
    _require_api_key(x_api_key)
    return _set_alerts_for(_authenticate(x_api_key), data.destination, data.url)


@app.post("/bot/alerts/test")
def bot_alerts_test(x_api_key: Optional[str] = Header(None)):
    _require_api_key(x_api_key)
    return _test_alert_for(_authenticate(x_api_key))


@app.get("/bot/health")
def bot_health(x_api_key: Optional[str] = Header(None)):
    """State, threshold +/- margin, answer counts and flagged rate for the caller's bot, plus
    where its alerts go (last 4 characters of the URL only; the demo route never says)."""
    _require_api_key(x_api_key)
    company = _authenticate(x_api_key)
    return {**_bot_health_for(company), **_alerts_view(company["id"])}


@app.get("/incidents")
def incidents_list(x_api_key: Optional[str] = Header(None), limit: int = 50):
    _require_api_key(x_api_key)
    return _incidents_for(_authenticate(x_api_key), limit)


@app.get("/incidents/{incident_id}")
def incident_detail(incident_id: int, x_api_key: Optional[str] = Header(None)):
    """One incident: the note, evidence vs baseline examples, the distance series
    around it and the version timeline."""
    _require_api_key(x_api_key)
    return _incident_detail_for(_authenticate(x_api_key), incident_id)


# ---------------------------------------------------------------------------
# Key-free, read-only demo for the fictional Volt company (M10, for the M11 UI).
# Hard-wired to DEMO_COMPANY_ID: these routes can never return another company's
# data or any key. Responses are cached DEMO_CACHE_S seconds so public traffic
# cannot use up the database connection budget.
# ---------------------------------------------------------------------------
DEMO_COMPANY_ID = int(os.environ.get("DEMO_COMPANY_ID", "12"))
DEMO_CACHE_S    = 30
_demo_cache     = {}
_demo_lock      = threading.Lock()


def _demo_company():
    with connection() as conn:
        return {"id": DEMO_COMPANY_ID, "company_name": company_name_by_id(conn, DEMO_COMPANY_ID)}


def _demo_cached(key, fn):
    now = time.monotonic()
    with _demo_lock:
        hit = _demo_cache.get(key)
        if hit and now - hit[0] < DEMO_CACHE_S:
            return hit[1]
    value = fn()
    with _demo_lock:
        _demo_cache[key] = (now, value)
    return value


@app.get("/bot/digests")
def bot_digests(x_api_key: Optional[str] = Header(None), limit: int = 7):
    """The bot's daily digests, newest first."""
    _require_api_key(x_api_key)
    return _digests_for(_authenticate(x_api_key), limit)


def _digests_for(company, limit):
    with connection(scope=company.get("_scope")) as conn:
        return {"company": company["company_name"], "digests": list_digests(conn, company["id"], max(1, min(limit, 30)))}


@app.get("/demo/volt/digests")
def demo_digests():
    def load():
        c = _demo_company()
        with connection() as conn:
            return {"company": c["company_name"], "digests": list_digests(conn, c["id"], 7)}
    return _demo_cached("digests", load)


@app.get("/demo/volt/health")
def demo_health():
    return _demo_cached("health", lambda: _bot_health_for(_demo_company()))


@app.get("/demo/volt/incidents")
def demo_incidents():
    return _demo_cached("incidents", lambda: _incidents_for(_demo_company(), 50))


# ---- "Ask about this incident" (M13): an agent on the investigation's tools ---------------
# gpt-oss-20b; counts only in llm_usage (no question text stored, none logged).
_ask_visitor_limit = HourlyLimiter(budget.QUESTIONS_PER_VISITOR_HOUR)


class AskBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=ask_agent.MAX_QUESTION_CHARS)


def _ask(company, incident_id, question):
    with connection(scope=company.get("_scope")) as conn:
        inc = get_incident(conn, company["id"], incident_id)
        if not inc:
            raise HTTPException(status_code=404, detail="Incident not found")
        tokens = llm_usage_today(conn, model=budget.ASK_MODEL)["tokens"]
        asked = llm_usage_today(conn, kind="question")["units"]
        asked_here = llm_usage_today(conn, kind="question", company_id=company["id"])["units"]
        ok, msg, retry_after = budget.decide("question", tokens, asked, asked_here)
        if not ok:
            return JSONResponse(status_code=429, headers={"Retry-After": str(retry_after)},
                                content={"detail": msg, "retry_after_s": retry_after})
        inv_row = inc.get("investigation") or {}
        pack = (inv_row.get("report") or {}).get("pack") or {}
        start = ask_agent.parse_start(pack.get("incident_start"), inc["opened_at"]) or inc["opened_at"] - timedelta(minutes=30)
        _, baseline, window = fetch_window(conn, company["id"], start=start)
        end = (inc["closed_at"] or datetime.now(timezone.utc)) + timedelta(minutes=30)
        window = [r for r in window if r["ts"] <= end]
        past = get_past_investigations(conn, company["id"], exclude_id=inv_row.get("id"))
    report = (inv_row.get("report") or {}).get("report") or {}
    ctx = {"baseline": baseline, "incident": window, "start": start, "past": past, "cause": inv_row.get("cause"),
           "evidence_ids": [e["id"] for e in pack.get("evidence", []) if isinstance(e, dict) and e.get("id")],
           "pack_evidence": pack.get("evidence", []), "suggested_check": report.get("suggested_check"),
           "summary": {"opened_at": inc["opened_at"], "status": inc["status"], "severity": inc["severity"],
                       "reasons": inc["reasons"], "note_cause": inv_row.get("cause"), "note_confidence": inv_row.get("confidence"),
                       "answers_before": len(baseline), "answers_since_start": len(window)}}
    import investigation as _inv
    _inv.usage_start()
    error = None
    try:
        out = ask_agent.answer(question, ctx, ask_agent.groq_step())
    except ask_agent.Unavailable as e:
        out, error = None, e
    calls = _inv.usage_take()
    with connection(scope=company.get("_scope")) as conn:
        record_llm_usage(conn, budget.ASK_MODEL, "question", company["id"], units=1 if out else 0,
                         requests=len(calls), tokens=sum(t for _, t in calls))
        left_here = budget.QUESTIONS_PER_COMPANY_DAY - llm_usage_today(conn, kind="question", company_id=company["id"])["units"]
        left_all = budget.questions_per_day() - llm_usage_today(conn, kind="question")["units"]
    if error is not None:
        ra = budget.seconds_to_reset() if error.quota else 60
        return JSONResponse(status_code=429 if error.quota else 503, headers={"Retry-After": str(ra)},
                            content={"detail": str(error), "retry_after_s": ra})
    print(f"ask: company {company['id']} incident {incident_id}: {out['intent']}, {len(out['claims'])} claims, "
          f"{out['dropped']} dropped ({out['circular']} circular), tools {out['tools_used']}, {out['tokens']} tokens", flush=True)
    return {**out, "model": budget.ASK_MODEL, "questions_left_today": max(0, min(left_here, left_all))}


@app.post("/incidents/{incident_id}/ask")
def incident_ask(incident_id: int, data: AskBody, x_api_key: Optional[str] = Header(None)):
    """Ask the agent about one of your incidents (20 a day per bot, 15 a day in total)."""
    _require_api_key(x_api_key)
    return _ask(_authenticate(x_api_key), incident_id, data.question)


@app.post("/demo/volt/incidents/{incident_id}/ask")
def demo_incident_ask(incident_id: int, data: AskBody, request: Request):
    """Same, key-free, on the demo bot: plus 5 questions per visitor per hour."""
    ip = _client_ip(request)
    wait = _ask_visitor_limit.wait(ip)
    if wait:
        return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
            "detail": f"At most {budget.QUESTIONS_PER_VISITOR_HOUR} questions per hour on the demo.", "retry_after_s": wait})
    result = _ask(_demo_company(), incident_id, data.question)
    if not isinstance(result, JSONResponse):
        _ask_visitor_limit.record(ip)
    return result


@app.get("/demo/volt/incidents/{incident_id}")
def demo_incident_detail(incident_id: int):
    return _demo_cached(f"incident-{incident_id}", lambda: _incident_detail_for(_demo_company(), incident_id))


# ---------------------------------------------------------------------------
# Owner admin page (M15): Munito spend and status. Off (404) unless ADMIN_TOKEN is set in
# Render. The token is compared in constant time and never logged; 10 wrong tokens per IP per
# hour, then 429. Its own CORS handling for /admin/* only, so the CORS above is unchanged.
# ---------------------------------------------------------------------------
ADMIN_PATHS = re.compile(r"^/admin/")
_admin_fail_limit = HourlyLimiter(10)


@app.middleware("http")
async def admin_cors(request: Request, call_next):
    """Cross-origin GET/POST from the site's origins to /admin/*, with the X-Admin-Token header.
    Added last, so it runs first, and only for /admin/* paths."""
    origin = request.headers.get("origin")
    if not ADMIN_PATHS.match(request.url.path) or origin not in CORS_ORIGINS:
        return await call_next(request)
    if request.method == "OPTIONS":
        return Response(status_code=200, headers={
            "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "GET, POST",
            "Access-Control-Allow-Headers": "Content-Type, X-Admin-Token", "Access-Control-Max-Age": "600",
            "Vary": "Origin"})
    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Expose-Headers"] = "Retry-After"
    response.headers["Vary"] = "Origin"
    return response


def _require_admin(request: Request, token):
    import hmac
    expected = os.environ.get("ADMIN_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=404, detail="Not found")
    ip = _client_ip(request)
    wait = _admin_fail_limit.wait(ip)
    if wait:
        raise HTTPException(status_code=429, detail="Too many wrong admin tokens; try later.",
                            headers={"Retry-After": str(wait)})
    if not token or not hmac.compare_digest(token.strip().encode(), expected.encode()):
        _admin_fail_limit.record(ip)
        raise HTTPException(status_code=401, detail="Wrong admin token")


@app.get("/admin/munito")
def admin_munito(request: Request, x_admin_token: Optional[str] = Header(None)):
    """Munito spend (total, credit left, today) and status for the owner."""
    _require_admin(request, x_admin_token)
    with connection() as conn:
        return munito.admin_view(conn)


@app.post("/admin/munito/clear-stop")
def admin_munito_clear_stop(request: Request, x_admin_token: Optional[str] = Header(None)):
    """Turn Munito back on after an error stop (402, bad key, free tier). The total cap still
    applies on every call; only raising MUNITO_TOTAL_USD_CAP in Render lifts it."""
    _require_admin(request, x_admin_token)
    with connection() as conn:
        munito.clear_stop(conn)
        return munito.admin_view(conn)


# ---------------------------------------------------------------------------
# Accounts (phase 18). Signed-in users (Supabase Auth, GitHub) send their access token as
# `Authorization: Bearer <token>`; auth.verify() checks it on every request. Every route takes
# the bot id from the path and checks ownership on the server (owned_bot: a bot that does not
# exist and one that belongs to someone else both answer 404), and runs its queries under the
# user's scope, so the database's row-level rules apply as a second lock.
# ---------------------------------------------------------------------------
ME_PATHS = re.compile(r"^/me(/|$)")
ME_PER_USER_HOUR    = 1200     # requests per signed-in user per hour
ME_BAD_TOKEN_IP_HR  = 60       # rejected tokens per address per hour, then 429
CLAIMS_PER_USER_HR  = 10       # claim attempts (each one tries a key)
KEY_CHANGES_USER_HR = 20       # rotate + revoke
SIGNED_IN_DEDUPE_S  = 60       # a second 'signed in' from the same account within this is not logged
_me_user_limit  = HourlyLimiter(ME_PER_USER_HOUR)
_me_bad_token   = HourlyLimiter(ME_BAD_TOKEN_IP_HR)
_claim_limit    = HourlyLimiter(CLAIMS_PER_USER_HR)
_key_change_lim = HourlyLimiter(KEY_CHANGES_USER_HR)


def _too_many(wait, what):
    raise HTTPException(status_code=429, detail=f"Too many {what}; try again later.", headers={"Retry-After": str(wait)})


def _current_user(request: Request, authorization):
    ip = _client_ip(request)
    wait = _me_bad_token.wait(ip)
    if wait:
        _too_many(wait, "rejected sign-ins from this address")
    try:
        user = auth.from_header(authorization)
    except auth.AuthError as e:
        _me_bad_token.record(ip)
        raise HTTPException(status_code=401, detail=str(e), headers={"WWW-Authenticate": "Bearer"})
    wait = _me_user_limit.wait(user.id)
    if wait:
        _too_many(wait, "requests")
    _me_user_limit.record(user.id)
    return user


def _user_scope(user):
    return ("user", user.id)


def _my_bot(user, bot_id):
    """The bot as a `company` dict for the shared helpers, scoped to this user; 404 if not theirs."""
    with connection(scope=_user_scope(user)) as conn:
        bot = owned_bot(conn, user.id, bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    return {**bot, "_scope": _user_scope(user)}


class ClaimBody(BaseModel):
    api_key: str = Field(..., min_length=8, max_length=200)


@app.get("/me")
def me(request: Request, authorization: Optional[str] = Header(None)):
    """The signed-in user's bots. No email or name: the server does not need them."""
    user = _current_user(request, authorization)
    with connection(scope=_user_scope(user)) as conn:
        bots = bots_for_user(conn, user.id)
    return {"user": {"id": user.id, "provider": user.provider}, "bots": bots}


@app.post("/me/signed-in")
def me_signed_in(request: Request, authorization: Optional[str] = Header(None)):
    """Called once by the app after a sign-in, so it shows in the user's activity log."""
    user = _current_user(request, authorization)
    with connection(scope=_user_scope(user)) as conn:
        add_account_event_once(conn, user.id, "signed_in", SIGNED_IN_DEDUPE_S, detail={"provider": user.provider})
    return {"ok": True}


@app.get("/me/events")
def me_events(request: Request, authorization: Optional[str] = Header(None)):
    user = _current_user(request, authorization)
    with connection(scope=_user_scope(user)) as conn:
        return {"events": list_account_events(conn, user.id)}


@app.post("/me/bots/claim")
def me_claim(data: ClaimBody, request: Request, authorization: Optional[str] = Header(None)):
    """Attach an existing bot to this account by pasting its key once. The key keeps working."""
    user = _current_user(request, authorization)
    wait = _claim_limit.wait(user.id)
    if wait:
        _too_many(wait, "claim attempts")
    _claim_limit.record(user.id)
    # The connecting role, on purpose: an unowned bot is invisible under the user's scope.
    # claim_bot only ever sets this user as owner of a bot that has none.
    with connection() as conn:
        result, bot = claim_bot(conn, user.id, data.api_key)
        if result == "claimed":
            add_account_event(conn, user.id, "bot_claimed", bot["id"])
    if result == "not_found":
        raise HTTPException(status_code=404, detail="No bot without an owner has that key.")
    return {"result": result, "bot": {"id": bot["id"], "name": bot["company_name"]}}


@app.post("/me/bots/{bot_id}/key/rotate")
def me_rotate_key(bot_id: int, request: Request, authorization: Optional[str] = Header(None)):
    """A new key, shown once; the old one stops working at once."""
    user = _current_user(request, authorization)
    bot = _my_bot(user, bot_id)
    wait = _key_change_lim.wait(user.id)
    if wait:
        _too_many(wait, "key changes")
    _key_change_lim.record(user.id)
    key = new_api_key()
    with connection(scope=_user_scope(user)) as conn:
        set_bot_key(conn, bot["id"], key)
        add_account_event(conn, user.id, "key_rotated", bot["id"])
    return {"api_key": key, "key_prefix": key[:6]}


@app.post("/me/bots/{bot_id}/key/revoke")
def me_revoke_key(bot_id: int, request: Request, authorization: Optional[str] = Header(None)):
    """No key at all: the SDK stops sending until a new key is made (rotate)."""
    user = _current_user(request, authorization)
    bot = _my_bot(user, bot_id)
    wait = _key_change_lim.wait(user.id)
    if wait:
        _too_many(wait, "key changes")
    _key_change_lim.record(user.id)
    with connection(scope=_user_scope(user)) as conn:
        set_bot_key(conn, bot["id"], None)
        add_account_event(conn, user.id, "key_revoked", bot["id"])
    return {"key_active": False}


@app.get("/me/bots/{bot_id}/health")
def me_bot_health(bot_id: int, request: Request, authorization: Optional[str] = Header(None)):
    bot = _my_bot(_current_user(request, authorization), bot_id)
    return {**_bot_health_for(bot), **_alerts_view(bot["id"])}


@app.get("/me/bots/{bot_id}/incidents")
def me_bot_incidents(bot_id: int, request: Request, authorization: Optional[str] = Header(None), limit: int = 50):
    return _incidents_for(_my_bot(_current_user(request, authorization), bot_id), limit)


@app.get("/me/bots/{bot_id}/incidents/{incident_id}")
def me_bot_incident(bot_id: int, incident_id: int, request: Request, authorization: Optional[str] = Header(None)):
    return _incident_detail_for(_my_bot(_current_user(request, authorization), bot_id), incident_id)


@app.post("/me/bots/{bot_id}/incidents/{incident_id}/ask")
def me_bot_ask(bot_id: int, incident_id: int, data: AskBody, request: Request,
               authorization: Optional[str] = Header(None)):
    return _ask(_my_bot(_current_user(request, authorization), bot_id), incident_id, data.question)


@app.get("/me/bots/{bot_id}/digests")
def me_bot_digests(bot_id: int, request: Request, authorization: Optional[str] = Header(None), limit: int = 7):
    return _digests_for(_my_bot(_current_user(request, authorization), bot_id), limit)


@app.post("/me/bots/{bot_id}/slack")
def me_bot_slack(bot_id: int, data: SlackBody, request: Request, authorization: Optional[str] = Header(None)):
    return _set_slack_for(_my_bot(_current_user(request, authorization), bot_id), data.webhook)


@app.post("/me/bots/{bot_id}/alerts")
def me_bot_alerts(bot_id: int, data: AlertsBody, request: Request, authorization: Optional[str] = Header(None)):
    return _set_alerts_for(_my_bot(_current_user(request, authorization), bot_id), data.destination, data.url)


@app.post("/me/bots/{bot_id}/alerts/test")
def me_bot_alerts_test(bot_id: int, request: Request, authorization: Optional[str] = Header(None)):
    return _test_alert_for(_my_bot(_current_user(request, authorization), bot_id))


@app.get("/me/bots/{bot_id}/runs")
def me_bot_runs(bot_id: int, request: Request, authorization: Optional[str] = Header(None), limit: int = 50):
    return _runs_for(_my_bot(_current_user(request, authorization), bot_id), limit)


@app.get("/me/bots/{bot_id}/runs/{run_id}")
def me_bot_run(bot_id: int, run_id: int, request: Request, authorization: Optional[str] = Header(None)):
    return _run_for(_my_bot(_current_user(request, authorization), bot_id), run_id)


@app.delete("/me/bots/{bot_id}")
def me_delete_bot(bot_id: int, request: Request, authorization: Optional[str] = Header(None)):
    """Delete the bot and everything that belongs to it (cannot be undone)."""
    user = _current_user(request, authorization)
    bot = _my_bot(user, bot_id)
    with connection(scope=_user_scope(user)) as conn:
        counts = delete_company(conn, bot["id"])
        add_account_event(conn, user.id, "bot_deleted", bot["id"], {"rows": sum(counts.values())})
    _cache.pop(bot["id"], None)
    _webhooks.pop(bot["id"], None)
    return {"deleted": True, "bot_id": bot["id"], "rows": counts}


@app.middleware("http")
async def me_cors(request: Request, call_next):
    """Cross-origin calls from the site's exact origins to /me/*, with the Authorization header.
    No cookies are used (allow-credentials stays off): the token travels only in that header."""
    origin = request.headers.get("origin")
    if not ME_PATHS.match(request.url.path) or origin not in CORS_ORIGINS:
        return await call_next(request)
    if request.method == "OPTIONS":
        return Response(status_code=200, headers={
            "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "GET, POST, DELETE",
            "Access-Control-Allow-Headers": "Authorization, Content-Type", "Access-Control-Max-Age": "600",
            "Vary": "Origin"})
    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Expose-Headers"] = "Retry-After"
    response.headers["Vary"] = "Origin"
    return response


# ---------------------------------------------------------------------------
# Crash logging without user data (phase 18). An unexpected exception is logged as its class and
# the code location only: exception messages can carry values (a database error can quote a
# row), and those must not reach Render's logs. Added last, so it wraps every route.
# ---------------------------------------------------------------------------
def _where(tb):
    last = None
    while tb is not None:
        last, tb = tb, tb.tb_next
    return f"{os.path.basename(last.tb_frame.f_code.co_filename)}:{last.tb_lineno}" if last else "?"


@app.middleware("http")
async def redact_crashes(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as e:
        print(f"ERROR {request.method} {request.url.path}: {type(e).__name__} at {_where(e.__traceback__)}", flush=True)
        return JSONResponse(status_code=500, content={"detail": "Internal error"})


def _quiet_thread_error(args):
    name = args.thread.name if args.thread else "?"
    print(f"ERROR in thread {name}: {args.exc_type.__name__} at {_where(args.exc_traceback)}", flush=True)


threading.excepthook = _quiet_thread_error
