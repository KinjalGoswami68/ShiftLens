"""
Local mode: answers, baselines and incidents stay in a file on this machine
(<SHIFTLENS_HOME or ~/.shiftlens>/<bot>.sqlite), detection runs here, and nothing is sent to
ShiftLens's servers.

Two parts, both started by shiftlens.auto(mode="local"):
  - the queue: the SDK's background worker appends each answer to the file's inbox table (standard
    library only, about a millisecond, no model needed);
  - the runner: one process at a time holds a renewable lock in the same file and runs the queued
    answers through the engine (shiftlens.engine.pipeline, the same code as the server), marking
    each one done in the same transaction that stores it. If that process stops, another one takes
    over after LOCK_TTL_S; answers wait in the queue, they are never lost.

Needs `pip install "shiftlens[local]"` (numpy, the embedding model's libraries) and, once,
`shiftlens local setup` (downloads the model). Without them answers are queued and a single
message says what is missing.
"""
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOCK_TTL_S = 60
POLL_S = 1.0
BATCH = 50
RETRY_MISSING_S = 60


def home():
    return Path(os.environ.get("SHIFTLENS_HOME") or (Path.home() / ".shiftlens"))


def slug(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:80] or "bot"


def db_path(name):
    return home() / f"{slug(name)}.sqlite"


def _iso(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


class Local:
    """One bot's local file. `embed`: a function texts -> vectors (default: the offline model).
    `on_incident(bot_name, incident, action, result)`: called after each incident action."""

    def __init__(self, name, embed=None, on_incident=None, clock=None, log=None):
        from .engine import sqlite_store            # standard library only at import time
        self.name, self.path = name, db_path(name)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.store = sqlite_store.SqliteStore(str(self.path), clock=self.clock, log=self.log)
        self.writer = sqlite3.connect(str(self.path), timeout=5, isolation_level=None, check_same_thread=False)
        self.writer.execute("PRAGMA busy_timeout = 5000")
        self._wlock = threading.Lock()
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.embed = embed
        self.on_incident = on_incident or self._print_incident
        self.bot_id = self._bot()
        self._said = set()
        self._stop = threading.Event()
        self._thread = None

    # ---- the queue (any process, any thread) -----------------------------------------------
    def put(self, payload):
        with self._wlock:
            self.writer.execute("INSERT INTO inbox (created_at, payload) VALUES (?, ?)",
                                (_iso(self.clock()), json.dumps(payload)))

    def pending(self):
        return self.store.conn.execute("SELECT count(*) FROM inbox WHERE done_at IS NULL").fetchone()[0]

    # ---- the runner (one process at a time) --------------------------------------------------
    def _bot(self):
        """The file's one bot: read, or created once. The check runs inside the write lock, so
        processes opening a new file at the same time all get the same bot."""
        c = self.store.conn
        with self.store.transaction():
            row = c.execute("SELECT value FROM settings WHERE key = 'bot_id'").fetchone()
            if row:
                return int(row[0])
            bot = self.store.create_bot(self.name)
            c.execute("INSERT INTO settings (key, value) VALUES ('bot_id', ?)", (str(bot),))
        return bot

    def try_lock(self):
        """Take or renew the runner lock. True if this process may run detection now."""
        now = self.clock()
        c = self.store.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT owner, expires_at FROM runner_lock WHERE id = 1").fetchone()
            mine = row is None or row[0] == self.owner or datetime.fromisoformat(row[1]) < now
            if mine:
                c.execute("""INSERT INTO runner_lock (id, owner, expires_at) VALUES (1, ?, ?)
                             ON CONFLICT (id) DO UPDATE SET owner = excluded.owner, expires_at = excluded.expires_at""",
                          (self.owner, _iso(now + timedelta(seconds=LOCK_TTL_S))))
            c.execute("COMMIT")
            return mine
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def release(self):
        self.store.conn.execute("DELETE FROM runner_lock WHERE id = 1 AND owner = ?", (self.owner,))

    def _say_once(self, key, text):
        if key not in self._said:
            self._said.add(key)
            self.log(text)

    def process_pending(self, limit=BATCH):
        """Run up to `limit` queued answers through the pipeline. Returns how many were handled;
        0 also when something needed is missing (the answers stay queued)."""
        try:
            from .engine import pipeline
        except ImportError:
            self._say_once("deps", 'ShiftLens: local mode needs `pip install "shiftlens[local]"`; '
                                   "answers are kept in the queue until then.")
            return 0
        if self.embed is None:
            from .engine.embed_local import Embedder
            self.embed = Embedder()
        rows = self.store.conn.execute("SELECT id, payload FROM inbox WHERE done_at IS NULL ORDER BY id LIMIT ?",
                                       (int(limit),)).fetchall()
        handled = 0
        for inbox_id, raw in rows:
            p = json.loads(raw)
            prompt, response = str(p.get("prompt") or "").strip(), str(p.get("response") or "").strip()
            meta = pipeline.make_meta(self.bot_id, p.get("request_id"), p.get("prompt_version"), p.get("model_version"),
                                      p.get("status"), p.get("latency_ms"), p.get("session_id"))
            vectors = (None, None)
            if prompt:
                try:
                    _, vectors = pipeline.prepare(prompt, response, meta, self.embed)
                except Exception as e:
                    from .engine.embed_local import ModelMissing
                    if isinstance(e, ModelMissing):
                        self._say_once("model", f"ShiftLens: {e}. Answers are kept in the queue until then.")
                        return handled
                    raise
            with self.store.transaction():
                result = None
                if prompt:          # an answer without a question cannot be checked: marked done, not stored
                    result = pipeline.process_answer(self.store, self.bot_id, prompt, response, meta, vectors,
                                                     log=lambda *a: None, now=self.clock())
                self.store.conn.execute("UPDATE inbox SET done_at = ? WHERE id = ?", (_iso(self.clock()), inbox_id))
            handled += 1
            for action in (result or {}).get("incident_msgs", []):
                try:
                    self.on_incident(self.name, result["incident"], action, result)
                except Exception as e:
                    self.log(f"ShiftLens: incident message failed ({type(e).__name__})")
        return handled

    def _print_incident(self, name, inc, action, result):
        verb = {"open": "opened", "escalate": "escalated to", "resolve": "resolved"}.get(action, action)
        sev = f"SEV{inc['severity']}"
        self.log(f"ShiftLens (local): incident #{inc['id']} {verb} {sev if action != 'resolve' else ''} "
                 f"for {name}: {'; '.join(inc['reasons'][:3])}")

    # ---- background ----------------------------------------------------------------------------
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="shiftlens-local", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        try:
            self.release()
        except Exception:
            pass

    def _loop(self):
        while not self._stop.is_set():
            try:
                n = self.process_pending() if self.try_lock() else 0
            except Exception as e:
                self._say_once(f"err-{type(e).__name__}", f"ShiftLens (local): detection paused ({type(e).__name__}); "
                                                          "answers stay queued and are retried.")
                n = 0
            self._stop.wait(0 if n else POLL_S)
