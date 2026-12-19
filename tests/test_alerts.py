"""Phase 24 alert destinations: Discord formatting and sending, URL checks, POST /bot/alerts,
"Send test alert", routing of incidents and digests, and the 3-message cap on every destination.
Fakes for the database and the network: nothing here sends a real message."""
import contextlib
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import alerts  # noqa: E402
import incidents  # noqa: E402
import main  # noqa: E402

DISCORD = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz_0123456789-abcd"
SLACK = "https://hooks.slack.com/services/T0AAA/B0BBB/abcdEFGH1234wxyz"


class DiscordUrls(unittest.TestCase):
    def test_accepts_discord_webhooks(self):
        for host in ("discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"):
            self.assertTrue(alerts.valid_url("discord", DISCORD.replace("discord.com", host, 1)), host)

    def test_rejects_everything_else(self):
        bad = [
            DISCORD.replace("https://", "http://"),                          # not https
            DISCORD.replace("discord.com", "discord.com.evil.example"),      # look-alike host
            DISCORD.replace("discord.com", "evil.example/discord.com"),
            "https://user:pw@discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz",
            DISCORD + "?thread_id=1",                                         # extra query
            DISCORD + "/slack",                                               # other endpoint
            "https://discord.com/api/webhooks/123/short",
            "https://discord.com/api/v10/channels/1/messages",
            SLACK, "", None,
        ]
        for url in bad:
            self.assertFalse(alerts.valid_url("discord", url), url)
        self.assertFalse(alerts.valid_url("slack", DISCORD))
        self.assertFalse(alerts.valid_url("webhook", DISCORD))               # not a destination yet


class DiscordText(unittest.TestCase):
    def test_slack_bold_becomes_discord_bold(self):
        t = alerts.to_discord("*Incident #9 opened (SEV2): Volt*\n*Likely cause:* prompt change  |  *confidence:* 0.90")
        self.assertEqual(t, "**Incident #9 opened (SEV2): Volt**\n**Likely cause:** prompt change  |  **confidence:** 0.90")

    def test_leaves_other_text_alone(self):
        for s in ("answer had **Winter Sale** in it", "2*3*4 = 24", "`volt-v2-000`", "_No investigation note._"):
            self.assertEqual(alerts.to_discord(s), s)

    def test_cut_to_discord_limit(self):
        t = alerts.to_discord("x" * 5000)
        self.assertLessEqual(len(t), alerts.DISCORD_MAX)
        self.assertTrue(t.endswith("(full text on the incident page)"))


class DiscordSend(unittest.TestCase):
    def test_request_shape(self):
        calls = []
        ok = mock.Mock(status_code=204)
        with mock.patch.object(alerts.requests, "post", lambda url, **kw: calls.append((url, kw)) or ok):
            self.assertTrue(alerts.send_discord_text("@everyone *hi*", DISCORD))
        url, kw = calls[0]
        self.assertEqual(url, DISCORD)
        self.assertEqual(kw["json"]["allowed_mentions"], {"parse": []})     # nobody is pinged
        self.assertEqual(kw["json"]["content"], "@everyone **hi**")
        self.assertFalse(kw["allow_redirects"])
        self.assertLessEqual(kw["timeout"], 10)
        self.assertEqual(kw["params"], {"wait": "true"})

    def test_failures_never_print_the_url(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch.object(alerts.requests, "post", side_effect=requests.exceptions.ConnectionError(DISCORD)):
                self.assertFalse(alerts.send_discord_text("x", DISCORD))
            with mock.patch.object(alerts.requests, "post", return_value=mock.Mock(status_code=302, text=DISCORD)):
                self.assertFalse(alerts.send_discord_text("x", DISCORD))     # a redirect is a failure
            with mock.patch.object(alerts.requests, "post", return_value=mock.Mock(status_code=404, text=DISCORD)):
                self.assertFalse(alerts.send_discord_text("x", DISCORD))
        self.assertNotIn("discord.com/api", out.getvalue())
        self.assertNotIn("AbCdEf", out.getvalue())

    def test_dispatch(self):
        with mock.patch.object(alerts, "send_discord_text", return_value=True) as d, \
             mock.patch.object(alerts, "send_slack_text", return_value=True) as s:
            self.assertTrue(alerts.send("discord", DISCORD, "t")); d.assert_called_once_with("t", DISCORD)
            self.assertTrue(alerts.send("slack", SLACK, "t")); s.assert_called_once_with("t", webhook=SLACK)
            self.assertFalse(alerts.send(None, None, "t"))
            self.assertFalse(alerts.send("webhook", "https://example.com", "t"))


class FakeConn:
    def __enter__(self): return self
    def __exit__(self, *a): return False


class Endpoints(unittest.TestCase):
    """POST /bot/alerts and /bot/alerts/test with a bot key; the database is a dict."""

    def setUp(self):
        self.store, self.sent = {}, []
        self.patches = [
            mock.patch.object(main, "connection", lambda *a, **k: FakeConn()),
            mock.patch.object(main, "set_alert_destination",
                              lambda conn, cid, dest, url: self.store.__setitem__(cid, (dest, url) if dest else (None, None))),
            mock.patch.object(main, "get_alert_destination", lambda conn, cid: self.store.get(cid, (None, None))),
            mock.patch.object(main.alert_send, "send", lambda dest, url, text: self.sent.append((dest, url, text)) or True),
            mock.patch.object(main, "send_slack_text", lambda text, webhook=None: self.sent.append(("owner", webhook, text)) or True),
            mock.patch.object(main, "_authenticate", lambda key: {"id": 41, "company_name": "Acme bot"}),
            mock.patch.object(main, "OWNER_COMPANY_IDS", {12}),
            mock.patch.object(main, "_alert_tests", main.HourlyLimiter(10)),
            mock.patch.dict(os.environ, {"SHIFTLENS_DATA_KEY": "x" * 43}),
        ]
        for p in self.patches:
            p.start()
        main._webhooks.clear()
        self.c = TestClient(main.app)
        self.h = {"X-API-Key": "sk-x"}

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        main._webhooks.clear()

    def set(self, dest, url):
        return self.c.post("/bot/alerts", json={"destination": dest, "url": url}, headers=self.h)

    def test_connect_discord_sends_a_test_first_and_never_returns_the_url(self):
        r = self.set("discord", DISCORD)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"destination": "discord", "ends_with": "abcd"})
        self.assertNotIn("discord.com", r.text)
        self.assertEqual(self.sent[0][:2], ("discord", DISCORD))
        self.assertIn("connected for Acme bot", self.sent[0][2])
        self.assertEqual(self.store[41], ("discord", DISCORD))

    def test_health_shows_destination_and_last_4_only(self):
        self.set("discord", DISCORD)
        with mock.patch.object(main, "_bot_health_for", lambda c: {"state": "ready"}):
            r = self.c.get("/bot/health", headers=self.h)
        self.assertEqual(r.json()["alerts"]["destination"], "discord")
        self.assertEqual(r.json()["alerts"]["ends_with"], "abcd")
        self.assertEqual(r.json()["slack"], {"connected": False, "ends_with": None})
        self.assertNotIn("discord.com", r.text)

    def test_wrong_url_for_destination(self):
        for dest, url in (("discord", SLACK), ("slack", DISCORD), ("discord", "https://example.com/x"), ("discord", None)):
            self.assertEqual(self.set(dest, url).status_code, 400, (dest, url))
        self.assertEqual(self.store, {}); self.assertEqual(self.sent, [])

    def test_unknown_destination_rejected(self):
        self.assertEqual(self.set("webhook", "https://example.com/hook").status_code, 422)
        self.assertEqual(self.set("email", "a@b.c").status_code, 422)

    def test_test_message_must_arrive(self):
        with mock.patch.object(main.alert_send, "send", lambda *a: False):
            r = self.set("discord", DISCORD)
        self.assertEqual(r.status_code, 400); self.assertIn("Discord did not accept", r.text)
        self.assertEqual(self.store, {})

    def test_without_the_data_key_nothing_is_stored(self):
        os.environ.pop("SHIFTLENS_DATA_KEY")
        self.assertEqual(self.set("discord", DISCORD).status_code, 503)
        self.assertEqual(self.store, {}); self.assertEqual(self.sent, [])

    def test_remove(self):
        self.set("discord", DISCORD)
        r = self.set(None, None)
        self.assertEqual(r.json(), {"destination": None, "ends_with": None})
        self.assertEqual(self.store[41], (None, None))

    def test_send_test_alert(self):
        self.assertEqual(self.c.post("/bot/alerts/test", headers=self.h).status_code, 409)   # nothing set
        self.set("discord", DISCORD)
        self.sent.clear()
        r = self.c.post("/bot/alerts/test", headers=self.h)
        self.assertEqual(r.json(), {"sent": True, "destination": "discord"})
        self.assertEqual(self.sent[0][:2], ("discord", DISCORD)); self.assertIn("Test alert", self.sent[0][2])
        with mock.patch.object(main.alert_send, "send", lambda *a: False):
            self.assertEqual(self.c.post("/bot/alerts/test", headers=self.h).status_code, 502)

    def test_test_alerts_are_rate_limited(self):
        self.set("discord", DISCORD)
        codes = [self.c.post("/bot/alerts/test", headers=self.h).status_code for _ in range(11)]
        self.assertEqual(codes[:10], [200] * 10); self.assertEqual(codes[10], 429)

    def test_old_slack_route_still_works(self):
        with mock.patch.object(main, "set_slack_webhook",
                               lambda conn, cid, url: self.store.__setitem__(cid, ("slack", url) if url else (None, None))), \
             mock.patch.object(main.alert_send, "valid_url", alerts.valid_url):
            r = self.c.post("/bot/slack", json={"webhook": SLACK}, headers=self.h)
        self.assertEqual(r.json(), {"connected": True, "ends_with": "wxyz"})
        self.assertEqual(self.store[41], ("slack", SLACK))

    def test_routing(self):
        self.store[41] = ("discord", DISCORD)
        self.assertTrue(main._notify(41, "incident"))           # own destination: Discord
        self.assertTrue(main._notify_own(41, "weekly"))         # weekly report: own destination too
        self.assertTrue(main._notify(12, "owner bot"))          # owner's bots: owner's Slack fallback
        self.assertFalse(main._notify(77, "someone else"))      # no destination: dashboard only
        self.assertFalse(main._notify_own(12, "weekly"))        # the weekly report never uses the fallback
        self.assertEqual([x[0] for x in self.sent], ["discord", "discord", "owner"])

    def test_digest_and_review_use_the_same_notify(self):
        """digest.start and review.run get main._notify, so they follow the destination too."""
        import inspect
        src = inspect.getsource(main)
        self.assertIn("digest.start(_notify)", src)
        self.assertIn("args=(company_id, None, [r[0] for r in rows], _notify)", src)


class Cap(unittest.TestCase):
    def test_at_most_three_messages_per_incident(self):
        """The cap lives in the incident, not in a destination: open, escalate x2, flap, resolve."""
        now = datetime.now(timezone.utc)
        inc, sent = None, []
        for sev, minutes in ((3, 0), (2, 1), (1, 2), (1, 3)):
            inc, actions = incidents.step(inc, {"severity": sev, "reasons": ["r"]}, now + timedelta(minutes=minutes))
            for a in actions:
                if incidents.slack_allowed(inc, a):
                    inc["slack_messages"] += 1; sent.append(a)
        inc, actions = incidents.sweep(inc, now + timedelta(hours=3))
        for a in actions:
            if incidents.slack_allowed(inc, a):
                inc["slack_messages"] += 1; sent.append(a)
        self.assertEqual(sent, ["open", "escalate", "resolve"])
        self.assertLessEqual(inc["slack_messages"], incidents.MAX_SLACK)


if __name__ == "__main__":
    unittest.main()
