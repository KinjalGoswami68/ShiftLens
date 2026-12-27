"""
Store parity (phase 28, L2): the golden replay's answer stream through the engine pipeline twice,
once on Postgres (PgStore, the server's storage) and once on SQLite (SqliteStore, local mode's),
with the same embeddings, and compare every result: learning state, threshold, flags, distances,
drift alarms, version alarms, incident actions, and at the end the incidents, alerts and the
learning state stored by each.

    python scripts/store_parity.py          # needs DATABASE_URL (CI: the Postgres container)

Postgres side: a scratch schema (PGOPTIONS search_path), dropped at the end; never public.
SQLite side: a temporary file, deleted at the end. Exit code 0 only on an exact match.
"""
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = f"parity_{uuid.uuid4().hex[:8]}"
os.environ["PGOPTIONS"] = f"-c search_path={SCHEMA}"
os.environ["LEARNING_MIN_HOURS"] = "1"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import _engine_path  # noqa: E402,F401
import database  # noqa: E402
import embeddings  # noqa: E402
from golden_replay import stream  # noqa: E402
from pg_store import PgStore  # noqa: E402
from shiftlens.engine import pipeline  # noqa: E402
from shiftlens.engine.sqlite_store import SqliteStore  # noqa: E402

quiet = lambda *a, **k: None


def answers():
    """The stream with metadata and vectors, prepared once so both stores get identical input."""
    out, cache = [], {}

    def embed(texts):
        missing = [t for t in texts if t not in cache]
        if missing:
            for t, v in zip(missing, embeddings.embed(missing)):
                cache[t] = v
        return [cache[t] for t in texts]
    for a in stream():
        meta = pipeline.make_meta(1, a.get("request_id"), a.get("prompt_version"), a.get("model_version"), a.get("status"))
        failed, vectors = pipeline.prepare(a["prompt"].strip(), a["response"].strip(), meta, embed)
        out.append((a["prompt"].strip(), a["response"].strip(), meta, vectors))
    return out


def summary(r):
    inc = r["incident"]
    return {"level": r["level"], "is_anomaly": bool(r["is_anomaly"]),
            "distance": None if r["distance"] is None else round(float(r["distance"]), 6),
            "drift": bool(r["drift_alert"]), "threshold": r["state"]["threshold"],
            "version": r["version_trigger"]["message"] if r["version_trigger"] else None,
            "actions": list(r["incident_msgs"]),
            "incident": None if not inc else [inc["id"], inc["status"], inc["severity"], list(inc["reasons"]),
                                              inc["signal_count"], inc["slack_messages"]]}


def run_pg(items):
    with database.connection() as conn:
        conn.cursor().execute(f'CREATE SCHEMA "{SCHEMA}"')
    database.create_tables()
    with database.connection() as conn:
        bot = database.register_company(conn, "Parity bot")["company_id"]
    results = []
    for prompt, response, meta, vectors in items:
        with database.connection() as conn:
            r = pipeline.process_answer(PgStore(conn), bot, prompt, response, dict(meta), vectors, log=quiet)
        results.append(summary(r))
    with database.connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, severity, reasons, signal_count, slack_messages FROM incidents ORDER BY id")
        incs = [[r[0], r[1], list(r[2]), r[3], r[4]] for r in cur.fetchall()]
        cur.execute("SELECT alert_type, message FROM alerts ORDER BY id")
        alerts = [list(r) for r in cur.fetchall()]
        lr = database.get_learning(conn, bot)
    return results, incs, alerts, [lr["state"], lr["threshold"], len(lr["anchor_ids"] or [])]


def run_sqlite(items, path):
    store = SqliteStore(path, log=quiet)
    bot = store.create_bot("Parity bot")
    results = []
    for prompt, response, meta, vectors in items:
        with store.transaction():
            r = pipeline.process_answer(store, bot, prompt, response, dict(meta), vectors, log=quiet)
        results.append(summary(r))
    incs = [[r[0], r[1], json.loads(r[2]), r[3], r[4]] for r in store.conn.execute(
        "SELECT status, severity, reasons, signal_count, slack_messages FROM incidents ORDER BY id")]
    alerts = [list(r) for r in store.conn.execute("SELECT alert_type, message FROM alerts ORDER BY id")]
    lr = store.get_learning(bot)
    store.close()
    return results, incs, alerts, [lr["state"], lr["threshold"], len(lr["anchor_ids"] or [])]


def main():
    t0 = time.monotonic()
    items = answers()
    print(f"stream: {len(items)} answers, embedded once ({time.monotonic() - t0:.0f} s)")
    try:
        pipeline._cache.clear()
        pg = run_pg(items)
    finally:
        with database.connection() as conn:
            conn.cursor().execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
    pipeline._cache.clear()                          # both bots have id 1: never share the state cache
    fd, path = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    os.remove(path)
    try:
        sq = run_sqlite(items, path)
    finally:
        for f in (path, path + "-wal", path + "-shm"):
            if os.path.exists(f):
                os.remove(f)
    diffs = [(i, a, b) for i, (a, b) in enumerate(zip(pg[0], sq[0])) if a != b]
    for i, a, b in diffs[:10]:
        print(f"answer {i + 1}:\n  postgres {a}\n  sqlite   {b}")
    same = {"incidents": pg[1] == sq[1], "alerts": pg[2] == sq[2], "learning": pg[3] == sq[3]}

    def opened(res):
        seen = {}
        for i, r in enumerate(res):
            if r["incident"] and r["incident"][0] not in seen:
                seen[r["incident"][0]] = f"#{r['incident'][0]} opened at answer {i + 1}, SEV{r['incident'][2]}"
        return list(seen.values())
    print(f"answers: {len(pg[0])} on postgres vs {len(sq[0])} on sqlite, differing: {len(diffs)}; "
          + ", ".join(f"{k} same: {v}" for k, v in same.items()))
    print(f"incidents postgres: {len(pg[1])} {opened(pg[0])}; sqlite: {len(sq[1])} {opened(sq[0])}")
    print(f"learning postgres {pg[3]}, sqlite {sq[3]}; flagged {sum(r['is_anomaly'] for r in pg[0])} / {sum(r['is_anomaly'] for r in sq[0])}")
    ok = not diffs and all(same.values()) and len(pg[0]) == len(sq[0])
    print("verdict:", "match" if ok else "no match")
    return ok


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
