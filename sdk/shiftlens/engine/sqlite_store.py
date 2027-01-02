"""
SQLite storage for the engine pipeline (local mode, phase 28 L2). Same methods and the same
meaning as the server's PgStore over Postgres (pipeline.py lists them); a parity check runs one
answer stream through both and compares every result.

The file is the user's: answers, vectors, baselines, incidents. Nothing here opens a network
connection.

Format:
  - times are UTC ISO-8601 text with microseconds ("2026-12-27T10:00:00.000000+00:00"), so they
    sort as text and come back as timezone-aware datetimes;
  - vectors are float32 bytes (the same precision as Postgres REAL[]); lists are JSON text.

Migrations: LOCAL_MIGRATIONS is append-only, numbered from 1. Each one runs once, inside one
transaction, and is recorded in schema_migrations. Before migrating a file that already has
data, a copy is written next to it (<file>.backup-v<from>-<UTC time>), so an upgrade can always be
undone by putting the copy back.

Concurrency: WAL journal and a 5 s busy timeout. Each answer is one short write transaction
(`with store.transaction():`). Which process runs the detection is decided by the runner lock
in local mode (L3), not here.
"""
import itertools
import json
import os
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

HARD_STATUSES = ("error", "timeout", "failed", "failure")
VERSION_FIELDS = ("prompt_version", "model_version")
_INC_COLS = ("id", "company_id", "status", "severity", "opened_at", "last_signal_at", "closed_at",
             "flapping", "reopen_count", "signal_count", "reasons", "slack_messages")
_WINDOW_KEYS = ["id", "request_id", "ts", "prompt", "response", "is_anomaly", "similarity", "status",
                "prompt_version", "model_version", "latency_ms", "prompt_embedding", "response_embedding",
                "release_label", "repo_url"]
_WINDOW_COLS = ("id, request_id, ts, prompt, response, is_anomaly, similarity, status, prompt_version, "
                "model_version, latency_ms, prompt_embedding, response_embedding, release_label, repo_url")
NOT_FAILED = ("trim(coalesce(response, '')) <> '' AND lower(coalesce(status, '')) NOT IN "
              "('error', 'timeout', 'failed', 'failure')")

LOCAL_MIGRATIONS = [
    (1, "local schema v1: bots, answers, alerts, incidents, investigations", [
        """CREATE TABLE bots (
               id               INTEGER PRIMARY KEY,
               name             TEXT    NOT NULL,
               created_at       TEXT    NOT NULL,
               learning_state   TEXT    NOT NULL DEFAULT 'learning',
               ready_at         TEXT,
               anchor_ids       TEXT,             -- JSON list of answer ids, frozen at ready
               threshold        REAL,
               threshold_low    REAL,
               threshold_high   REAL,
               state_checked_at TEXT)""",
        """CREATE TABLE outputs (
               id                 INTEGER PRIMARY KEY,
               bot_id             INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
               ts                 TEXT    NOT NULL,
               prompt             TEXT    NOT NULL,
               response           TEXT    NOT NULL,
               quality_score      REAL,
               is_anomaly         INTEGER NOT NULL DEFAULT 0,
               similarity         REAL,
               prompt_embedding   BLOB,
               response_embedding BLOB,
               request_id         TEXT,
               prompt_version     TEXT,
               model_version      TEXT,
               status             TEXT,
               latency_ms         INTEGER,
               session_hash       TEXT,
               is_nonanswer       INTEGER,
               qa_relevance       REAL,
               quality_flags      TEXT,             -- JSON list
               source             TEXT    NOT NULL DEFAULT 'live')""",
        "CREATE UNIQUE INDEX outputs_request_idx ON outputs (bot_id, request_id) WHERE request_id IS NOT NULL",
        "CREATE INDEX outputs_bot_ts_idx ON outputs (bot_id, ts)",
        """CREATE TABLE alerts (
               id         INTEGER PRIMARY KEY,
               bot_id     INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
               alert_type TEXT    NOT NULL,
               message    TEXT    NOT NULL,
               ts         TEXT    NOT NULL)""",
        "CREATE INDEX alerts_bot_idx ON alerts (bot_id, ts)",
        """CREATE TABLE incidents (
               id             INTEGER PRIMARY KEY,
               bot_id         INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
               status         TEXT    NOT NULL,
               severity       INTEGER NOT NULL,
               opened_at      TEXT    NOT NULL,
               last_signal_at TEXT    NOT NULL,
               closed_at      TEXT,
               flapping       INTEGER NOT NULL DEFAULT 0,
               reopen_count   INTEGER NOT NULL DEFAULT 0,
               signal_count   INTEGER NOT NULL DEFAULT 0,
               reasons        TEXT    NOT NULL DEFAULT '[]',
               slack_messages INTEGER NOT NULL DEFAULT 0)""",
        "CREATE INDEX incidents_bot_idx ON incidents (bot_id, opened_at)",
        """CREATE TABLE investigations (
               id          INTEGER PRIMARY KEY,
               bot_id      INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
               incident_id INTEGER,
               created_at  TEXT    NOT NULL,
               status      TEXT    NOT NULL DEFAULT 'running',
               cause       TEXT,
               confidence  REAL,
               written_by  TEXT,
               report      TEXT)""",
    ]),
    (2, "local mode: answer queue, single-runner lock, settings", [
        """CREATE TABLE inbox (
               id         INTEGER PRIMARY KEY,
               created_at TEXT    NOT NULL,
               payload    TEXT    NOT NULL,           -- the answer as the SDK sends it (JSON)
               done_at    TEXT)""",
        "CREATE INDEX inbox_pending_idx ON inbox (done_at, id)",
        """CREATE TABLE runner_lock (
               id         INTEGER PRIMARY KEY CHECK (id = 1),
               owner      TEXT    NOT NULL,           -- host:pid:random of the process running detection
               expires_at TEXT    NOT NULL)""",
        """CREATE TABLE settings (
               key   TEXT PRIMARY KEY,
               value TEXT NOT NULL)""",
    ]),
    (3, "local mode: alert outbox (notes and alerts survive a process exit)", [
        """CREATE TABLE outbox (
               id               INTEGER PRIMARY KEY,
               bot_id           INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
               incident_id      INTEGER NOT NULL,
               action           TEXT    NOT NULL,      -- open | escalate | resolve
               incident         TEXT    NOT NULL,      -- the incident as it was at the action (JSON)
               trigger_info     TEXT,                  -- a version regression that opened it (JSON)
               investigate      INTEGER NOT NULL DEFAULT 0,
               created_at       TEXT    NOT NULL,
               due_at           TEXT    NOT NULL,      -- 'open' with a baseline: 60 s later, as on the server
               text             TEXT,                  -- written once, at the first try; retries send it unchanged
               event            TEXT,                  -- the plain webhook's structured fields (JSON)
               investigation_id INTEGER,
               attempts         INTEGER NOT NULL DEFAULT 0,
               next_try_at      TEXT,
               last_error       TEXT,                  -- a short reason, never a URL
               sent_at          TEXT,
               sent_to          TEXT,                  -- slack | discord | webhook | stderr
               given_up_at      TEXT)""",
        "CREATE INDEX outbox_waiting_idx ON outbox (sent_at, given_up_at, due_at)",
    ]),
    (4, "release label: the deployed commit or deploy id of each answer, and the repository address", [
        "ALTER TABLE outputs ADD COLUMN release_label TEXT",
        "ALTER TABLE outputs ADD COLUMN repo_url TEXT",
    ]),
    (5, "agent runs: the tool steps behind an answer (names, ok, timing, keyed hash; never arguments or results)", [
        """CREATE TABLE runs (
               id             INTEGER PRIMARY KEY,
               bot_id         INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
               output_id      INTEGER,                -- the run's answer in outputs
               request_id     TEXT    NOT NULL,
               created_at     TEXT    NOT NULL,
               status         TEXT    NOT NULL,       -- ok | error | timeout
               prompt_version TEXT,
               model_version  TEXT,
               tools_version  TEXT,
               model_calls    INTEGER NOT NULL DEFAULT 1,
               steps_count    INTEGER NOT NULL DEFAULT 0,
               failed_steps   INTEGER NOT NULL DEFAULT 0,
               max_repeat     INTEGER NOT NULL DEFAULT 0,
               duration_ms    INTEGER,
               steps          TEXT    NOT NULL DEFAULT '[]')   -- [[tool, ok, ms, status_source, args_hash], ...]""",
        "CREATE UNIQUE INDEX runs_request_idx ON runs (bot_id, request_id)",
        "CREATE INDEX runs_bot_time_idx ON runs (bot_id, created_at)",
    ]),
]


def run_summary(steps):
    """(failed_steps, max_repeat) for [[tool, ok, ms, status_source, args_hash], ...], as the server's
    main.run_summary: calls that failed, and the most calls of one tool with the same arguments."""
    failed = sum(1 for st in steps if st[1] is False)
    counts = {}
    for st in steps:
        counts[(st[0], st[4])] = counts.get((st[0], st[4]), 0) + 1
    return failed, max(counts.values(), default=0)


def iso(t):
    """UTC ISO text with microseconds (sorts as text)."""
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def parse(s):
    return None if s is None else datetime.fromisoformat(s)


def vec_to_blob(v):
    if v is None:
        return None
    import numpy as np                 # only where vectors are used: the SDK queues answers without numpy
    return np.asarray(v, dtype=np.float32).tobytes()


def blob_to_list(b):
    if b is None:
        return None
    import numpy as np
    return np.frombuffer(b, dtype=np.float32).tolist()


def migrate(conn, path=None, log=print):
    """Apply pending LOCAL_MIGRATIONS in order; back the file up first if it already has data.
    Safe when several processes open the same new file at once: each migration takes the file's
    write lock (BEGIN IMMEDIATE) and re-checks whether another process applied it meanwhile."""
    conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)""")
    before = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    if path and before and any(m[0] not in before for m in LOCAL_MIGRATIONS) and os.path.exists(path):
        # an upgrade of a file that already has data: copy it first (outside any lock; if two
        # processes upgrade at once, both copies are complete files)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        copy = f"{path}.backup-v{max(before)}-{stamp}"
        dst = sqlite3.connect(copy)
        conn.backup(dst)
        dst.close()
        log(f"ShiftLens: backed up {os.path.basename(path)} to {os.path.basename(copy)} before upgrading it")
    applied = []
    for version, name, statements in LOCAL_MIGRATIONS:
        conn.execute("BEGIN IMMEDIATE")
        try:
            done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
            if version in done:            # another process applied it meanwhile
                conn.execute("COMMIT")
                continue
            for sql in statements:
                conn.execute(sql)
            conn.execute("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                         (version, name, iso(datetime.now(timezone.utc))))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        applied.append(version)
    return applied


_MEMORY_SEQ = itertools.count(1)


class SqliteStore:
    """`path`: the file (":memory:" for tests). `clock`: returns the current UTC datetime; a
    replay passes a simulated clock, everything else uses the real one."""

    def __init__(self, path, clock=None, log=print):
        self.path = path
        # the state cache's scope (pipeline.cache_key): this file, or this in-memory database only. A counter,
        # not id(self): Python reuses ids after a store is garbage collected, and a new in-memory store must
        # never pick up a dead one's cached state.
        self.cache_scope = ("sqlite", os.path.abspath(path) if path != ":memory:" else f":memory:{next(_MEMORY_SEQ)}")
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.conn = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._wal()
        migrate(self.conn, None if path == ":memory:" else path, log=log)

    def _wal(self, tries=50):
        """WAL journal (persistent in the file). Switching needs the file to itself and does not
        wait on the busy timeout, so a process that opens a new file while another one is setting
        it up retries for up to ~10 s."""
        import time
        for k in range(tries):
            try:
                if self.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                    return
                self.conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or k == tries - 1:
                    raise
                time.sleep(0.2)

    def close(self):
        self.conn.close()

    @contextmanager
    def transaction(self):
        """One write transaction (one answer): committed at the end, rolled back on error."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _now(self):
        return self.clock()

    # ---- bots (local mode; the server has its own registration) ----------------------------
    def create_bot(self, name):
        cur = self.conn.execute("INSERT INTO bots (name, created_at) VALUES (?, ?)", (name, iso(self._now())))
        return cur.lastrowid

    # ---- the pipeline's interface ----------------------------------------------------------
    def output_exists(self, bot_id, request_id):
        if not request_id:
            return False
        return self.conn.execute("SELECT 1 FROM outputs WHERE bot_id = ? AND request_id = ?",
                                 (int(bot_id), request_id)).fetchone() is not None

    def get_learning(self, bot_id):
        r = self.conn.execute("""SELECT learning_state, ready_at, anchor_ids, threshold, threshold_low, threshold_high
                                 FROM bots WHERE id = ?""", (int(bot_id),)).fetchone()
        if not r:
            return None
        return {"state": r[0], "ready_at": parse(r[1]), "anchor_ids": json.loads(r[2]) if r[2] else None,
                "threshold": r[3], "threshold_low": r[4], "threshold_high": r[5]}

    def save_learning(self, bot_id, state, threshold=None, low=None, high=None, anchor_ids=None):
        """As database.save_learning: ready_at and anchor_ids only on the first move to 'ready'."""
        now = iso(self._now())
        self.conn.execute("""
            UPDATE bots SET learning_state = ?, threshold = ?, threshold_low = ?, threshold_high = ?,
                state_checked_at = ?,
                ready_at   = CASE WHEN ? = 'ready' AND ready_at IS NULL THEN ? ELSE ready_at END,
                anchor_ids = CASE WHEN ? = 'ready' AND anchor_ids IS NULL THEN ? ELSE anchor_ids END
            WHERE id = ?""", (state, threshold, low, high, now, state, now, state,
                              json.dumps(anchor_ids) if anchor_ids is not None else None, int(bot_id)))

    def _accepted(self, rows):
        return [(r[0], parse(r[1]), blob_to_list(r[2]), r[3], r[4]) for r in rows]

    def accepted_rows(self, bot_id, limit=500, older_than_hours=None):
        sql = f"""SELECT id, ts, response_embedding, response, latency_ms FROM outputs
                  WHERE bot_id = ? AND is_anomaly = 0 AND response_embedding IS NOT NULL AND {NOT_FAILED}"""
        args = [int(bot_id)]
        if older_than_hours is not None:
            sql += " AND ts < ?"
            args.append(iso(self._now() - timedelta(hours=int(older_than_hours))))
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        return self._accepted(self.conn.execute(sql, args).fetchall())

    def rows_by_ids(self, ids):
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self._accepted(self.conn.execute(
            f"""SELECT id, ts, response_embedding, response, latency_ms FROM outputs
                WHERE id IN ({marks}) AND response_embedding IS NOT NULL ORDER BY id""", [int(i) for i in ids]).fetchall())

    def incident_open(self, bot_id, hours=2):
        """As database.incident_open: an investigation in the last `hours` counts as open."""
        return self.conn.execute("SELECT 1 FROM investigations WHERE bot_id = ? AND created_at > ? LIMIT 1",
                                 (int(bot_id), iso(self._now() - timedelta(hours=hours)))).fetchone() is not None

    def save_output(self, bot_id, prompt, response, quality_score, is_anomaly, similarity=None,
                    prompt_embedding=None, response_embedding=None, meta=None):
        meta = meta or {}
        ts = meta.get("timestamp")
        cur = self.conn.execute("""
            INSERT INTO outputs (bot_id, ts, prompt, response, quality_score, is_anomaly, similarity,
                                 prompt_embedding, response_embedding, request_id, prompt_version, model_version,
                                 status, latency_ms, session_hash, is_nonanswer, qa_relevance, quality_flags, source,
                                 release_label, repo_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (bot_id, request_id) WHERE request_id IS NOT NULL DO NOTHING""",
            (int(bot_id), iso(ts) if isinstance(ts, datetime) else (ts or iso(self._now())), str(prompt), str(response),
             float(quality_score) if quality_score is not None else None, int(is_anomaly),
             float(similarity) if similarity is not None else None,
             vec_to_blob(prompt_embedding), vec_to_blob(response_embedding), meta.get("request_id"),
             meta.get("prompt_version"), meta.get("model_version"), meta.get("status"), meta.get("latency_ms"),
             meta.get("session_hash"), None if meta.get("is_nonanswer") is None else int(bool(meta["is_nonanswer"])),
             meta.get("qa_relevance"), None if meta.get("quality_flags") is None else json.dumps(list(meta["quality_flags"])),
             meta.get("source") or "live", meta.get("release"), meta.get("repo_url")))
        return cur.lastrowid if cur.rowcount == 1 else None

    # ---- agent runs (B2), the same shape as the server's agent_runs ----
    def save_run(self, bot_id, output_id, run):
        """Store one run (its answer is already in outputs); returns its id, or None if this
        request_id is already stored. `run`: request_id, status, model_calls, steps
        ([{tool, ok, ms, status_source, args_hash}]), and optionally prompt_version,
        model_version, tools_version, duration_ms."""
        steps = [[st.get("tool"), st.get("ok"), st.get("ms"), st.get("status_source") or "exact", st.get("args_hash")]
                 for st in (run.get("steps") or [])][:100]
        failed, repeat = run_summary(steps)
        cur = self.conn.execute("""
            INSERT INTO runs (bot_id, output_id, request_id, created_at, status, prompt_version, model_version,
                              tools_version, model_calls, steps_count, failed_steps, max_repeat, duration_ms, steps)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (bot_id, request_id) DO NOTHING""",
            (int(bot_id), output_id, str(run["request_id"]), iso(self._now()), str(run.get("status") or "ok"),
             run.get("prompt_version"), run.get("model_version"), run.get("tools_version"),
             1 if run.get("model_calls") is None else int(run["model_calls"]), len(steps), failed, repeat, run.get("duration_ms"), json.dumps(steps)))
        return cur.lastrowid if cur.rowcount == 1 else None

    _RUN_COLS = """r.id, r.request_id, r.created_at, r.status, r.prompt_version, r.model_version, r.tools_version,
                   r.model_calls, r.steps_count, r.failed_steps, r.max_repeat, r.duration_ms, r.steps"""

    @staticmethod
    def _run(row, full=False):
        steps = json.loads(row[12] or "[]")
        out = {"id": row[0], "request_id": row[1], "created_at": row[2], "status": row[3], "prompt_version": row[4],
               "model_version": row[5], "tools_version": row[6], "model_calls": row[7], "steps_count": row[8],
               "failed_steps": row[9], "max_repeat": row[10], "duration_ms": row[11],
               "tools": list(dict.fromkeys(st[0] for st in steps))}
        if full:
            out["steps"] = [{"tool": st[0], "ok": st[1], "ms": st[2], "status_source": st[3], "args_hash": st[4]}
                            for st in steps]
        return out

    def list_runs(self, bot_id, limit=50, failed_only=False):
        """Newest first, each with its question and whether its answer was flagged."""
        where = " AND (r.failed_steps > 0 OR r.status != 'ok')" if failed_only else ""
        rows = self.conn.execute(f"""SELECT {self._RUN_COLS}, o.prompt, o.is_anomaly
                                     FROM runs r LEFT JOIN outputs o ON o.id = r.output_id
                                     WHERE r.bot_id = ?{where}
                                     ORDER BY r.created_at DESC, r.id DESC LIMIT ?""", (int(bot_id), int(limit))).fetchall()
        out = []
        for r in rows:
            run = self._run(r)
            run.update({"question": r[13], "flagged": bool(r[14])})
            out.append(run)
        return out

    def run_rows(self, bot_id, limit, older_than_hours=None, before_id=None, since=None):
        """Runs for the run checks, newest first: [{id, created_at, prompt_version, model_version,
        tools_version, steps}]; only runs at least older_than_hours old, stored before run before_id,
        or created at or after `since`."""
        where, args = ["bot_id = ?"], [int(bot_id)]
        if since is not None:
            where.append("created_at >= ?")
            args.append(iso(since))
        if older_than_hours is not None:
            where.append("created_at <= ?")
            args.append(iso(self._now() - timedelta(hours=float(older_than_hours))))
        if before_id is not None:             # runs stored before that one (by time, then id)
            where.append("(created_at, id) < (SELECT created_at, id FROM runs WHERE id = ?)")
            args.append(int(before_id))
        rows = self.conn.execute(f"""SELECT id, created_at, prompt_version, model_version, tools_version, steps FROM runs
                                     WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC LIMIT ?""",
                                 (*args, int(limit))).fetchall()
        return [{"id": r[0], "created_at": parse(r[1]), "prompt_version": r[2], "model_version": r[3],
                 "tools_version": r[4], "steps": json.loads(r[5] or "[]")} for r in rows]

    def count_runs(self, bot_id):
        return self.conn.execute("SELECT count(*) FROM runs WHERE bot_id = ?", (int(bot_id),)).fetchone()[0]

    def run_span(self, bot_id):
        """(number of runs, time of the first run or None)."""
        n, first = self.conn.execute("SELECT count(*), min(created_at) FROM runs WHERE bot_id = ?", (int(bot_id),)).fetchone()
        return int(n), (parse(first) if first else None)

    def agent_alert_since(self, bot_id, marker, since=None):
        """Has an agent_run alert with this [kind:tool] marker been stored at or after `since` (ever, if None)?"""
        q = "SELECT 1 FROM alerts WHERE bot_id = ? AND alert_type = 'agent_run' AND instr(message, ?) = 1"
        args = [int(bot_id), marker]
        if since is not None:
            q += " AND ts >= ?"
            args.append(iso(since))
        return self.conn.execute(q + " LIMIT 1", args).fetchone() is not None

    def get_run(self, bot_id, run_id):
        """One run with its steps, question and final answer; None if not this bot's."""
        row = self.conn.execute(f"""SELECT {self._RUN_COLS}, o.prompt, o.response, o.quality_flags, o.similarity, o.is_anomaly
                                    FROM runs r LEFT JOIN outputs o ON o.id = r.output_id
                                    WHERE r.bot_id = ? AND r.id = ?""", (int(bot_id), int(run_id))).fetchone()
        if not row:
            return None
        out = self._run(row, full=True)
        out.update({"question": row[13], "answer": row[14], "quality_flags": json.loads(row[15]) if row[15] else [],
                    "distance": None if row[16] is None else round(1.0 - float(row[16]), 4), "flagged": bool(row[17])})
        return out

    def save_alert(self, bot_id, alert_type, message):
        return self.conn.execute("INSERT INTO alerts (bot_id, alert_type, message, ts) VALUES (?, ?, ?, ?)",
                                 (int(bot_id), str(alert_type), str(message), iso(self._now()))).lastrowid

    def count_version_rows(self, bot_id, field, value):
        assert field in VERSION_FIELDS
        return self.conn.execute(f"SELECT count(*) FROM outputs WHERE bot_id = ? AND {field} = ?",
                                 (int(bot_id), value)).fetchone()[0]

    def _window(self, rows):
        out = []
        for r in rows:
            d = dict(zip(_WINDOW_KEYS, r))
            d["ts"] = parse(d["ts"])
            d["prompt_embedding"] = blob_to_list(d["prompt_embedding"])
            d["response_embedding"] = blob_to_list(d["response_embedding"])
            out.append(d)
        return out

    def version_group(self, bot_id, field, value, group_limit=50, baseline_limit=300):
        assert field in VERSION_FIELDS
        first = self.conn.execute(f"SELECT min(ts) FROM outputs WHERE bot_id = ? AND {field} = ?",
                                  (int(bot_id), value)).fetchone()[0]
        if first is None:
            return None, [], []
        baseline = self._window(self.conn.execute(
            f"""SELECT {_WINDOW_COLS} FROM outputs WHERE bot_id = ? AND ts < ? AND {field} IS NOT ?
                ORDER BY ts DESC LIMIT ?""", (int(bot_id), first, value, int(baseline_limit))).fetchall())
        group = self._window(self.conn.execute(
            f"""SELECT {_WINDOW_COLS} FROM outputs WHERE bot_id = ? AND {field} = ?
                ORDER BY ts ASC LIMIT ?""", (int(bot_id), value, int(group_limit))).fetchall())
        return parse(first), list(reversed(baseline)), group

    def version_alert_exists(self, bot_id, field, value):
        return self.conn.execute("""SELECT 1 FROM alerts WHERE bot_id = ? AND alert_type = 'version_regression'
                                    AND instr(message, ?) > 0 LIMIT 1""",
                                 (int(bot_id), f"[{field}={value}]")).fetchone() is not None

    def _inc(self, r):
        if not r:
            return None
        d = dict(zip(_INC_COLS, r))
        for k in ("opened_at", "last_signal_at", "closed_at"):
            d[k] = parse(d[k])
        d["flapping"] = bool(d["flapping"])
        d["reasons"] = json.loads(d["reasons"])
        return d

    def current_incident(self, bot_id, flap_hours=2):
        cols = ", ".join("bot_id" if c == "company_id" else c for c in _INC_COLS)
        return self._inc(self.conn.execute(
            f"""SELECT {cols} FROM incidents WHERE bot_id = ? AND (status = 'open' OR closed_at > ?)
                ORDER BY opened_at DESC LIMIT 1""",
            (int(bot_id), iso(self._now() - timedelta(hours=int(flap_hours))))).fetchone())

    def save_incident(self, bot_id, inc):
        t = lambda v: None if v is None else iso(v)
        vals = (inc["status"], inc["severity"], t(inc["opened_at"]), t(inc["last_signal_at"]), t(inc["closed_at"]),
                int(bool(inc["flapping"])), inc["reopen_count"], inc["signal_count"], json.dumps(inc["reasons"]),
                inc["slack_messages"])
        if inc.get("id") is None:
            return self.conn.execute("""INSERT INTO incidents (status, severity, opened_at, last_signal_at, closed_at,
                                        flapping, reopen_count, signal_count, reasons, slack_messages, bot_id)
                                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", vals + (int(bot_id),)).lastrowid
        self.conn.execute("""UPDATE incidents SET status=?, severity=?, opened_at=?, last_signal_at=?, closed_at=?,
                             flapping=?, reopen_count=?, signal_count=?, reasons=?, slack_messages=? WHERE id=?""",
                          vals + (int(inc["id"]),))
        return inc["id"]

    # ---- investigation notes (local mode; the server's are in database.py) --------------------
    def fetch_window(self, bot_id, lookback_minutes=30, baseline_limit=300, incident_limit=300, start=None,
                     signal_since=None):
        """As database.fetch_window: (incident_start, baseline_rows, incident_rows)."""
        from .notes import change_point
        b = int(bot_id)
        if start is None and signal_since is not None:
            rows = self.conn.execute("""
                SELECT ts, (is_anomaly = 1 OR coalesce(is_nonanswer, 0) = 1
                            OR coalesce(quality_flags, '[]') NOT IN ('[]', 'null', '')) FROM outputs
                WHERE bot_id = ? AND ts >= ? ORDER BY ts""", (b, iso(signal_since))).fetchall()
            start = change_point([(parse(t), bool(hit)) for t, hit in rows])
        if start is None:
            first = self.conn.execute("""
                SELECT min(ts) FROM outputs
                WHERE bot_id = ? AND (is_anomaly = 1 OR coalesce(quality_flags, '[]') NOT IN ('[]', 'null', ''))
                AND ts > ?""", (b, iso(self._now() - timedelta(minutes=int(lookback_minutes))))).fetchone()[0]
            start = parse(first)
        if start is None:
            return None, [], []
        baseline = self._window(self.conn.execute(
            f"SELECT {_WINDOW_COLS} FROM outputs WHERE bot_id = ? AND ts < ? ORDER BY ts DESC LIMIT ?",
            (b, iso(start), int(baseline_limit))).fetchall())
        incident = self._window(self.conn.execute(
            f"SELECT {_WINDOW_COLS} FROM outputs WHERE bot_id = ? AND ts >= ? ORDER BY ts ASC LIMIT ?",
            (b, iso(start), int(incident_limit))).fetchall())
        return start, list(reversed(baseline)), incident

    def past_investigations(self, bot_id, days=30):
        """As database.get_past_investigations."""
        rows = self.conn.execute("""SELECT id, created_at, cause, confidence FROM investigations
                                    WHERE bot_id = ? AND status = 'done' AND created_at > ?
                                    ORDER BY created_at DESC LIMIT 20""",
                                 (int(bot_id), iso(self._now() - timedelta(days=int(days))))).fetchall()
        return [{"id": r[0], "created_at": parse(r[1]), "cause": r[2], "confidence": r[3]} for r in rows]

    def save_investigation(self, bot_id, incident_id, status, report=None, cause=None, confidence=None,
                           written_by=None):
        return self.conn.execute("""INSERT INTO investigations (bot_id, incident_id, created_at, status, cause,
                                    confidence, written_by, report) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                 (int(bot_id), incident_id, iso(self._now()), status, cause, confidence, written_by,
                                  None if report is None else json.dumps(report, default=str))).lastrowid

    def open_incidents(self, bot_id):
        cols = ", ".join("bot_id" if c == "company_id" else c for c in _INC_COLS)
        return [self._inc(r) for r in self.conn.execute(
            f"SELECT {cols} FROM incidents WHERE bot_id = ? AND status = 'open' ORDER BY id", (int(bot_id),))]

    def window_counts(self, bot_id, minutes=30, usual_days=7):
        now = self._now()
        since, before = iso(now - timedelta(minutes=minutes)), iso(now - timedelta(days=usual_days))
        n, flagged, nonans, hard = self.conn.execute(f"""
            SELECT count(*), coalesce(sum(is_anomaly = 1), 0), coalesce(sum(coalesce(is_nonanswer, 0) = 1), 0),
                   coalesce(sum(lower(coalesce(status, '')) IN {HARD_STATUSES}), 0)
            FROM outputs WHERE bot_id = ? AND ts > ?""", (int(bot_id), since)).fetchone()
        flags = [json.loads(r[0]) if r[0] else [] for r in self.conn.execute(
            "SELECT quality_flags FROM outputs WHERE bot_id = ? AND ts > ? AND source = 'live' ORDER BY id",
            (int(bot_id), since))]
        usual = self.conn.execute("SELECT avg(is_anomaly) FROM outputs WHERE bot_id = ? AND ts > ? AND ts <= ?",
                                  (int(bot_id), before, since)).fetchone()[0]
        return {"answers": n, "flagged": flagged, "nonanswers": nonans, "hard_failures": hard,
                "usual_flag_rate": float(usual) if usual is not None else 0.0, "quality_flags": flags}
