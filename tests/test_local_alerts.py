"""Phase 33 L3b: local mode alerts (sdk/shiftlens/local.py outbox, sdk/shiftlens/local_alerts.py).
- the 'opened' message waits 60 s and carries the rules-only note, as on the server;
- a program that exits first loses nothing: the next start sends it, marked late;
- failed sends are retried, and after giving up the message is printed, never dropped silently;
- quiet incidents are closed;
- the local webhook rules (https anywhere, http only to this machine) and a signed delivery to a
  receiver on 127.0.0.1; the server's guard (safe_webhook) still refuses both."""
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import threading
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
from test_local_mode import Clock, Home, fake_embed  # noqa: E402


class Sent:
    def __init__(self, ok=True, reason="ok", where="test"):
        self.calls, self.ok, self.reason, self.where = [], ok, reason, where

    def __call__(self, text, event):
        self.calls.append((text, event))
        return self.ok, self.reason, self.where


def open_incident(local_mod, clock, send, log=None):
    """A bot with a ready baseline, then failed calls until an incident opens. Returns the Local."""
    L = local_mod.Local("bot", embed=fake_embed, clock=clock, log=log or (lambda *a: None), send=send)
    L.try_lock()
    for i in range(80):
        L.put({"prompt": "Where is my order?", "response": f"It ships soon, order {i}.", "request_id": f"n{i}"})
        L.process_pending(); clock.t += timedelta(minutes=3)
    assert L.store.get_learning(L.bot_id)["state"] == "ready"
    for i in range(10):
        L.put({"prompt": "Where is my order?", "response": "", "status": "error", "request_id": f"e{i}"})
        L.process_pending()
        if L.store.conn.execute("SELECT count(*) FROM outbox WHERE action = 'open'").fetchone()[0]:
            return L
        clock.t += timedelta(seconds=20)
    raise AssertionError("no incident opened")


class Outbox(Home):
    def test_opened_waits_60_s_then_carries_the_note(self):
        clock, send = Clock(), Sent()
        L = open_incident(self.local, clock, send)
        inv, due = L.store.conn.execute("SELECT investigate, due_at FROM outbox WHERE action = 'open'").fetchone()
        self.assertEqual(inv, 1)
        L.deliver()
        self.assertFalse([t for t, e in send.calls if "opened" in t])      # not before the 60 s
        clock.t += timedelta(seconds=self.local.INVESTIGATION_SETTLE_S + 1)
        L.deliver()
        opened = [(t, e) for t, e in send.calls if "opened" in t]
        self.assertEqual(len(opened), 1)
        text, event = opened[0]
        self.assertIn("*Incident #1 opened", text)
        self.assertIn("*Investigation #1: bot*", text)
        self.assertIn("Rules-only report (local mode)", text)
        self.assertNotIn("Sent late", text)
        self.assertEqual(event["type"], "incident.opened")
        self.assertEqual(event["note"]["written_by"], "rules")
        self.assertIsNone(event["incident"]["url"])                 # no hosted page in local mode
        self.assertEqual(L.waiting(), (0, 0))
        L.deliver()
        self.assertEqual(len([t for t, e in send.calls if "opened" in t]), 1)   # sent once

    def test_exit_before_the_note_next_start_sends_it_late(self):
        clock, send, logs = Clock(), Sent(), []
        L = open_incident(self.local, clock, send, log=logs.append)
        L.stop()
        self.assertTrue(any("not sent yet" in m and "next time this bot runs" in m for m in logs), logs)
        L.store.close()
        clock.t += timedelta(minutes=30)
        send2 = Sent()
        L2 = self.local.Local("bot", embed=fake_embed, clock=clock, log=lambda *a: None, send=send2)
        self.assertTrue(L2.try_lock())
        L2.deliver()
        opened = [t for t, e in send2.calls if "opened" in t]
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].startswith("_Sent late: this was due at "), opened[0][:120])
        self.assertIn("ShiftLens was not running then", opened[0])
        self.assertIn("*Investigation #1: bot*", opened[0])
        self.assertEqual(L2.waiting(), (0, 0))

    def test_next_start_sends_waiting_messages_even_without_the_model(self):
        """The runner sends what is waiting before it checks answers, so a run where the model is
        missing (or that ends after a few seconds) still sends the note."""
        import time
        from shiftlens.engine.embed_local import ModelMissing
        clock, send = Clock(), Sent()
        L = open_incident(self.local, clock, send)
        L.stop(); L.store.close()
        clock.t += timedelta(minutes=5)

        def no_model(texts):
            raise ModelMissing("the embedding model is not on this machine yet")
        send2 = Sent()
        L2 = self.local.Local("bot", embed=no_model, clock=clock, log=lambda *a: None, send=send2)
        L2.put({"prompt": "Where is my order?", "response": "Tomorrow.", "request_id": "late1"})
        L2.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not any("opened" in t for t, e in send2.calls):
            time.sleep(0.05)
        L2.stop()
        self.assertTrue(any("*Investigation #1: bot*" in t for t, e in send2.calls))
        self.assertEqual(L2.waiting()[0], 1)                 # the new answer waits for the model

    def test_failed_sends_are_retried_then_printed_never_dropped(self):
        clock, logs = Clock(), []
        send = Sent(ok=False, reason="answered HTTP 500", where="webhook")
        L = open_incident(self.local, clock, send, log=logs.append)
        clock.t += timedelta(seconds=61)
        L.deliver()
        n = len(send.calls)
        self.assertGreaterEqual(n, 1)
        L.deliver()
        self.assertEqual(len(send.calls), n)                      # waits before the next try
        clock.t += timedelta(seconds=31)
        L.deliver()
        self.assertGreater(len(send.calls), n)
        for _ in range(40):
            clock.t += timedelta(hours=1)
            L.deliver()
        given_up = L.store.conn.execute("SELECT count(*) FROM outbox WHERE given_up_at IS NOT NULL").fetchone()[0]
        self.assertGreaterEqual(given_up, 1)
        tries = L.store.conn.execute("SELECT min(attempts) FROM outbox WHERE given_up_at IS NOT NULL").fetchone()[0]
        self.assertGreaterEqual(tries, self.local.GIVE_UP_TRIES)
        printed = [m for m in logs if "could not send this message to webhook" in m]
        self.assertTrue(printed)
        self.assertIn("*Incident #1 opened", "\n".join(printed))      # the message itself is printed

    def test_quiet_incident_is_closed_and_the_resolved_message_sent(self):
        from shiftlens.engine import incidents
        clock, send = Clock(), Sent()
        L = open_incident(self.local, clock, send)
        clock.t += timedelta(minutes=incidents.QUIET_MINUTES + 1)
        self.assertEqual(L.sweep(), 1)
        L.deliver()
        self.assertTrue(any("*Incident #1 resolved: bot*" in t for t, e in send.calls))
        self.assertEqual(L.store.open_incidents(L.bot_id), [])

    def test_reopen_worse_sends_one_escalated_message(self):
        """Local path end to end (bot file, outbox, sender): resolved at SEV2 with 2 messages sent,
        then failed calls within 2 hours: one 'escalated' message (owner's rule, 28 Dec 2026)."""
        from shiftlens.engine import incidents
        clock, send = Clock(), Sent()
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
        escalated = [t for t, e in send.calls if "escalated to SEV1" in t]
        self.assertEqual(len(escalated), 1, [t[:60] for t, e in send.calls])
        self.assertIn("It had been resolved and opened again.", escalated[0])
        inc = L.store.current_incident(L.bot_id)
        self.assertEqual((inc["severity"], inc["slack_messages"], inc["reopen_count"]), (1, incidents.MAX_SLACK, 1))

    def test_without_a_destination_the_message_is_printed(self):
        clock, logs = Clock(), []
        L = open_incident(self.local, clock, None, log=logs.append)
        clock.t += timedelta(seconds=61)
        L.deliver()
        self.assertTrue(any("*Incident #1 opened" in m for m in logs))
        self.assertEqual(L.store.conn.execute("SELECT sent_to FROM outbox WHERE action = 'open'").fetchone()[0], "stderr")


class Receiver:
    """A webhook receiver on 127.0.0.1 that records requests and answers `status`."""
    def __init__(self, status=200):
        got, self.got = [], None
        owner = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                got.append((self.path, dict(self.headers), body))
                self.send_response(owner.status); self.end_headers()

            def log_message(self, *a):
                pass
        self.status, self.got = status, got
        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown(); self.server.server_close()


class LocalWebhook(Home):
    def setUp(self):
        super().setUp()
        from shiftlens import local_alerts
        self.la = local_alerts

    def test_url_rules(self):
        ok = ["https://alerts.example.com/hook", "https://192.168.1.20:8443/hook", "https://localhost:9000/x",
              "https://my-box.lan/hook", "http://localhost:8080/hook", "http://127.0.0.1:5000/a?b=1",
              "http://[::1]:7000/hook", "http://127.0.0.2/hook"]
        refused = ["http://192.168.1.20/hook", "http://alerts.example.com/hook", "http://10.0.0.5:8080/x",
                   "http://my-box.local/hook", "ftp://localhost/x", "https://user:pw@example.com/x",
                   "https://example.com/" + "a" * 500, "https://exa mple.com/x", "http:///x", "localhost:8080"]
        for u in ok:
            self.la.check_url("webhook", u)
        for u in refused:
            with self.assertRaises(self.la.Refused, msg=u):
                self.la.check_url("webhook", u)
        with self.assertRaises(self.la.Refused):
            self.la.check_url("slack", "http://localhost:8080/hook")           # Slack: real Slack URLs only
        self.la.check_url("slack", "https://hooks.slack.com/services/T0/B0/abc123")
        self.la.check_url("discord", "https://discord.com/api/webhooks/123456/" + "a" * 30)

    def test_discord_text_keeps_words_with_underscores_asterisks_and_backticks(self):
        """Phase 38: local mode sends Discord the same converted text as the server."""
        from shiftlens.engine import notes
        from discord_view import shown, shown_slack
        report = {"confidence": 0.94, "cause": "prompt_change", "headline": "The answers changed.",
                  "claims": [{"text": "prompt_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it "
                                      "were flagged, 20 of 21 flagged answers overall", "evidence_ids": ["V1"]},
                             {"text": "an answer said **Winter Sale** and 2*3*4, model_version gpt_4o", "evidence_ids": ["C1"]}],
                  "example_ids": ["req_77_a"], "suggested_check": "Send prompt_version with every request."}
        pack = {"trigger": "flagged answers", "incident_start": "10:26 UTC", "counts": {"flagged": 21, "incident_rows": 30}}
        text = notes.slack_text("Bot*Pro my_bot `beta", 1, report, "rules", pack)
        sent = []
        orig = self.la._post
        self.la._post = lambda parts, body, headers: sent.append((parts, json.loads(body))) or (200, "ok")
        try:
            self.la.post("discord", "https://discord.com/api/webhooks/123456/" + "a" * 30, text)
            self.la.post("slack", "https://hooks.slack.com/services/T0/B0/abc123", text)
        finally:
            self.la._post = orig
        content = sent[0][1]["content"]
        self.assertIn("**Investigation #1: Bot\\*Pro my\\_bot \\`beta**", content)
        self.assertIn("- prompt\\_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it were "
                      "flagged, 20 of 21 flagged answers overall _(V1)_", content)
        self.assertIn("\\*\\*Winter Sale\\*\\* and 2\\*3\\*4, model\\_version gpt\\_4o _(C1)_", content)
        self.assertIn("**Example requests:** `req_77_a`", content)
        self.assertEqual(shown(content), shown_slack(text))
        self.assertEqual(sent[1][1]["text"], text)                       # Slack gets the text word for word

    def test_server_guard_unchanged(self):
        import safe_webhook
        for u in ("http://localhost:8080/hook", "https://localhost/hook", "https://192.168.1.20/hook",
                  "https://127.0.0.1/hook", "https://example.com:8443/hook"):
            with self.assertRaises(safe_webhook.Refused, msg=u):
                safe_webhook.check_url(u)

    def test_connect_with_a_test_message_then_signed_incident_alerts(self):
        rx = Receiver(status=401)            # checks signatures, cannot know the new secret yet
        try:
            out = self.la.configure("bot", "bot", "webhook", rx.url)
            self.assertTrue(out["signing_secret"].startswith("whsec_"))
            self.assertEqual(json.loads(rx.got[0][2])["type"], "connected")
            cfg_file = Path(self.home) / "config.json"
            self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["alerts"]["bot"]["url"], rx.url)
            if os.name == "posix":
                self.assertEqual(cfg_file.stat().st_mode & 0o777, 0o600)
            rx.status = 200
            clock = Clock()
            L = open_incident(self.local, clock, None)
            clock.t += timedelta(seconds=61)
            L.deliver()
            path, headers, body = rx.got[-1]
            payload = json.loads(body)
            self.assertEqual(payload["type"], "incident.opened")
            self.assertEqual(payload["bot"], {"id": None, "name": "bot"})
            self.assertIn("Rules-only report (local mode)", payload["text"])
            mac = hmac.new(out["signing_secret"].encode(), f"{headers['X-ShiftLens-Timestamp']}.".encode() + body,
                           hashlib.sha256).hexdigest()
            self.assertEqual(headers["X-ShiftLens-Signature"], f"v1={mac}")
            self.assertEqual(L.store.conn.execute("SELECT sent_to FROM outbox WHERE action = 'open'").fetchone()[0],
                             "webhook")
        finally:
            rx.close()

    def test_shares_config_json_with_the_hosted_key(self):
        """Hosted mode keeps its key in the same config.json: neither side removes the other's part."""
        import importlib
        import shiftlens
        sl = importlib.reload(shiftlens)
        self.assertTrue(sl._save_key("https://api.example", "sk_test", "hosted bot"))
        rx = Receiver(status=200)
        try:
            self.la.configure("bot", "bot", "webhook", rx.url)
        finally:
            rx.close()
        self.assertEqual(sl._saved_key("https://api.example"), "sk_test")
        sl._save_key("https://api.example", "sk_test2", "hosted bot")
        self.assertEqual(self.la.destination("bot")["url"], rx.url)

    def test_a_receiver_that_fails_the_test_is_not_saved(self):
        rx = Receiver(status=500)
        try:
            with self.assertRaises(self.la.Refused) as e:
                self.la.configure("bot", "bot", "webhook", rx.url)
            self.assertIn("HTTP 500", str(e.exception))
            self.assertNotIn(rx.url, str(e.exception))
            self.assertFalse((Path(self.home) / "config.json").exists())
        finally:
            rx.close()


class ShortLivedProgram(Home):
    def test_answers_written_before_exit_are_kept_and_reported(self):
        """A script that tracks an answer and exits at once: the answer is in the file, and the exit
        line says it waits for the next start (here the model is missing, so it stays queued)."""
        code = ("import shiftlens\n"
                "shiftlens.init(mode='local', name='short bot')\n"
                "shiftlens.track('Where is my order?', 'It ships tomorrow.', request_id='s1')\n")
        env = dict(os.environ, SHIFTLENS_HOME=self.home, PYTHONPATH=str(ROOT / "sdk"), HF_HOME=self.home,
                   FASTEMBED_CACHE_PATH=str(Path(self.home) / "no-model"))
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("next time this bot runs", r.stderr)
        c = sqlite3.connect(str(Path(self.home) / "short-bot.sqlite"))
        rows = c.execute("SELECT payload, done_at FROM inbox").fetchall()
        c.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0][0])["request_id"], "s1")


if __name__ == "__main__":
    unittest.main()
