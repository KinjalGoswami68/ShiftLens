"""Phase 28 L2: the SQLite store (local mode) and its numbered migrations. No model, no network:
vectors are synthetic and time is a simulated clock. The Postgres-vs-SQLite comparison on real
embeddings is scripts/store_parity.py (CI, golden workflow)."""
import ast
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _engine_path  # noqa: E402,F401
import numpy as np  # noqa: E402

from shiftlens.engine import pipeline, sqlite_store  # noqa: E402
from shiftlens.engine.sqlite_store import SqliteStore  # noqa: E402

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
quiet = lambda *a, **k: None


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


def vec(seed, base=None, spread=0.05):
    rng = np.random.default_rng(seed)
    v = (base if base is not None else rng.normal(size=384)) + rng.normal(scale=spread, size=384)
    return (v / np.linalg.norm(v)).astype(np.float32)


class TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "shiftlens.sqlite")

    def tearDown(self):
        for f in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, f))
            except OSError:
                pass


class Migrations(TempDir):
    def versions(self, path):
        c = sqlite3.connect(path)
        try:
            return [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")]
        finally:
            c.close()

    def test_fresh_file_gets_every_migration_once(self):
        s = SqliteStore(self.path, log=quiet); s.close()
        self.assertEqual(self.versions(self.path), [m[0] for m in sqlite_store.LOCAL_MIGRATIONS])
        s = SqliteStore(self.path, log=quiet); s.close()            # reopening applies nothing
        self.assertEqual(self.versions(self.path), [m[0] for m in sqlite_store.LOCAL_MIGRATIONS])
        self.assertEqual([f for f in os.listdir(self.dir) if ".backup-" in f], [])

    def test_upgrade_backs_up_first_and_keeps_data(self):
        s = SqliteStore(self.path, log=quiet)
        bot = s.create_bot("kept"); s.close()
        extra = (len(sqlite_store.LOCAL_MIGRATIONS) + 1, "test: a new column", ["ALTER TABLE bots ADD COLUMN note TEXT"])
        logs = []
        with mock.patch.object(sqlite_store, "LOCAL_MIGRATIONS", sqlite_store.LOCAL_MIGRATIONS + [extra]):
            s = SqliteStore(self.path, log=logs.append)
            self.assertEqual(s.conn.execute("SELECT name FROM bots WHERE id = ?", (bot,)).fetchone()[0], "kept")
            s.conn.execute("SELECT note FROM bots").fetchall()
            s.close()
        last = len(sqlite_store.LOCAL_MIGRATIONS)
        backups = [f for f in os.listdir(self.dir) if f".backup-v{last}-" in f]
        self.assertEqual(len(backups), 1, os.listdir(self.dir))
        self.assertIn("backed up", logs[0])
        old = sqlite3.connect(os.path.join(self.dir, backups[0]))
        self.assertEqual(old.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], last)
        self.assertEqual(old.execute("SELECT name FROM bots").fetchone()[0], "kept")
        old.close()
        self.assertEqual(self.versions(self.path), list(range(1, last + 2)))

    def test_failing_migration_changes_nothing(self):
        SqliteStore(self.path, log=quiet).close()
        bad = (len(sqlite_store.LOCAL_MIGRATIONS) + 1, "test: fails halfway", ["CREATE TABLE half_done (x INTEGER)", "THIS IS NOT SQL"])
        with mock.patch.object(sqlite_store, "LOCAL_MIGRATIONS", sqlite_store.LOCAL_MIGRATIONS + [bad]):
            with self.assertRaises(sqlite3.Error):
                SqliteStore(self.path, log=quiet)
        c = sqlite3.connect(self.path)
        self.assertIsNone(c.execute("SELECT name FROM sqlite_master WHERE name = 'half_done'").fetchone())
        c.close()
        self.assertEqual(self.versions(self.path), [m[0] for m in sqlite_store.LOCAL_MIGRATIONS])

    def test_migrations_are_append_only_and_numbered(self):
        nums = [m[0] for m in sqlite_store.LOCAL_MIGRATIONS]
        self.assertEqual(nums, list(range(1, len(nums) + 1)))


class Semantics(unittest.TestCase):
    """Each method means what the Postgres function means (database.py)."""

    def setUp(self):
        self.clock = Clock()
        self.s = SqliteStore(":memory:", clock=self.clock, log=quiet)
        self.bot = self.s.create_bot("bot")

    def save(self, rid, response="an answer", anomaly=0, status=None, v=None, **meta):
        out = self.s.save_output(self.bot, "q", response, None, anomaly, None, v, v if v is not None else vec(len(rid)),
                                 {"request_id": rid, "status": status, "quality_flags": meta.pop("flags", []),
                                  "is_nonanswer": meta.pop("nonanswer", False), **meta})
        self.clock.advance(minutes=1)
        return out

    def test_duplicate_request_id_stores_nothing(self):
        self.assertIsNotNone(self.save("a"))
        self.assertIsNone(self.save("a"))
        self.assertTrue(self.s.output_exists(self.bot, "a"))
        self.assertFalse(self.s.output_exists(self.bot, None))

    def test_baseline_rows_leave_out_flagged_failed_and_empty(self):
        ok = self.save("ok")
        self.save("flagged", anomaly=1)
        self.save("err", response="", status="error", v=None)
        self.save("timeout", response="Request timed out", status="timeout")
        self.save("blank", response="   ")
        ids = [r[0] for r in self.s.accepted_rows(self.bot, limit=10)]
        self.assertEqual(ids, [ok])
        row = self.s.accepted_rows(self.bot, limit=10)[0]
        self.assertIsInstance(row[1], datetime); self.assertEqual(len(row[2]), 384)
        self.assertEqual(self.s.accepted_rows(self.bot, limit=10, older_than_hours=1), [])
        self.clock.advance(hours=2)
        self.assertEqual([r[0] for r in self.s.accepted_rows(self.bot, limit=10, older_than_hours=1)], [ok])

    def test_learning_anchor_frozen_at_first_ready(self):
        self.s.save_learning(self.bot, "provisional", 0.3, 0.29, 0.31)
        self.assertIsNone(self.s.get_learning(self.bot)["anchor_ids"])
        self.s.save_learning(self.bot, "ready", 0.3, 0.29, 0.31, anchor_ids=[1, 2, 3])
        first = self.s.get_learning(self.bot)
        self.clock.advance(hours=1)
        self.s.save_learning(self.bot, "ready", 0.35, 0.34, 0.36, anchor_ids=[9])
        later = self.s.get_learning(self.bot)
        self.assertEqual(later["anchor_ids"], [1, 2, 3]); self.assertEqual(later["ready_at"], first["ready_at"])
        self.assertEqual(later["threshold"], 0.35)

    def test_window_counts_cover_the_last_30_minutes(self):
        self.save("old", anomaly=1)
        self.clock.advance(minutes=40)
        self.save("new1", flags=["refusal"], nonanswer=True)
        self.save("new2", response="", status="error", flags=["error"], v=None)
        w = self.s.window_counts(self.bot)
        self.assertEqual((w["answers"], w["flagged"], w["nonanswers"], w["hard_failures"]), (2, 0, 1, 1))
        self.assertEqual(w["quality_flags"], [["refusal"], ["error"]])
        self.assertEqual(w["usual_flag_rate"], 1.0)            # the older answer was flagged

    def test_incident_reopens_only_within_flap_hours(self):
        inc = {"id": None, "status": "resolved", "severity": 2, "opened_at": T0, "last_signal_at": T0,
               "closed_at": self.clock(), "flapping": False, "reopen_count": 0, "signal_count": 1,
               "reasons": ["r"], "slack_messages": 2}
        iid = self.s.save_incident(self.bot, inc)
        self.assertEqual(self.s.current_incident(self.bot, flap_hours=2)["id"], iid)
        self.clock.advance(hours=3)
        self.assertIsNone(self.s.current_incident(self.bot, flap_hours=2))

    def test_version_group_and_one_alert_per_version(self):
        for i in range(5):
            self.save(f"v1-{i}", prompt_version="v1")
        for i in range(3):
            self.save(f"v2-{i}", prompt_version="v2")
        first, base, group = self.s.version_group(self.bot, "prompt_version", "v2")
        self.assertEqual([r["request_id"] for r in base], [f"v1-{i}" for i in range(5)])
        self.assertEqual([r["request_id"] for r in group], ["v2-0", "v2-1", "v2-2"])
        self.assertEqual(self.s.count_version_rows(self.bot, "prompt_version", "v2"), 3)
        self.assertFalse(self.s.version_alert_exists(self.bot, "prompt_version", "v2"))
        self.s.save_alert(self.bot, "version_regression", "[prompt_version=v2] answers changed")
        self.assertTrue(self.s.version_alert_exists(self.bot, "prompt_version", "v2"))


class PipelineOnSqlite(unittest.TestCase):
    def test_learns_then_failed_calls_open_an_incident(self):
        clock = Clock()
        s = SqliteStore(":memory:", clock=clock, log=quiet)
        bot = s.create_bot("bot")
        pipeline._cache.clear()
        center = np.random.default_rng(7).normal(size=384)
        last = None
        with mock.patch.dict(os.environ, {"LEARNING_MIN_HOURS": "1"}):
            for i in range(80):
                meta = pipeline.make_meta(bot, f"n{i}", "v1", "m")
                failed, vectors = pipeline.prepare("Where is my order?", f"It ships soon, order {i}.", meta,
                                                   lambda texts: [vec(1000 + i, center), vec(i, center)])
                with s.transaction():
                    last = pipeline.process_answer(s, bot, "Where is my order?", f"It ships soon, order {i}.",
                                                   meta, vectors, log=quiet, now=clock())
                clock.advance(minutes=3)
            self.assertEqual(last["level"], "ready")
            for i in range(6):
                meta = pipeline.make_meta(bot, f"e{i}", "v1", "m", status="error")
                failed, vectors = pipeline.prepare("Where is my order?", "", meta, None)
                self.assertTrue(failed)
                with s.transaction():
                    last = pipeline.process_answer(s, bot, "Where is my order?", "", meta, vectors, log=quiet, now=clock())
                clock.advance(minutes=1)
        self.assertEqual(last["incident"]["severity"], 1)
        self.assertIn("failed answers", " ".join(last["incident"]["reasons"]))
        pipeline._cache.clear()
        s.close()


class NoNetwork(unittest.TestCase):
    def test_store_imports_nothing_that_talks_to_a_network(self):
        tree = ast.parse((ROOT / "sdk" / "shiftlens" / "engine" / "sqlite_store.py").read_text(encoding="utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        # notes: the engine's investigation rules (numpy only, no network), for local notes (L3b)
        self.assertEqual(mods - {"itertools", "json", "os", "shutil", "sqlite3", "contextlib", "datetime", "time", "numpy", "notes"}, set())

    def test_queueing_needs_no_numpy(self):
        """The SDK queues answers into the local file without numpy installed."""
        import subprocess
        code = ("import sys, builtins; real = builtins.__import__\n"
                "def block(n, *a, **k):\n"
                "    if n.split('.')[0] == 'numpy': raise ImportError('numpy blocked')\n"
                "    return real(n, *a, **k)\n"
                "builtins.__import__ = block\n"
                f"sys.path.insert(0, {str(ROOT / 'sdk')!r})\n"
                "from shiftlens.engine.sqlite_store import SqliteStore\n"
                "s = SqliteStore(':memory:', log=lambda *a: None); print(s.create_bot('x'))\n")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr); self.assertEqual(out.stdout.strip(), "1")


if __name__ == "__main__":
    unittest.main()
