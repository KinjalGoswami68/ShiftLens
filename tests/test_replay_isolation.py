"""Test bots in one replay process do not affect each other (phase 33, after the 29 Dec order check).

The scorecard and the false-alarm studies run many test bots one after another in one process
(scripts/m10_scorecard.py `Bot`, production pipeline, in-memory SQLite, simulated clock, hourly
rebuilds). A few bots run forwards and then in reverse order must give identical results, answer by
answer: the level, the distance, the flag, and every incident action. Deterministic fake vectors stand
in for the model (what is checked is the replay and the engine's per-bot state, not the embeddings),
so this runs in CI in seconds.
"""
import hashlib
import sys
import unittest
from datetime import timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import m10_scorecard as sc  # noqa: E402

DIM = 384


def vec(text, centre, spread=0.05):
    rng = np.random.default_rng(int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:4], "big"))
    v = centre + rng.normal(scale=spread, size=DIM)
    return (v / np.linalg.norm(v)).astype(np.float32)


def make_bot(k):
    """Bot k: 200 history answers 5 min apart, then 80 answers one a minute. Each bot has its own
    normal; bot 1's traffic drifts away from it, bot 2's has failed calls, so incidents open."""
    centre = np.random.default_rng(100 + k).normal(size=DIM)
    other = np.random.default_rng(900 + k).normal(size=DIM)
    qs = [f"bot {k} question {i % 25}" for i in range(280)]
    hist = [(q, f"bot {k} normal answer {i}") for i, q in enumerate(qs[:200])]
    traffic = []
    for i, q in enumerate(qs[200:]):
        changed = (k == 1 and i >= 20) or (k == 2 and 30 <= i < 45)
        traffic.append((q, f"bot {k} {'changed' if changed else 'normal'} answer {200 + i}"))
    texts = hist + traffic
    vectors = [vec(a, other if "changed" in a and k == 1 else centre) for _, a in texts]
    rows = sc.rows_for(hist, "v1", "m1", sc.T0, 5, "b", vectors[:200])
    t1 = rows[-1]["ts"] + timedelta(minutes=60)
    rows += sc.rows_for(traffic, "v1", "m1", t1, 1, "i", vectors[200:])
    for r in rows:
        if "changed" in r["response"] and k == 2:
            r["status"], r["response"] = "error", ""
    prompt_vec = {q: vec(q, centre) for q in set(qs)}
    return rows, prompt_vec


def run(rows, prompt_vec):
    bot = sc.Bot(rows[0]["ts"], prompt_vec)
    trace = []
    for r in [dict(x) for x in rows]:            # a fresh copy: feed() writes into the row
        out = bot.feed(r)
        trace.append((out["level"], None if out["distance"] is None else round(float(out["distance"]), 6),
                      bool(out["is_anomaly"]), tuple(out["incident_msgs"])))
    bot.close()
    return trace


class ReplayIsolation(unittest.TestCase):
    def test_bots_give_identical_results_forwards_and_in_reverse(self):
        bots = [make_bot(k) for k in range(4)]
        forwards = [run(*b) for b in bots]
        backwards = [run(*b) for b in reversed(bots)][::-1]
        for k, (f, b) in enumerate(zip(forwards, backwards)):
            self.assertEqual(f, b, f"bot {k} gave a different result after other bots ran")
        # the check means something only if the bots reached ready and some incidents opened
        self.assertTrue(all(any(level == "ready" for level, *_ in t) for t in forwards))
        self.assertGreaterEqual(sum(any("open" in m for *_, m in t) for t in forwards), 2)


if __name__ == "__main__":
    unittest.main()
