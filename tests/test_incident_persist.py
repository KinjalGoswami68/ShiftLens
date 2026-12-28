"""
The incident step (main._incident_step until phase 28, now shiftlens.engine.pipeline.incident_step)
must store every signal on an open incident, not only actions.

Found live 2026-11-11 (Volt incident #6): a later flagged answer and a version
regression on an open incident changed last_signal_at / signal_count / reasons in
memory, returned no action, and were never saved, so the incident closed 30 min after
its first signal. No database: the store is a fake.
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import _engine_path  # noqa: E402,F401
from shiftlens.engine import pipeline  # noqa: E402


class IncidentPersist(unittest.TestCase):
    def setUp(self):
        self.saved = []
        opened = datetime.now(timezone.utc) - timedelta(minutes=10)
        self.inc = {"id": 6, "status": "open", "severity": 2, "opened_at": opened, "last_signal_at": opened,
                    "closed_at": None, "flapping": False, "reopen_count": 0, "signal_count": 1,
                    "reasons": ["answers drifting from normal"], "slack_messages": 1}
        test = self

        class Store:
            def current_incident(self, cid, flap_hours=2): return dict(test.inc)
            def window_counts(self, cid): return {"answers": 12, "flagged": 1, "nonanswers": 0,
                                                  "hard_failures": 0, "usual_flag_rate": 0.02}
            def save_incident(self, cid, inc): return (test.saved.append(dict(inc)), inc["id"])[1]
        self.store = Store()

    def test_signal_on_open_incident_is_saved(self):
        msgs, inc = pipeline.incident_step(self.store, 12, {"version_regression"}, True, log=lambda s: None)
        self.assertEqual(msgs, [])                              # no new Slack message
        self.assertEqual(len(self.saved), 1, "the signal was not stored")
        s = self.saved[0]
        self.assertEqual(s["signal_count"], 2)
        self.assertGreater(s["last_signal_at"], self.inc["last_signal_at"])
        self.assertEqual(len(s["reasons"]), 2)                  # version regression reason merged in

    def test_alert_score_text_unchanged(self):
        """Found by the golden replay (phase 28): the anomaly alert keeps "Score: n/a"."""
        self.assertEqual(pipeline.fmt_score(None), "n/a")
        self.assertEqual(pipeline.fmt_score(7.25), 7.25)

    def test_reopen_worse_sends_one_escalated_message(self):
        """Server path (same function the server calls with its Postgres store): an incident resolved
        10 min ago at SEV2, with 'opened' and 'resolved' sent, reopens on 5 failed calls at SEV1:
        one 'escalated' message (owner's rule, 28 Dec 2026)."""
        now = datetime.now(timezone.utc)
        self.inc.update(status="resolved", closed_at=now - timedelta(minutes=10), slack_messages=2)
        self.store.window_counts = lambda cid: {"answers": 6, "flagged": 0, "nonanswers": 0, "hard_failures": 5,
                                                "usual_flag_rate": 0.02}
        msgs, inc = pipeline.incident_step(self.store, 12, set(), True, now=now, log=lambda s: None)
        self.assertEqual(msgs, ["escalate"])
        self.assertEqual((inc["status"], inc["severity"], inc["slack_messages"], inc["flapping"]), ("open", 1, 3, True))
        msgs, inc = pipeline.incident_step(self.store, 12, set(), False, now=now, log=lambda s: None)
        self.assertEqual(msgs, [])

    def test_reopen_same_severity_stays_quiet(self):
        now = datetime.now(timezone.utc)
        self.inc.update(status="resolved", closed_at=now - timedelta(minutes=10), slack_messages=2)
        msgs, inc = pipeline.incident_step(self.store, 12, {"drift"}, True, now=now, log=lambda s: None)
        self.assertEqual(msgs, [])
        self.assertEqual((inc["status"], inc["severity"]), ("open", 2))

    def test_no_signal_no_write(self):
        pipeline.incident_step(self.store, 12, set(), False, log=lambda s: None)
        self.assertEqual(self.saved, [])


if __name__ == "__main__":
    unittest.main()
