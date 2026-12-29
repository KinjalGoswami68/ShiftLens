"""Phase 33 L3c: the `shiftlens` command (sdk/shiftlens/cli.py) and the serverless guard.
Plain output, local times, and a next step whenever something is missing."""
import contextlib
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "tests"))
from test_local_alerts import Receiver, Sent, open_incident  # noqa: E402
from test_local_mode import Clock, Home, fake_embed  # noqa: E402


class Cli(Home):
    def setUp(self):
        super().setUp()
        from shiftlens import cli
        self.cli = cli

    def run_cli(self, *argv):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            code = self.cli.main(list(argv))
        return code, o.getvalue() + e.getvalue()

    def bot(self, deliver=True):
        clock = Clock()
        L = open_incident(self.local, clock, Sent(where="slack"))
        if deliver:
            clock.t += timedelta(seconds=61)
            L.deliver()
        L.release(); L.store.close()
        return L

    def test_no_bots_says_what_to_do(self):
        code, text = self.run_cli("incidents")
        self.assertEqual(code, 1)
        self.assertIn('shiftlens.auto(mode="local")', text)

    def test_incidents_list_and_one_incident(self):
        self.bot()
        code, text = self.run_cli("incidents")
        self.assertEqual(code, 0, text)
        self.assertIn("#1", text); self.assertIn("OPEN", text)
        self.assertIn("Details: shiftlens incident 1", text)
        code, text = self.run_cli("incident", "1")
        self.assertEqual(code, 0, text)
        for part in ("Incident #1: bot", "What ShiftLens saw:", "Note (written by rules on this computer",
                     "Rules-only report (local mode)", "opened: sent to Slack"):
            self.assertIn(part, text)
        self.assertNotIn("UTC", text)                 # times in this computer's time zone
        self.assertNotIn("*", text)                   # no Slack formatting
        code, text = self.run_cli("incident", "9")
        self.assertEqual(code, 1)
        self.assertIn("See the list: shiftlens incidents", text)

    def test_worse_reopen_then_quiet_shows_resolved_and_why_no_message(self):
        """A worse reopen can use the last of the 3 messages (owner's decision, 28 Dec 2026): when the
        incident then goes quiet, the terminal still shows it resolved, and says why no 'resolved'
        message went out."""
        clock, send = Clock(), Sent(where="slack")
        L = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *a: None, send=send)
        L.try_lock()
        for i in range(80):
            L.put({"prompt": "Where is my order?", "response": f"It ships soon, order {i}.", "request_id": f"n{i}"})
            L.process_pending(); clock.t += timedelta(minutes=3)
        with L.store.transaction():
            L.store.save_incident(L.bot_id, {
                "id": None, "status": "resolved", "severity": 2, "opened_at": clock.t - timedelta(minutes=50),
                "last_signal_at": clock.t - timedelta(minutes=40), "closed_at": clock.t - timedelta(minutes=10),
                "flapping": False, "reopen_count": 0, "signal_count": 3, "reasons": ["answers drifting from normal"],
                "slack_messages": 2})
        for i in range(6):
            L.put({"prompt": "Where is my order?", "response": "", "status": "error", "request_id": f"e{i}"})
            L.process_pending(); clock.t += timedelta(seconds=20)
        L.deliver()
        clock.t += timedelta(minutes=31)
        self.assertEqual(L.sweep(), 1)
        L.deliver()
        self.assertEqual([t for t, e in send.calls if "resolved:" in t], [])      # the cap: no 'resolved' message
        L.release(); L.store.close()
        code, text = self.run_cli("incidents")
        self.assertEqual(code, 0, text)
        self.assertIn("resolved", text.splitlines()[2])
        self.assertNotIn("OPEN", text)
        code, text = self.run_cli("incident", "1")
        self.assertEqual(code, 0, text)
        for part in ("Status: resolved, severity high (SEV1)", "It was resolved and opened again 1 time.",
                     "escalated: sent to Slack",
                     "resolved: not sent, because an incident sends at most 3 messages and this one had used them all."):
            self.assertIn(part, text)

    def test_note_not_written_yet_says_how_to_get_it(self):
        self.bot(deliver=False)
        code, text = self.run_cli("incident", "1")
        self.assertIn("Note: not written yet", text)
        self.assertIn('shiftlens local run "bot"', text)

    def test_two_bots_need_a_name(self):
        self.bot()
        self.local.Local("other bot", embed=lambda t: None, log=lambda *a: None).store.close()
        code, text = self.run_cli("incidents")
        self.assertEqual(code, 1)
        self.assertIn('"bot"', text); self.assertIn('"other bot"', text)
        code, text = self.run_cli("incidents", "nobody")
        self.assertEqual(code, 1)
        self.assertIn('There is no local bot called "nobody"', text)
        code, text = self.run_cli("incidents", "bot")
        self.assertEqual(code, 0, text)

    def test_status_lists_next_steps(self):
        self.bot()
        with mock.patch.object(self.cli, "model_ready", return_value=False):
            code, text = self.run_cli("local", "status")
        self.assertEqual(code, 0, text)
        self.assertIn("Download the model: shiftlens local setup", text)
        self.assertIn("See the open incident: shiftlens incident 1", text)
        self.assertIn('shiftlens local alerts "bot" slack', text)

    def test_setup_without_the_extra_packages(self):
        with mock.patch("importlib.util.find_spec", return_value=None):
            code, text = self.run_cli("local", "setup")
        self.assertEqual(code, 1)
        self.assertIn('pip install "shiftlens[local]"', text)
        self.assertIn("Then run: shiftlens local setup", text)

    def test_alerts_to_a_local_webhook_then_off(self):
        self.bot()
        rx = Receiver(status=200)
        try:
            code, text = self.run_cli("local", "alerts", "webhook", rx.url)
            self.assertEqual(code, 0, text)
            self.assertIn("Your signing secret (shown only now", text)
            self.assertNotIn(rx.url, text)                         # the address itself is never printed
            code, text = self.run_cli("local", "alerts")
            self.assertIn("your webhook (address ending ...hook)", text)
            code, text = self.run_cli("local", "alerts", "bot", "off")
            self.assertIn("printed in your app's error output again", text)
        finally:
            rx.close()

    def test_alerts_refused_url_is_not_saved(self):
        self.bot()
        code, text = self.run_cli("local", "alerts", "webhook", "http://192.168.1.5/hook")
        self.assertEqual(code, 1)
        self.assertIn("plain http is allowed only to this machine", text)
        self.assertIn("run the command again", text)
        self.assertFalse((Path(self.home) / "config.json").exists())

    def test_run_sends_waiting_messages_then_stops_at_the_missing_model(self):
        from shiftlens.engine import embed_local
        L = self.bot(deliver=False)
        L2 = self.local.Local("bot", embed=lambda t: None, log=lambda *a: None)
        L2.put({"prompt": "Where is my order?", "response": "Tomorrow.", "request_id": "w1"})
        L2.store.close()
        # the note is due: make it 2 minutes old
        import sqlite3
        c = sqlite3.connect(str(L.path)); c.execute("UPDATE outbox SET due_at = ?", (
            (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00"),)); c.commit(); c.close()

        class NoModel:
            def __call__(self, texts):
                raise embed_local.ModelMissing("the embedding model is not on this machine yet")
        with mock.patch.object(embed_local, "Embedder", NoModel):
            code, text = self.run_cli("local", "run", "--wait", "5")
        self.assertEqual(code, 1, text)
        self.assertIn("Run: shiftlens local setup", text)
        code, text = self.run_cli("incident", "1")
        self.assertIn("opened: sent to your app's error output", text)

    def test_run_while_the_app_runs(self):
        self.bot()
        app = self.local.Local("bot", embed=lambda t: None, log=lambda *a: None)
        app.try_lock()
        code, text = self.run_cli("local", "run")
        app.release(); app.store.close()
        self.assertEqual(code, 0)
        self.assertIn("Your app is running ShiftLens", text)

    def test_times_and_plain_text(self):
        ref = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)
        out = self.cli.local_times("Incident start 08:30 UTC; past 2026-12-20 10:00 UTC", ref)
        self.assertNotIn("UTC", out)
        self.assertIn(datetime(2026, 12, 28, 8, 30, tzinfo=timezone.utc).astimezone().strftime("%H:%M"), out)
        self.assertEqual(self.cli.plain("*Likely cause:* x _(e1, s2)_ `id`"), "Likely cause: x id")
        self.assertEqual(self.cli.n_of(1, "answer"), "1 answer"); self.assertEqual(self.cli.n_of(2, "answer"), "2 answers")

    def test_help(self):
        code, text = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("incidents", text)


class WithoutTheLocalPackages(Home):
    def test_commands_work_without_numpy(self):
        """Installed without [local]: status and incidents still answer, and say what to install."""
        import subprocess
        self.local.Local("plain bot", embed=lambda t: None, log=lambda *a: None).put(
            {"prompt": "q?", "response": "a.", "request_id": "x"})
        code = ("import sys, builtins; real = builtins.__import__\n"
                "def block(n, *a, **k):\n"
                "    if n.split('.')[0] in ('numpy', 'fastembed', 'onnxruntime'): raise ImportError(n + ' blocked')\n"
                "    return real(n, *a, **k)\n"
                "builtins.__import__ = block\n"
                "import importlib.util; importlib.util.find_spec = lambda n, *a: None\n"
                f"sys.path.insert(0, {str(ROOT / 'sdk')!r})\n"
                "from shiftlens.cli import main\n"
                "print('EXIT', main(sys.argv[1:]))\n")
        env = dict(os.environ, SHIFTLENS_HOME=self.home)
        for argv, want in ((["local", "status"], 'pip install "shiftlens[local]"'),
                           (["incidents"], "still learning what normal looks like: 0 answers so far"),
                           (["local", "run"], 'pip install "shiftlens[local]"'),
                           (["local", "setup"], 'pip install "shiftlens[local]"')):
            r = subprocess.run([sys.executable, "-c", code, *argv], env=env, capture_output=True, text=True, timeout=60)
            self.assertNotIn("Traceback", r.stderr, (argv, r.stderr))
            self.assertIn(want, r.stdout + r.stderr, argv)


class ServerlessGuard(Home):
    def test_local_mode_refuses_to_start_on_aws_lambda(self):
        import importlib
        import shiftlens
        sl = importlib.reload(shiftlens)
        e = io.StringIO()
        with mock.patch.dict(os.environ, {"AWS_LAMBDA_FUNCTION_NAME": "fn"}), contextlib.redirect_stderr(e):
            sl.init(mode="local", name="lambda bot")
        self.assertIsNone(sl._state["local"])
        self.assertIn("local mode does not work on AWS Lambda", e.getvalue())
        self.assertIn("Use hosted mode there", e.getvalue())
        self.assertFalse((Path(self.home) / "lambda-bot.sqlite").exists())

    def test_override(self):
        import importlib
        import shiftlens
        sl = importlib.reload(shiftlens)
        with mock.patch.dict(os.environ, {"AWS_LAMBDA_FUNCTION_NAME": "fn", "SHIFTLENS_LOCAL_ANYWAY": "1"}):
            self.assertIsNone(sl._local_blocked())


if __name__ == "__main__":
    unittest.main()
