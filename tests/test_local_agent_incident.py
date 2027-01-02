"""Phase 53 (C2) in local mode: scripted agent runs through Local (the inbox, the pipeline, the run
watch, the outbox). A loop opens one incident, SEV2, whose reason says what changed and names run
ids, with no investigation note (it reads answers, not runs); a quiet stream opens nothing."""
import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

from test_local_alerts import Sent  # noqa: E402
from test_local_mode import Clock, Home, fake_embed  # noqa: E402


class LocalAgentIncident(Home):
    def feed(self, case):
        import agent_sim
        from shiftlens.engine import runwatch
        runwatch.forget()
        runs = agent_sim.stream(case, 1, 300, 100)
        clock, send = Clock(), Sent(where="slack")
        L = self.local.Local("agent bot", embed=fake_embed, clock=clock, log=lambda *a: None, send=send)
        L.try_lock()
        for i, p in enumerate(runs):
            p = dict(p, answer=f"Your order {i % 37} ships soon.")       # answers vary a little, like real ones
            L.put(p)
            L.process_pending()
            L.deliver()
            clock.t += timedelta(minutes=5 if i < 300 else 1)
        clock.t += timedelta(minutes=1)
        L.deliver()
        return L, send

    def test_a_loop_opens_one_agent_incident(self):
        L, send = self.feed("loop")
        opened = [t for t, _e in send.calls if " opened " in t]
        self.assertEqual(len(opened), 1, [t[:80] for t, _e in send.calls])
        text = opened[0]
        self.assertIn("opened (SEV2)", text)
        self.assertIn("agent runs: ", text)
        self.assertIn("same arguments 3+ times", text)
        self.assertRegex(text, r"e\.g\. runs #\d+")
        self.assertIn("No investigation note for agent runs", text)
        incs = L.store.open_incidents(L.bot_id)
        self.assertEqual(len(incs), 1)
        L.release(); L.store.close()

    def test_a_quiet_stream_opens_nothing(self):
        L, send = self.feed("quiet")
        self.assertEqual([t for t, _e in send.calls if " opened " in t], [])
        L.release(); L.store.close()


if __name__ == "__main__":
    unittest.main()
