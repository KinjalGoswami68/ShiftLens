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

Incidents: each incident message (opened, escalated, resolved) is written to the file's outbox in
the same transaction as the answer that caused it, then sent by the runner, as on the server: the
'opened' message waits INVESTIGATION_SETTLE_S (60 s) for more of the incident to arrive and carries
the investigation note (rules only: local mode has no LLM). Quiet incidents are closed every
SWEEP_S. If the program exits first, nothing is lost: the next start of this bot (any process)
writes the note and sends what is waiting, with a line saying it is late. A message that cannot be
sent is retried (RETRY_S) and, after GIVE_UP_H hours and GIVE_UP_TRIES tries, printed to the error
output instead and kept in the file. Delivery is at least once: a crash between sending and
recording it can send a message twice.

Needs `pip install "shiftlens[local]"` (numpy, the embedding model's libraries) and, once,
`shiftlens local setup` (downloads the model). Without them answers are queued and a single
message says what is missing.
"""
import concurrent.futures.thread  # noqa: F401  imported now, not during exit: the model libraries need it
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
INVESTIGATION_SETTLE_S = 60        # as the server's INVESTIGATION_SETTLE_SECONDS
SWEEP_S = 120                      # as the server's INCIDENT_SWEEP_SECONDS
SEND_BATCH = 5                     # messages per loop turn (each can take up to 10 s), so the lock is renewed
RETRY_S = (30, 120, 600, 1800, 3600)   # wait after the 1st, 2nd, ... failed try; then hourly
GIVE_UP_TRIES = 8
GIVE_UP_H = 24
LATE_S = 600
DEPS_MESSAGE = ('ShiftLens: local mode needs a few more packages. Install them with: pip install "shiftlens[local]", '
                "then run: shiftlens local setup. Answers are kept in the queue until then.")                       # sent more than 10 min after it was due: the message says so


def home():
    return Path(os.environ.get("SHIFTLENS_HOME") or (Path.home() / ".shiftlens"))


def slug(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:80] or "bot"


def db_path(name):
    return home() / f"{slug(name)}.sqlite"


def _iso(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


_INC_TIMES = ("opened_at", "last_signal_at", "closed_at")


def _inc_json(inc):
    return json.dumps({k: (_iso(v) if k in _INC_TIMES and v else v) for k, v in inc.items()})


def _inc_load(raw):
    inc = json.loads(raw)
    for k in _INC_TIMES:
        if inc.get(k):
            inc[k] = datetime.fromisoformat(inc[k])
    return inc


def _trigger_json(trigger):
    if not trigger:
        return None
    return json.dumps({k: (_iso(v) if isinstance(v, datetime) else v) for k, v in trigger.items()}, default=str)


def _trigger_load(raw):
    if not raw:
        return None
    t = json.loads(raw)
    if t.get("first_seen"):
        t["first_seen"] = datetime.fromisoformat(t["first_seen"])
    return t


class Local:
    """One bot's local file. `embed`: a function texts -> vectors (default: the offline model).
    `on_incident(bot_name, incident, action, result)`: optional, called after each incident action
    (the message itself goes through the outbox). `send`: (text, event) -> (sent, reason, where);
    default: the bot's destination in config.json, else the error output."""

    def __init__(self, name, embed=None, on_incident=None, clock=None, log=None, send=None):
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
        self.on_incident = on_incident
        self.send = send or self._send
        self.bot_id = self._bot()
        self._last_sweep = None
        self.blocked = None         # "deps" | "model" while answers cannot be checked
        self._stopped = False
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
            from .engine import messages, pipeline, runwatch
        except ImportError:
            self.blocked = "deps"
            self._say_once("deps", DEPS_MESSAGE)
            return 0
        if self.embed is None:
            from .engine.embed_local import Embedder
            self.embed = Embedder()
        self.blocked = None
        rows = self.store.conn.execute("SELECT id, payload FROM inbox WHERE done_at IS NULL ORDER BY id LIMIT ?",
                                       (int(limit),)).fetchall()
        handled = 0
        for inbox_id, raw in rows:
            p = json.loads(raw)
            is_run = p.get("_kind") == "run"          # a run (B2): its answer, then the run in the same transaction
            if is_run:
                p = {**p, "prompt": p.get("question"), "response": p.get("answer"),
                     "latency_ms": p.get("latency_ms", p.get("duration_ms"))}
            prompt, response = str(p.get("prompt") or "").strip(), str(p.get("response") or "").strip()
            meta = pipeline.make_meta(self.bot_id, p.get("request_id"), p.get("prompt_version"), p.get("model_version"),
                                      p.get("status"), p.get("latency_ms"), p.get("session_id"),
                                      p.get("release"), p.get("repo_url"))
            vectors = (None, None)
            if prompt:
                try:
                    _, vectors = pipeline.prepare(prompt, response, meta, self.embed)
                except Exception as e:
                    from .engine.embed_local import ModelMissing
                    if isinstance(e, ModelMissing):
                        self.blocked = "model"
                        self._say_once("model", f"ShiftLens: {e}. Answers are kept in the queue until then.")
                        return handled
                    if isinstance(e, ImportError):      # numpy is there but the model's libraries are not
                        self.blocked = "deps"
                        self._say_once("deps", DEPS_MESSAGE)
                        return handled
                    raise
            with self.store.transaction():
                result = None
                if prompt:          # an answer without a question cannot be checked: marked done, not stored
                    save_run = (lambda output_id: self.store.save_run(self.bot_id, output_id, {**p, "request_id": meta["request_id"]})) \
                        if is_run else None
                    agent = (lambda now: runwatch.incident_reasons(self.store, self.bot_id, now)) if is_run else None
                    result = pipeline.process_answer(self.store, self.bot_id, prompt, response, meta, vectors,
                                                     after_save=save_run, log=lambda *a: None, now=self.clock(),
                                                     after_run=agent)
                    for action in result.get("incident_msgs", []):     # none for a duplicate request_id
                        # as the server: 'opened' with a baseline waits for the note; the rest go now
                        note = action == "open" and messages.opening_note(result["incident"], result["ready"]) is None
                        self._queue(result["incident"], action, investigate=note,
                                    trigger=result["version_trigger"] if note else None,
                                    delay=INVESTIGATION_SETTLE_S if note else 0)
                self.store.conn.execute("UPDATE inbox SET done_at = ? WHERE id = ?", (_iso(self.clock()), inbox_id))
            handled += 1
            if self.on_incident:
                for action in (result or {}).get("incident_msgs", []):
                    try:
                        self.on_incident(self.name, result["incident"], action, result)
                    except Exception as e:
                        self.log(f"ShiftLens: on_incident failed ({type(e).__name__})")
        return handled

    # ---- the outbox: incident messages, written in the answer's transaction ----------------------
    def _queue(self, inc, action, investigate=False, trigger=None, delay=0):
        now = self.clock()
        self.store.conn.execute(
            """INSERT INTO outbox (bot_id, incident_id, action, incident, trigger_info, investigate, created_at, due_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (self.bot_id, inc["id"], action, _inc_json(inc), _trigger_json(trigger), int(bool(investigate)),
             _iso(now), _iso(now + timedelta(seconds=delay))))

    def waiting(self):
        """(answers not checked yet, messages not sent yet) in this bot's file."""
        c = self.store.conn
        answers = c.execute("SELECT count(*) FROM inbox WHERE done_at IS NULL").fetchone()[0]
        messages = c.execute("SELECT count(*) FROM outbox WHERE sent_at IS NULL AND given_up_at IS NULL").fetchone()[0]
        return answers, messages

    def sweep(self):
        """Close quiet incidents (the server's incident sweeper). Returns how many were closed."""
        from .engine import incidents
        now, closed = self.clock(), 0
        with self.store.transaction():
            for inc in self.store.open_incidents(self.bot_id):
                inc2, actions = incidents.sweep(inc, now)
                if "resolve" in actions:
                    inc2["company_id"] = self.bot_id
                    if incidents.slack_allowed(inc2, "resolve"):
                        inc2["slack_messages"] += 1
                        self._queue(inc2, "resolve")
                    self.store.save_incident(self.bot_id, inc2)
                    closed += 1
        self._last_sweep = now
        return closed

    def _note(self, inc, trigger):
        """The rules-only investigation note (shiftlens.engine.notes, as the server's fallback).
        (text or None, result or None)."""
        from .engine import incidents, notes
        start = inc["opened_at"] - timedelta(minutes=incidents.WINDOW_MINUTES)
        w_start, baseline, rows = self.store.fetch_window(
            self.bot_id, start=trigger["first_seen"] if trigger else None, signal_since=None if trigger else start)
        if w_start is None or not rows:
            with self.store.transaction():
                self.store.save_investigation(self.bot_id, inc["id"], "failed")
            return None, None
        past = self.store.past_investigations(self.bot_id)
        pack = notes.analyse(self.name, w_start, baseline, rows, past, trigger=trigger)
        report = notes.rules_only_report(pack)
        with self.store.transaction():
            inv_id = self.store.save_investigation(self.bot_id, inc["id"], "running")
            text = notes.slack_text(self.name, inv_id, report, "rules", pack, rules_line="Rules-only report (local mode)")
            self.store.conn.execute(
                "UPDATE investigations SET status = 'done', cause = ?, confidence = ?, written_by = 'rules', report = ? "
                "WHERE id = ?", (report["cause"], report["confidence"],
                                 json.dumps({"report": report, "pack": pack, "slack_text": text}, default=str), inv_id))
        return text, {"id": inv_id, "report": report, "written_by": "rules"}

    def _write(self, row):
        """The message's text and event, written once (retries send the same words)."""
        from .engine import messages
        oid, action, inc, trigger, investigate = row["id"], row["action"], _inc_load(row["incident"]), \
            _trigger_load(row["trigger_info"]), row["investigate"]
        note, result = None, None
        if action == "open":
            if investigate:
                try:
                    note, result = self._note(inc, trigger)
                except Exception as e:
                    note = f"_No investigation note: it could not be written ({type(e).__name__})._"
                if note is None:
                    note = "_No investigation note: no flagged answers in the window._"
            else:
                note = messages.opening_note(inc, False)
        text = messages.incident_text(self.name, inc, action, note=note)
        event = messages.incident_event(self.name, inc, action, result)
        with self.store.transaction():
            self.store.conn.execute("UPDATE outbox SET text = ?, event = ?, investigation_id = ? WHERE id = ?",
                                    (text, json.dumps(event), result["id"] if result else None, oid))
        return text, event

    def _send(self, text, event):
        from . import local_alerts
        try:
            dest = local_alerts.destination(slug(self.name))
        except local_alerts.Refused as e:
            return False, str(e), "config"
        if dest is None:
            self.log("ShiftLens (local):\n" + text)
            return True, "ok", "stderr"
        sent, reason = local_alerts.send(dest, text, event)
        return sent, reason, dest["destination"]

    def deliver(self, limit=SEND_BATCH):
        """Send the outbox messages that are due. Returns how many were sent."""
        now = self.clock()
        cols = ("id", "incident_id", "action", "incident", "trigger_info", "investigate", "due_at", "text", "event", "attempts",
                "created_at")
        rows = [dict(zip(cols, r)) for r in self.store.conn.execute(
            f"""SELECT {', '.join(cols)} FROM outbox
                WHERE bot_id = ? AND sent_at IS NULL AND given_up_at IS NULL AND due_at <= ?
                AND (next_try_at IS NULL OR next_try_at <= ?) ORDER BY due_at, id LIMIT ?""",
            (self.bot_id, _iso(now), _iso(now), int(limit))).fetchall()]
        sent_n = 0
        for row in rows:
            text, event = row["text"], json.loads(row["event"]) if row["event"] else None
            if text is None:
                text, event = self._write(row)
            due = datetime.fromisoformat(row["due_at"])
            late = (now - due).total_seconds() > LATE_S
            if late:
                why = "earlier tries failed" if row["attempts"] else "ShiftLens was not running then"
                text = f"_Sent late: this was due at {due.strftime('%d %b %H:%M')} UTC ({why})._\n" + text
            ok, reason, where = self.send(text, event)
            with self.store.transaction():
                if ok:
                    self.store.conn.execute("UPDATE outbox SET sent_at = ?, sent_to = ?, attempts = attempts + 1, "
                                            "last_error = NULL WHERE id = ?", (_iso(self.clock()), where, row["id"]))
                    sent_n += 1
                    continue
                tries = row["attempts"] + 1
                if tries >= GIVE_UP_TRIES and now - due >= timedelta(hours=GIVE_UP_H):
                    self.store.conn.execute("UPDATE outbox SET attempts = ?, last_error = ?, given_up_at = ? WHERE id = ?",
                                            (tries, reason[:200], _iso(self.clock()), row["id"]))
                else:
                    wait = RETRY_S[min(tries - 1, len(RETRY_S) - 1)]
                    self.store.conn.execute("UPDATE outbox SET attempts = ?, last_error = ?, next_try_at = ? WHERE id = ?",
                                            (tries, reason[:200], _iso(now + timedelta(seconds=wait)), row["id"]))
            if tries >= GIVE_UP_TRIES and now - due >= timedelta(hours=GIVE_UP_H):
                self.log(f"ShiftLens (local): could not send this message to {where} after {tries} tries "
                         f"({reason}). It is kept in {self.path}. The message:\n{text}")
            elif tries == 1:
                self.log(f"ShiftLens (local): incident #{row['incident_id']} message not sent to {where} "
                         f"({reason}); retrying.")
        return sent_n

    # ---- background ----------------------------------------------------------------------------
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="shiftlens-local", daemon=True)
            self._thread.start()

    def stop(self, join_s=3):
        """Stop the runner and say what is still waiting (it is handled the next time this bot runs)."""
        if self._stopped:
            return
        self._stopped = True
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=join_s)
        try:
            self.release()
        except Exception:
            pass
        try:
            answers, messages = self.waiting()
        except Exception:
            return
        n_of = lambda n, w: f"{n} {w}" if n == 1 else f"{n} {w}s"
        parts = [f"{n_of(answers, 'answer')} not checked yet"] if answers else []
        if messages:
            parts.append(f"{n_of(messages, 'incident message')} not sent yet (an 'opened' message waits "
                         f"{INVESTIGATION_SETTLE_S} s for its note)")
        if parts:
            one = (answers + messages) == 1
            self.log(f"ShiftLens (local): {' and '.join(parts)}. {'It is' if one else 'They are'} kept in "
                     f"{self.path} and handled the next time this bot runs.")

    def idle(self):
        """True when nothing is waiting: every answer checked and every message sent."""
        return self.waiting() == (0, 0)

    def _loop(self):
        while not self._stop.is_set():
            try:
                n = 0
                if self.try_lock():
                    # messages first: they need no model, so a short run still sends what is waiting
                    n = self.deliver()
                    if self._last_sweep is None or (self.clock() - self._last_sweep).total_seconds() >= SWEEP_S:
                        self.sweep()
                    n += self.process_pending()
            except Exception as e:
                if self._stop.is_set():         # stopping (program exit): what is left waits in the file
                    break
                self._say_once(f"err-{type(e).__name__}", f"ShiftLens (local): detection paused ({type(e).__name__}); "
                                                          "answers stay queued and are retried.")
                n = 0
            self._stop.wait(0 if n else POLL_S)
