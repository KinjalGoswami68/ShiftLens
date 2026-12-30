"""Phase 33: found while reproducing the 6 CI failures of 6daffab.

1. Two local bots in one process shared one detector state: the state cache was keyed by bot id
   only, and every local file's bot has id 1. Now keyed by storage + bot id.
2. The hourly state rebuild used this computer's clock even when a simulated clock was passed in,
   so replays (scorecard, golden stream 2) never rebuilt hourly the way the server does.
3. The tests' fake embedder used Python's hash(), randomised per process, so the test input (and
   with it the incidents) changed from run to run.
"""
import os
import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "tests"))
from test_local_mode import Clock, Home, fake_embed  # noqa: E402


def normal(i):
    return {"prompt": "Where is my order?", "response": f"It ships soon, order {i}.", "request_id": f"n{i}"}


class StatePerBot(Home):
    def test_two_local_bots_in_one_process_keep_their_own_state(self):
        clock = Clock()
        a = self.local.Local("bot a", embed=fake_embed, clock=clock, log=lambda *x: None)
        b = self.local.Local("bot b", embed=fake_embed, clock=clock, log=lambda *x: None)
        self.assertEqual((a.bot_id, b.bot_id), (1, 1))           # ids are only unique within one file
        for i in range(80):
            a.put(normal(i)); a.process_pending(); clock.t += timedelta(minutes=3)
        self.assertEqual(a.store.get_learning(a.bot_id)["state"], "ready")
        b.put({"prompt": "Hello?", "response": "Hi there.", "request_id": "b1"}); b.process_pending()
        st_b = self.pipeline._cache[self.pipeline.cache_key(b.store, b.bot_id)]
        self.assertEqual(st_b["state"], "learning")              # b's own state, not a's ready baseline
        self.assertEqual(len(st_b["rows"]), 0)                    # built before its first answer was stored
        st_a = self.pipeline._cache[self.pipeline.cache_key(a.store, a.bot_id)]
        self.assertEqual(st_a["state"], "ready")

    def test_same_file_shares_one_state(self):
        """Two connections to the same file are the same bot: one state, as on the server."""
        clock = Clock()
        a = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *x: None)
        a2 = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *x: None)
        self.assertEqual(self.pipeline.cache_key(a.store, 1), self.pipeline.cache_key(a2.store, 1))

    def test_server_key_is_unchanged(self):
        """PgStore has no cache_scope: the server's key is (None, company id), one database."""
        class PgLike:
            pass
        self.assertEqual(self.pipeline.cache_key(PgLike(), 12), (None, 12))

    def test_a_new_in_memory_store_never_reuses_a_dead_ones_key(self):
        """In-memory stores were keyed by id(store); Python reuses ids after garbage collection, so a new
        store could pick up a closed one's cached state."""
        import gc
        from shiftlens.engine.sqlite_store import SqliteStore
        scopes = []
        for _ in range(50):
            s = SqliteStore(":memory:", log=lambda *a: None)
            scopes.append(s.cache_scope)
            s.close()
            del s
            gc.collect()
        self.assertEqual(len(set(scopes)), 50)


class RebuildOnTheAnswersClock(Home):
    def test_state_is_rebuilt_after_an_hour_of_simulated_time(self):
        clock = Clock()
        L = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *x: None)
        for i in range(80):
            L.put(normal(i)); L.process_pending(); clock.t += timedelta(minutes=3)
        key = self.pipeline.cache_key(L.store, L.bot_id)
        self.assertEqual(self.pipeline._cache[key]["state"], "ready")
        L.put(normal(100)); L.process_pending()
        before = self.pipeline._cache[key]["since_build"]
        clock.t += timedelta(hours=2)          # 2 hours of the bot's time, a fraction of a second of ours
        L.put(normal(101)); L.process_pending()
        self.assertEqual(self.pipeline._cache[key]["since_build"], 0, f"not rebuilt (was {before})")
        self.assertEqual(self.pipeline._cache[key]["built_at"], clock.t)


class TestInputIsTheSameEveryRun(unittest.TestCase):
    def test_fake_embed_does_not_depend_on_the_hash_seed(self):
        code = (f"import sys; sys.path.insert(0, {str(ROOT / 'tests')!r}); sys.path.insert(0, {str(ROOT / 'sdk')!r})\n"
                "from test_local_mode import fake_embed\n"
                "print(round(float(fake_embed(['It ships soon, order 7.'])[0][:5].sum()), 6))")
        outs = {subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                               env=dict(os.environ, PYTHONHASHSEED=seed)).stdout.strip() for seed in ("1", "29", "140")}
        self.assertEqual(len(outs), 1, outs)


if __name__ == "__main__":
    unittest.main()
