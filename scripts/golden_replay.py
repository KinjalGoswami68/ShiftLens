"""
Golden replay: send one fixed answer stream through the real POST /ingest and record what the
server decided for every answer, so a refactor can prove it changed nothing.

    python scripts/golden_replay.py --out before.json
    python scripts/golden_replay.py --out after.json
    python scripts/golden_replay.py --compare before.json after.json

    python scripts/golden_replay.py --stream drift --out drift.json  # stream 2: drift alarm, rolling delay
    python scripts/golden_replay.py --code base --out before.json   # replay another checkout's code
                                                                    # (CI: main's code vs the branch's)

Runs against a fresh scratch schema in the configured Postgres (PGOPTIONS search_path), never
public, and drops it at the end. Real embeddings (local model), real database code, real incident
rules. Turned off: investigations, alerts, spot-checks, the baseline review, Munito. Readiness
needs one clock hour instead of two (LEARNING_MIN_HOURS=1) so the bot becomes ready within the run.

Stream (fixtures/m10, seed 1): 150 normal answers on prompt v1, then 40 answers on prompt v2 (the
upsell prompt), then 5 failed calls and 3 empty answers.
"""
import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = f"golden_{uuid.uuid4().hex[:8]}"


def stream():
    pool = lambda name: [json.loads(l) for l in open(ROOT / "fixtures" / "m10" / f"seed1_{name}.jsonl", encoding="utf-8") if l.strip()]
    out = [dict(prompt=r["prompt"], response=r["response"], prompt_version="v1", model_version=r["model"],
                request_id=f"n{i:03d}") for i, r in enumerate(pool("normal")[:150])]
    out += [dict(prompt=r["prompt"], response=r["response"], prompt_version="v2", model_version=r["model"],
                 request_id=f"p{i:03d}") for i, r in enumerate(pool("prompt_v2")[:40])]
    out += [dict(prompt=f"Where is order {i}?", response="", status="error", prompt_version="v2",
                 model_version="openai/gpt-oss-20b", request_id=f"e{i}") for i in range(5)]
    out += [dict(prompt=f"Can I pay later for order {i}?", response="", prompt_version="v2",
                 model_version="openai/gpt-oss-20b", request_id=f"z{i}") for i in range(3)]
    return out


def run(out_path, code=ROOT):
    out_path = Path(out_path).resolve()     # before chdir: the file lands where it was asked for
    os.environ["PGOPTIONS"] = f"-c search_path={SCHEMA}"
    os.environ["LEARNING_MIN_HOURS"] = "1"
    os.environ["INVESTIGATIONS_ENABLED"] = "0"
    os.environ.pop("MUNITO_API_KEY", None)
    code = Path(code).resolve()
    sys.path.insert(0, str(code))           # that checkout's main.py, database.py, engine ...
    os.chdir(code)
    import database
    with database.connection() as conn:                      # search_path is the scratch schema
        conn.cursor().execute(f'CREATE SCHEMA "{SCHEMA}"')
    try:
        database.create_tables()
        import main
        from fastapi.testclient import TestClient
        sent, scheduled = [], []
        main._notify = lambda cid, text, event=None: sent.append((event or {}).get("type", "message")) or True
        main._schedule_investigation = lambda *a, **k: scheduled.append(1)
        main.spotcheck.sampled = lambda *a: False
        main.review.run = lambda *a, **k: None
        with database.connection() as conn:
            bot = database.register_company(conn, "Golden replay bot")
        client = TestClient(main.app)
        results, t0, retries = [], time.monotonic(), 0
        for i, a in enumerate(stream()):
            for attempt in range(4):        # a 503 (the pooler dropped the connection) is resent, as the SDK does
                r = client.post("/ingest", json=a, headers={"X-API-Key": bot["api_key"]})
                if r.status_code != 503:
                    break
                retries += 1
                time.sleep(5)
            d = r.json()
            results.append({k: d.get(k) for k in ("request_id", "status", "is_anomaly", "distance", "drift_alert",
                                                   "quality_flags", "incident", "learning_state", "threshold")} | {"http": r.status_code})
            if i % 25 == 0:
                print(f"  {i + 1} answers, {time.monotonic() - t0:.0f} s", flush=True)
        with database.connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT status, severity, reasons, signal_count, slack_messages FROM incidents ORDER BY id")
            incs = [list(r) for r in cur.fetchall()]
            cur.execute("SELECT alert_type, message FROM alerts ORDER BY id")
            alerts = [list(r) for r in cur.fetchall()]
            learning = database.get_learning(conn, bot["company_id"])
        doc = {"retries_after_503": retries, "answers": results, "incidents": incs, "alerts": alerts, "messages": sent, "investigations_scheduled": len(scheduled),
               "learning": {k: learning.get(k) for k in ("state", "threshold")} if learning else None}
        Path(out_path).write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8")
        print(f"wrote {out_path}: {len(results)} answers ({retries} resent after a 503), {len(incs)} incidents, {len(alerts)} alerts, "
              f"{sum(1 for r in results if r['is_anomaly'])} flagged, final state {doc['learning']}")
    finally:
        with database.connection() as conn:
            conn.cursor().execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        print(f"scratch schema {SCHEMA} dropped")


def accepted(base_sha):
    """An intended change of results: scripts/golden_accept.json names the exact base commit it
    was accepted against, and why. It applies to that comparison only."""
    f = ROOT / "scripts" / "golden_accept.json"
    if not base_sha or not f.exists():
        return None
    for e in json.loads(f.read_text(encoding="utf-8")).get("accepted", []):
        if e.get("base") == base_sha:
            return e.get("reason") or "accepted"
    return None


def drift_stream():
    """Stream 2 (simulated clock): 300 normal answers 5 minutes apart (25 hours), then 120 answers
    5 minutes apart (10 hours) in which the upsell prompt's answers rise from 0% to 100%, no version
    labels. It spans more than the 6-hour rolling delay and makes the distance drift alarm open an
    incident, so changing the drift threshold or the delay changes its result."""
    from datetime import datetime, timedelta, timezone
    pool = lambda name: [json.loads(l) for l in open(ROOT / "fixtures" / "m10" / f"seed1_{name}.jsonl", encoding="utf-8") if l.strip()]
    normal, upsell = pool("normal"), pool("prompt_v2")
    t0 = datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc)
    rows = [dict(prompt=r["prompt"], response=r["response"], request_id=f"n{i:03d}", ts=t0 + timedelta(minutes=5 * i))
            for i, r in enumerate(normal[:300])]
    t1, acc = rows[-1]["ts"], 0.0
    for k in range(120):
        acc += k / 119
        if acc >= 1.0:
            acc -= 1.0
            r = upsell[k % 100]
        else:
            r = normal[300 + k % 100]
        rows.append(dict(prompt=r["prompt"], response=r["response"], request_id=f"d{k:03d}", ts=t1 + timedelta(minutes=5 * (k + 1))))
    return rows


def run_drift(out_path, code=ROOT):
    """Stream 2 through that checkout's engine pipeline on an in-memory SQLite store (the store CI
    proves equal to Postgres) with a simulated clock."""
    out_path = Path(out_path).resolve()
    code = Path(code).resolve()
    os.environ.pop("LEARNING_MIN_HOURS", None)          # production's readiness rule
    sys.path.insert(0, str(code / "sdk"))
    sys.path.insert(0, str(code))
    os.chdir(code)
    import embeddings
    from shiftlens.engine import pipeline
    from shiftlens.engine.sqlite_store import SqliteStore
    rows = drift_stream()
    texts = sorted({x for r in rows for x in (r["prompt"], r["response"])})
    vec = dict(zip(texts, embeddings.embed(texts)))
    clock = {"t": rows[0]["ts"]}
    store = SqliteStore(":memory:", clock=lambda: clock["t"], log=lambda *a: None)
    bot = store.create_bot("Golden replay bot (stream 2)")
    pipeline._cache.clear()
    results, messages = [], []
    for r in rows:
        clock["t"] = r["ts"]
        meta = pipeline.make_meta(bot, r["request_id"])
        meta["timestamp"] = r["ts"]
        _, vectors = pipeline.prepare(r["prompt"], r["response"], meta, lambda t: [vec[x] for x in t])
        with store.transaction():
            out = pipeline.process_answer(store, bot, r["prompt"], r["response"], meta, vectors,
                                          log=lambda *a: None, now=r["ts"])
        inc = out["incident"]
        results.append({"request_id": r["request_id"], "status": out["level"], "is_anomaly": bool(out["is_anomaly"]),
                        "distance": None if out["distance"] is None else round(float(out["distance"]), 4),
                        "drift_alert": bool(out["drift_alert"]), "quality_flags": meta["quality_flags"],
                        "incident": None if not inc else {"id": inc["id"], "status": inc["status"], "severity": inc["severity"]},
                        "learning_state": out["level"], "threshold": out["state"]["threshold"], "http": 200})
        messages += out["incident_msgs"]
    incs = [[x[0], x[1], json.loads(x[2]), x[3], x[4]] for x in store.conn.execute(
        "SELECT status, severity, reasons, signal_count, slack_messages FROM incidents ORDER BY id")]
    alerts = [list(x) for x in store.conn.execute("SELECT alert_type, message FROM alerts ORDER BY id")]
    lr = store.get_learning(bot)
    doc = {"stream": "drift (simulated clock)", "retries_after_503": 0, "answers": results, "incidents": incs,
           "alerts": alerts, "messages": messages, "investigations_scheduled": 0,
           "learning": {"state": lr["state"], "threshold": lr["threshold"]}}
    out_path.write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8")
    first = next((i + 1 for i, x in enumerate(results) if x["drift_alert"]), None)
    print(f"wrote {out_path}: {len(results)} answers, {len(incs)} incidents, drift alarm first at answer {first}, "
          f"final state {doc['learning']}")


def compare(a, b, base_sha=None):
    A, B = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (a, b))
    resends = (A.get("retries_after_503", 0), B.get("retries_after_503", 0))
    diffs = [(i, x, y) for i, (x, y) in enumerate(zip(A["answers"], B["answers"])) if x != y]
    if diffs:
        fields = {}
        for i, x, y in diffs:
            for k in x:
                if x.get(k) != y.get(k):
                    fields[k] = fields.get(k, 0) + 1
        print("differences by field: " + ", ".join(f"{k} {n}" for k, n in sorted(fields.items())))
        flagged = lambda D: [r["request_id"] for r in D["answers"] if r.get("is_anomaly")]
        print(f"flagged answers before {flagged(A)}; after {flagged(B)}")
        print(f"incidents before {A['incidents']}; after {B['incidents']}")
        print(f"alerts before {[x[0] for x in A['alerts']]}; after {[x[0] for x in B['alerts']]}")
        print(f"learning before {A['learning']}; after {B['learning']}")
    for i, x, y in diffs[:40]:
        print(f"answer {i + 1}: {x}\n       -> {y}")
    same = {k: A[k] == B[k] for k in ("incidents", "alerts", "messages", "investigations_scheduled", "learning")}
    print(f"answers: {len(A['answers'])} vs {len(B['answers'])}, differing: {len(diffs)}; " + ", ".join(f"{k} same: {v}" for k, v in same.items()))
    print(f"resends after a 503: before {resends[0]}, after {resends[1]}")
    def opened(doc):
        out = {}
        for i, r in enumerate(doc["answers"]):
            inc = r.get("incident")
            if inc and inc["id"] not in out:
                out[inc["id"]] = f"#{inc['id']} opened at answer {i + 1} ({r['request_id']}), SEV{inc['severity']}"
        return list(out.values())
    print(f"incidents before: {len(A['incidents'])} {opened(A)}; after: {len(B['incidents'])} {opened(B)}")
    ok = (not diffs and all(same.values()) and len(A["answers"]) == len(B["answers"]) and resends == (0, 0)
          and all(r["http"] == 200 for r in A["answers"] + B["answers"]))
    if ok:
        print("verdict: match")
        return True
    why = accepted(base_sha)
    strict_ok = len(A["answers"]) == len(B["answers"]) and resends == (0, 0) and \
        all(r["http"] == 200 for r in A["answers"] + B["answers"])
    if why and strict_ok:
        print(f"verdict: differs, accepted on purpose against {base_sha[:7]} ({why})")
        return True
    print("verdict: no match")
    return False


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--compare", nargs=2)
    ap.add_argument("--code", default=str(ROOT), help="the checkout whose main.py is replayed")
    ap.add_argument("--stream", choices=["ingest", "drift"], default="ingest",
                    help="ingest: stream 1 through POST /ingest on Postgres; drift: stream 2 on a simulated clock")
    ap.add_argument("--base-sha", default=None, help="the base commit (to look up an accepted change)")
    args = ap.parse_args()
    if args.compare:
        sys.exit(0 if compare(*args.compare, base_sha=args.base_sha) else 1)
    if args.stream == "drift":
        run_drift(args.out, args.code)
    else:
        run(args.out, args.code)
