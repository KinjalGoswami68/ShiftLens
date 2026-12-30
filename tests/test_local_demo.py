"""Phase 33: `shiftlens local demo` (a throwaway bot that shows an alert in about a minute), the
"ready at the earliest" line in `shiftlens local status`, and setup keeping the model library's own
files inside the ShiftLens folder."""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "tests"))
import numpy as np  # noqa: E402
from test_local_alerts import Receiver  # noqa: E402
from test_local_mode import CENTER, Clock, Home  # noqa: E402

OTHER = np.random.default_rng(11).normal(size=384)


def style_embed(texts):
    """Deterministic vectors; the demo's salesy answers (they all carry NIMBUS20) sit elsewhere."""
    out = []
    for t in texts:
        rng = np.random.default_rng(int.from_bytes(hashlib.sha256(t.encode("utf-8")).digest()[:4], "big"))
        v = (OTHER if "NIMBUS20" in t else CENTER) + rng.normal(scale=0.05, size=384)
        out.append((v / np.linalg.norm(v)).astype(np.float32))
    return out


class Demo(Home):
    def setUp(self):
        super().setUp()
        from shiftlens import cli, demo
        from shiftlens.engine import learning
        self.cli, self.demo, self.learning = cli, demo, learning
        self.lines = []

    def run_demo(self, **kw):
        return self.demo.run(out=lambda text="": self.lines.append(text), embed=style_embed, **kw)

    def files(self):
        return sorted(p.name for p in Path(self.home).iterdir())

    def test_prints_the_alert_and_deletes_the_bot(self):
        hours_before = self.learning.MIN_HOURS
        self.assertEqual(self.run_demo(), 0)
        text = "\n".join(self.lines)
        self.assertIn("Demo from shiftlens local demo", text)
        self.assertIn("Incident #1 opened (SEV2): ShiftLens demo (throwaway)", text)
        self.assertIn("Likely cause: prompt change", text)
        self.assertIn("ShiftLens now knows what normal looks like", text)
        self.assertIn("Deleted the throwaway bot and its file.", text)
        self.assertNotIn("UTC", text)                       # times in this computer's time zone
        self.assertEqual([f for f in self.files() if "sqlite" in f], [])
        self.assertEqual(self.learning.MIN_HOURS, hours_before)     # the learning rule is not touched
        self.assertFalse((Path(self.home) / "config.json").exists())

    def test_a_real_bot_still_learns_with_the_real_rule_after_a_demo(self):
        """60 answers in one minute on a real bot stay 'learning'/'provisional' after a demo ran in
        the same process: the demo shortens nothing for real bots."""
        with mock.patch.object(self.learning, "MIN_HOURS", 2):      # the shipped default (tests use 1)
            self.run_demo()
            self.assertEqual(self.learning.MIN_HOURS, 2)
            clock = Clock()
            L = self.local.Local("real bot", embed=style_embed, clock=clock, log=lambda *a: None)
            L.try_lock()
            for i in range(60):
                L.put({"prompt": "When will my kettle arrive?", "response": f"In 3 to 5 days, order {i}.",
                       "request_id": f"r{i}"})
                L.process_pending()
                clock.t += timedelta(seconds=1)
            self.assertNotEqual(L.store.get_learning(L.bot_id)["state"], "ready")
            L.release(); L.store.close(); L.writer.close()

    def test_sends_to_the_connected_destination_marked_as_a_demo(self):
        from shiftlens import local_alerts
        rx = Receiver(status=200)
        try:
            local_alerts.configure("every local bot", "*", "webhook", rx.url)
            self.assertEqual(self.run_demo(), 0)
            bodies = [json.loads(b) for _, _, b in rx.got[1:]]          # [0] is the test message
        finally:
            rx.close()
        self.assertEqual(bodies[0]["type"], "incident.opened")
        self.assertTrue(all(b["demo"] is True for b in bodies))
        self.assertTrue(bodies[0]["text"].startswith("_Demo from `shiftlens local demo`"))
        self.assertIn("Sent: look in your webhook", "\n".join(self.lines))
        self.assertEqual([f for f in self.files() if "sqlite" in f], [])

    def test_print_only_ignores_the_destination(self):
        from shiftlens import local_alerts
        rx = Receiver(status=200)
        try:
            local_alerts.configure("every local bot", "*", "webhook", rx.url)
            self.assertEqual(self.run_demo(print_only=True), 0)
            self.assertEqual(len(rx.got), 1)                             # only the test message
        finally:
            rx.close()
        self.assertIn("Incident #1 opened", "\n".join(self.lines))

    def test_a_failed_send_is_reported_and_printed_nowhere_else(self):
        from shiftlens import local_alerts
        rx = Receiver(status=200)
        try:
            local_alerts.configure("every local bot", "*", "webhook", rx.url)
            rx.status = 500
            self.assertEqual(self.run_demo(), 1)
        finally:
            rx.close()
        self.assertIn("The alert could not be sent to your webhook", "\n".join(self.lines))
        self.assertEqual([f for f in self.files() if "sqlite" in f], [])

    def test_ctrl_c_still_deletes_the_bot(self):
        calls = []

        def embed(texts):
            calls.append(1)
            if len(calls) == 20:
                raise KeyboardInterrupt
            return style_embed(texts)
        with self.assertRaises(KeyboardInterrupt):
            self.demo.run(out=lambda text="": self.lines.append(text), embed=embed)
        self.assertIn("Deleted the throwaway bot and its file.", self.lines)
        self.assertEqual([f for f in self.files() if "sqlite" in f], [])

    def test_never_touches_a_real_bot_whose_file_name_matches(self):
        L = self.local.Local("ShiftLens demo throwaway", embed=style_embed, log=lambda *a: None)
        L.store.close(); L.writer.close()
        path = self.local.db_path(self.demo.NAME)
        self.assertTrue(path.exists())
        with self.assertRaises(self.demo.Refused) as e:
            self.run_demo()
        self.assertIn('belongs to your bot "ShiftLens demo throwaway"', str(e.exception))
        self.assertTrue(path.exists())

    def test_a_left_over_demo_file_is_replaced(self):
        L = self.local.Local(self.demo.NAME, embed=style_embed, log=lambda *a: None)
        L.store.close(); L.writer.close()
        self.assertEqual(self.run_demo(), 0)
        self.assertEqual([f for f in self.files() if "sqlite" in f], [])

    def test_cli_without_the_model_says_run_setup(self):
        o = io.StringIO()
        with mock.patch.object(self.cli, "model_ready", return_value=False), contextlib.redirect_stdout(o), \
                contextlib.redirect_stderr(o):
            code = self.cli.main(["local", "demo"])
        self.assertEqual(code, 1)
        self.assertIn("Run: shiftlens local setup", o.getvalue())


class ReadyLine(Home):
    def setUp(self):
        super().setUp()
        from shiftlens import cli
        from shiftlens.engine import learning
        self.cli, self.learning = cli, learning

    def t(self, h, m=0):
        return datetime(2026, 12, 30, h, m, tzinfo=timezone.utc)

    def test_earliest_ready(self):
        er = self.cli.earliest_ready
        # 12 answers, all in the 09:00 UTC hour, now 09:40: the next clock hour starts at 10:00
        self.assertEqual(er([self.t(9, i) for i in range(12)], 30, 2, self.t(9, 40)), (self.t(10), 18))
        # quiet since 07:xx: an answer now is already in a new hour
        self.assertEqual(er([self.t(7, i) for i in range(40)], 30, 2, self.t(9, 40)), (self.t(9, 40), 0))
        # three hours needed, one seen (this hour): 10:00 and 11:00 -> 11:00
        self.assertEqual(er([self.t(9, 1)], 30, 3, self.t(9, 40)), (self.t(11), 29))
        # hours met, answers not
        self.assertEqual(er([self.t(7, 1), self.t(8, 1)], 30, 2, self.t(9, 40)), (None, 28))
        # no answers at all: one hour now, the next at 10:00
        self.assertEqual(er([], 30, 2, self.t(9, 40)), (self.t(10), 30))

    def test_status_says_when_at_the_earliest(self):
        from test_local_mode import fake_embed
        now = datetime.now(timezone.utc).replace(minute=5, second=0, microsecond=0)
        clock = Clock(); clock.t = now
        L = self.local.Local("new bot", embed=fake_embed, clock=clock, log=lambda *a: None)
        L.try_lock()
        for i in range(12):
            L.put({"prompt": "Where is my order?", "response": f"It ships soon, order {i}.", "request_id": f"n{i}"})
            L.process_pending(); clock.t += timedelta(seconds=30)
        L.release(); L.store.close(); L.writer.close()
        with mock.patch.object(self.learning, "MIN_HOURS", 2):
            line = self.cli._ready_line(self.local.Local("new bot", embed=fake_embed, log=lambda *a: None), now=now)
        nxt = (now + timedelta(hours=1)).replace(minute=0)
        self.assertIn(f"Ready at the earliest: {self.cli.when(nxt, now)}, if answers keep arriving until then, "
                      "and after 18 more answers.", line)
        self.assertIn("at least 30 answers spread over at least 2 different clock hours (UTC)", line)
        o = io.StringIO()
        with mock.patch.object(self.learning, "MIN_HOURS", 2), contextlib.redirect_stdout(o):
            self.cli.main(["local", "status"])
        self.assertIn("Ready at the earliest:", o.getvalue())


class LibraryFiles(Home):
    def test_cli_keeps_the_model_library_files_in_the_shiftlens_folder(self):
        from shiftlens import cli
        with mock.patch.dict(os.environ, {"HF_HOME": "C:/elsewhere", "HF_XET_CACHE": "C:/x"}):
            cli.keep_library_files_inside()
            self.assertEqual(Path(os.environ["HF_HOME"]), Path(self.home) / "hf")
            self.assertFalse("HF_XET_CACHE" in os.environ, "HF_XET_CACHE is still set")

    def test_the_app_process_does_not_change_hf_home(self):
        import importlib
        import shiftlens
        sl = importlib.reload(shiftlens)
        e = io.StringIO()
        with mock.patch.dict(os.environ, {"HF_HOME": "C:/apps-own"}), contextlib.redirect_stderr(e):
            sl.init(mode="local", name="app bot")
            sl.track("q?", "a.")
            sl.flush(timeout=3)                 # no model in this test folder: the answer stays queued
            try:
                self.assertEqual(os.environ["HF_HOME"], "C:/apps-own")
            finally:
                sl._local_exit()


class ConnectedMessage(Home):
    def test_wording_for_every_bot_and_for_one_bot(self):
        from shiftlens import local_alerts
        rx = Receiver(status=200)
        try:
            local_alerts.configure("every local bot", "*", "webhook", rx.url)
            local_alerts.configure("Nimbus", "Nimbus", "webhook", rx.url)
            texts = [json.loads(b)["text"] for _, _, b in rx.got]
        finally:
            rx.close()
        self.assertIn("every local bot on this computer will be posted here", texts[0])
        self.assertNotIn("this bot", texts[0])
        self.assertIn("connected for Nimbus.* Incidents and investigation notes for this bot", texts[1])


if __name__ == "__main__":
    unittest.main()
