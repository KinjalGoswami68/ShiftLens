"""Phase 33 L3a: local mode (sdk/shiftlens/local.py). The queue, the single-runner lock, processing
through the engine pipeline, several writer processes, and the SDK's auto(mode="local") making no
network call. A fake embedder (deterministic vectors) stands in for the model."""
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "tests"))
import numpy as np  # noqa: E402

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


CENTER = np.random.default_rng(7).normal(size=384)


def fake_embed(texts):
    """Deterministic vectors: seeded from SHA-256 of the text. (It used Python's hash(), which is
    randomised per process, so about 1 run in 75 got vectors whose "normal" traffic tripped the drift
    alarm, and 6 tests failed on CI for 6daffab, phase 33.)"""
    out = []
    for t in texts:
        rng = np.random.default_rng(int.from_bytes(hashlib.sha256(t.encode("utf-8")).digest()[:4], "big"))
        v = CENTER + rng.normal(scale=0.05, size=384)
        out.append((v / np.linalg.norm(v)).astype(np.float32))
    return out


class Home(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"SHIFTLENS_HOME": self.home, "LEARNING_MIN_HOURS": "1"})
        self.env.start()
        from shiftlens import local
        from shiftlens.engine import pipeline
        self.local, self.pipeline = local, pipeline
        pipeline._cache.clear()

    def tearDown(self):
        self.pipeline._cache.clear()
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)


class QueueAndProcess(Home):
    def test_answers_are_queued_then_stored_once(self):
        clock = Clock()
        L = self.local.Local("support bot", embed=fake_embed, clock=clock, log=lambda *a: None)
        self.assertEqual(L.path, Path(self.home) / "support-bot.sqlite")
        for i in range(5):
            L.put({"prompt": f"Where is order {i}?", "response": f"It ships tomorrow, order {i}.", "request_id": f"r{i}"})
        L.put({"prompt": "Where is order 0?", "response": "It ships tomorrow, order 0.", "request_id": "r0"})   # a retry
        self.assertEqual(L.pending(), 6)
        self.assertTrue(L.try_lock())
        self.assertEqual(L.process_pending(), 6)
        self.assertEqual(L.pending(), 0)
        n = L.store.conn.execute("SELECT count(*) FROM outputs").fetchone()[0]
        self.assertEqual(n, 5)                                  # the retry stored nothing
        row = L.store.conn.execute("SELECT response_embedding IS NOT NULL, quality_flags FROM outputs LIMIT 1").fetchone()
        self.assertEqual(row, (1, "[]"))

    def test_failed_call_is_stored_without_vectors(self):
        L = self.local.Local("bot", embed=fake_embed, clock=Clock(), log=lambda *a: None)
        L.put({"prompt": "Where is order 7?", "response": "", "status": "error", "request_id": "e1"})
        L.try_lock(); L.process_pending()
        self.assertEqual(L.store.conn.execute("SELECT response_embedding, quality_flags FROM outputs").fetchone(),
                         (None, '["error"]'))

    def test_missing_model_library_says_what_to_install(self):
        logs = []

        def no_library(texts):
            raise ModuleNotFoundError("No module named 'fastembed'")
        L = self.local.Local("bot", embed=no_library, clock=Clock(), log=logs.append)
        L.put({"prompt": "q?", "response": "a.", "request_id": "x"})
        self.assertEqual(L.process_pending(), 0)
        self.assertEqual(L.blocked, "deps")
        self.assertEqual(L.pending(), 1)
        self.assertIn('pip install "shiftlens[local]"', logs[0])

    def test_incident_reaches_the_callback(self):
        clock, seen = Clock(), []
        L = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *a: None,
                             on_incident=lambda name, inc, action, result: seen.append((action, inc["severity"])))
        L.try_lock()
        for i in range(80):
            L.put({"prompt": "Where is my order?", "response": f"It ships soon, order {i}.", "request_id": f"n{i}",
                   "prompt_version": "v1"})
            L.process_pending(); clock.t += timedelta(minutes=3)
        self.assertEqual(L.store.get_learning(L.bot_id)["state"], "ready")
        for i in range(6):
            L.put({"prompt": "Where is my order?", "response": "", "status": "error", "request_id": f"e{i}"})
            L.process_pending(); clock.t += timedelta(minutes=1)
        actions = [a for a, _ in seen]
        self.assertEqual(actions[0], "open")                     # day-1 error rate first (SEV3) ...
        self.assertEqual(seen[-1][1], 1)                         # ... then 5 failed calls: SEV1


class RunnerLock(Home):
    def test_one_runner_at_a_time_and_takeover(self):
        clock = Clock()
        a = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *a: None)
        b = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *a: None)
        self.assertNotEqual(a.owner, b.owner)
        self.assertTrue(a.try_lock())
        self.assertFalse(b.try_lock())
        clock.t += timedelta(seconds=30)
        self.assertTrue(a.try_lock())                            # renewed
        clock.t += timedelta(seconds=30)
        self.assertFalse(b.try_lock())                           # still a's (renewed 30 s ago)
        clock.t += timedelta(seconds=self.local.LOCK_TTL_S + 1)
        self.assertTrue(b.try_lock())                            # a stopped renewing: b takes over
        self.assertFalse(a.try_lock())
        b.release()
        self.assertTrue(a.try_lock())


WRITER = """
import os, sys
sys.path.insert(0, {sdk!r})
os.environ["SHIFTLENS_HOME"] = {home!r}
from shiftlens import local
L = local.Local("shared bot", embed=lambda t: None, log=lambda *a: None)
for i in range(200):
    L.put({{"prompt": "q", "response": "a", "request_id": "{tag}-%d" % i}})
"""


class SeveralProcesses(Home):
    def test_writers_in_parallel_lose_nothing(self):
        procs = [subprocess.Popen([sys.executable, "-c", WRITER.format(sdk=str(ROOT / "sdk"), home=self.home, tag=f"w{k}")])
                 for k in range(4)]
        for p in procs:
            self.assertEqual(p.wait(timeout=120), 0)
        c = sqlite3.connect(str(Path(self.home) / "shared-bot.sqlite"))
        rows = [json.loads(r[0])["request_id"] for r in c.execute("SELECT payload FROM inbox")]
        c.close()
        self.assertEqual(len(rows), 800); self.assertEqual(len(set(rows)), 800)


class SdkLocalMode(Home):
    def test_auto_local_queues_and_never_touches_the_network(self):
        from test_sdk import MSGS, fake_openai
        sys.modules.pop("openai.resources.chat.completions", None)
        import shiftlens
        sl = importlib.reload(shiftlens)
        oa = fake_openai()
        logs = []
        calls = []
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(OSError("network used"))), \
             mock.patch("socket.create_connection", side_effect=lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(OSError("network used"))), \
             mock.patch.object(sys, "stderr", new=type("E", (), {"write": lambda s, t: logs.append(t), "flush": lambda s: None})()):
            sl.auto(mode="local", prompt_version="v1", name="local test bot")
            oa.Completions().create(model="m", messages=MSGS)
            self.assertFalse(sl.flush(5))      # written to the file, but not checked: no model yet
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any("setup" in t for t in logs):
                time.sleep(0.1)
            st = sl.stats()
            sl._state["local"].stop()
        self.assertEqual(calls, [])                              # no registration, no request of any kind
        self.assertEqual(st["mode"], "local"); self.assertEqual(st["local_pending"], 1)   # waits for the model
        self.assertTrue(any("shiftlens local setup" in t for t in logs), logs)
        c = sqlite3.connect(st["local_file"])
        payload = json.loads(c.execute("SELECT payload FROM inbox").fetchone()[0])
        c.close()
        self.assertEqual((payload["prompt"], payload["prompt_version"]), ("Can I return my phone?", "v1"))
        self.assertNotIn("context", payload)
        self.assertFalse((Path(self.home) / "config.json").exists())     # no key was registered or saved


if __name__ == "__main__":
    unittest.main()
