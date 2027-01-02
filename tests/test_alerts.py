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
from tests.discord_view import shown, shown_slack  # noqa: E402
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
        self.assertFalse(alerts.valid_url("teams", DISCORD))                 # not a destination


class DiscordText(unittest.TestCase):
    def test_slack_bold_becomes_discord_bold(self):
        t = alerts.to_discord("*Incident #9 opened (SEV2): Volt*\n*Likely cause:* prompt change  |  *confidence:* 0.90")
        self.assertEqual(t, "**Incident #9 opened (SEV2): Volt**\n**Likely cause:** prompt change  |  **confidence:** 0.90")

    def test_leaves_other_text_alone(self):
        for s in ("`volt-v2-000`", "_No investigation note._", "plain words, 0.94 (high)",
                  "_Demo from `shiftlens local demo`: a throwaway bot with made-up answers._",
                  "```\nraw_block *x* `y`\n```", "see https://shiftlens.pages.dev/#/incident_1?bot=my_bot now"):
            self.assertEqual(alerts.to_discord(s), s)

    # Phase 38: Discord pairs any two '_' (and '*', '`'); Slack does not count one inside a word.
    # Seen on Discord: "promptversion changed ... overall (V1)_". These lines are what Slack gets.
    def test_underscores_inside_words_next_to_an_italic_part(self):
        cases = {
            "- prompt_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it were flagged, "
            "20 of 21 flagged answers overall _(V1)_":
            "- prompt\\_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it were flagged, "
            "20 of 21 flagged answers overall _(V1)_",
            "- model_version changed to 'gpt_4o_mini' (before: base_v1) _(V2, P1)_":
            "- model\\_version changed to 'gpt\\_4o\\_mini' (before: base\\_v1) _(V2, P1)_",
            "- 3 of 4 flagged answers (req_77_a, volt_demo_12) came from my_support_bot _(C1)_":
            "- 3 of 4 flagged answers (req\\_77\\_a, volt\\_demo\\_12) came from my\\_support\\_bot _(C1)_",
            "_Trigger: quality_score dropped. Incident start 10:26 UTC; Written by rules._":
            "_Trigger: quality\\_score dropped. Incident start 10:26 UTC; Written by rules._",
            "*Incident #1 opened (SEV2): my_support_bot*\n_No investigation note: prompt_version unknown._":
            "**Incident #1 opened (SEV2): my\\_support\\_bot**\n_No investigation note: prompt\\_version unknown._",
            "*Example requests:* `volt_demo_12`, `req_a*b` _(V1)_":
            "**Example requests:** `volt_demo_12`, `req_a*b` _(V1)_",
        }
        for slack, discord in cases.items():
            self.assertEqual(alerts.to_discord(slack), discord)
            self.assertEqual(shown(discord), shown_slack(slack), slack)

    def test_the_view_reproduces_what_discord_showed(self):
        before_fix = ("- prompt_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it were flagged, "
                      "20 of 21 flagged answers overall _(V1)_")             # what Discord got before phase 38
        self.assertEqual(shown(before_fix),
                         "- promptversion changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it were flagged, "
                         "20 of 21 flagged answers overall (V1)_")

    def test_asterisks_and_backticks_in_bot_names_and_answers(self):
        cases = {
            "*Incident #1 opened (SEV2): Bot*Pro*": "**Incident #1 opened (SEV2): Bot\\*Pro**",
            "*Incident #1 opened (SEV2): Bob`s bot* _(V1)_": "**Incident #1 opened (SEV2): Bob\\`s bot** _(V1)_",
            "- answer had **Winter Sale** in it, 2*3*4 = 24 _(C1)_":
            "- answer had \\*\\*Winter Sale\\*\\* in it, 2\\*3\\*4 = 24 _(C1)_",
            "- answer: ~~old~~ price ||secret|| at C:\\new_dir _(C2)_":
            "- answer: \\~\\~old\\~\\~ price \\|\\|secret\\|\\| at C:\\\\new\\_dir _(C2)_",
        }
        for slack, discord in cases.items():
            self.assertEqual(alerts.to_discord(slack), discord)
            self.assertEqual(shown(discord), shown_slack(slack), slack)

    def test_note_sent_to_discord_keeps_its_words_and_slack_is_unchanged(self):
        import investigation
        report = {"confidence": 0.94, "cause": "prompt_change", "headline": "The answers changed after prompt_version v2.",
                  "claims": [{"text": "prompt_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it "
                                      "were flagged, 20 of 21 flagged answers overall", "evidence_ids": ["V1"]}],
                  "example_ids": ["volt_demo_12"], "suggested_check": "Compare prompt_version v1 and v2."}
        pack = {"trigger": "flagged answers", "incident_start": "10:26 UTC", "counts": {"flagged": 21, "incident_rows": 30}}
        text = investigation.slack_text("my_support_bot", 1, report, "rules", pack)
        self.assertIn("- prompt_version changed to 'v2'", text)          # Slack text: as before
        self.assertEqual(alerts.slack_body(text)["text"], text)
        calls = []
        with mock.patch.object(alerts.requests, "post",
                               lambda url, **kw: calls.append(kw) or mock.Mock(status_code=200)):
            self.assertTrue(alerts.send_discord_text(text, DISCORD))
        content = calls[0]["json"]["content"]
        self.assertIn("**Investigation #1: my\\_support\\_bot**", content)
        self.assertIn("- prompt\\_version changed to 'v2' (before: v1) at 10:26 UTC; 20 of 20 answers on it were "
                      "flagged, 20 of 21 flagged answers overall _(V1)_", content)
        self.assertIn("**Example requests:** `volt_demo_12`", content)
        self.assertEqual(shown(content), shown_slack(text))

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

    def fake_set(self, conn, cid, dest, url, secret=None):
        self.store[cid] = (dest, url) if dest else (None, None)
        self.secrets[cid] = secret

    def setUp(self):
        self.store, self.sent, self.secrets = {}, [], {}
        self.patches = [
            mock.patch.object(main, "connection", lambda *a, **k: FakeConn()),
            mock.patch.object(main, "set_alert_destination", self.fake_set),
            mock.patch.object(main, "get_alert_destination", lambda conn, cid: self.store.get(cid, (None, None))),
            mock.patch.object(main, "get_webhook_secret", lambda conn, cid: self.secrets.get(cid)),
            mock.patch.object(main.alert_send, "send",
                              lambda dest, url, text, **kw: self.sent.append((dest, url, text, kw)) or True),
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
        self.assertEqual(self.set("email", "a@b.c").status_code, 422)
        self.assertEqual(self.set("teams", "https://example.com/hook").status_code, 422)

    def test_test_message_must_arrive(self):
        with mock.patch.object(main.alert_send, "send", lambda *a, **k: False):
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
        with mock.patch.object(main.alert_send, "send", lambda *a, **k: False):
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

    def test_incident_before_a_baseline_says_the_bot_is_still_learning(self):
        """Opened before the bot has a baseline: the message says why there is no note (it used to
        say 'daily cap reached or disabled', which was wrong in that case)."""
        import inspect
        from datetime import datetime, timezone
        inc = {"id": 3, "severity": 3, "status": "open", "reasons": ["failed calls: 5 of 6"],
               "opened_at": datetime(2026, 12, 1, tzinfo=timezone.utc)}
        text = main._incident_text("Bot", inc, "open", note=main.engine_messages.NOTE_LEARNING)
        self.assertIn("still learning what normal looks like", text)
        self.assertNotIn("daily cap", text)
        src = inspect.getsource(main)
        self.assertIn('note = engine_messages.opening_note(incident, ready) if action == "open" else None', src)
        m = main.engine_messages
        self.assertEqual(m.opening_note(inc, False), m.NOTE_LEARNING)      # not ready: no baseline
        self.assertIsNone(m.opening_note(inc, True))                        # ready: an investigation runs
        agent = dict(inc, reasons=["agent runs: search_orders used in 10% of the last 50 runs, usually 80%"])
        self.assertEqual(m.opening_note(agent, True), m.NOTE_AGENT)         # agent runs only: nothing to investigate
        both = dict(inc, reasons=agent["reasons"] + ["failed calls: 5 of 6"])
        self.assertIsNone(m.opening_note(both, True))                       # answers too: investigated as before

    def test_digest_and_review_use_the_same_notify(self):
        """digest.start and review.run get main._notify, so they follow the destination too."""
        import inspect
        src = inspect.getsource(main)
        self.assertIn('digest.start(lambda cid, text: _notify(cid, text, {"type": "digest"}))', src)
        self.assertIn('lambda cid, text: _notify(cid, text, {"type": "baseline_review"})', src)
        self.assertIn('munito_weekly.start(lambda cid, text: _notify_own(cid, text, {"type": "weekly_report"}))', src)


HOOK = "https://hooks.example.com/shiftlens?team=7"


class WebhookEndpoints(Endpoints):
    """Plain webhook: address checks before anything is sent, secret shown once, 2xx for tests."""

    def setUp(self):
        super().setUp()
        self.posts = []
        self.answer = (200, "ok")
        for p in (mock.patch.object(main.safe_webhook, "resolve", self.fake_resolve),
                  mock.patch.object(main.safe_webhook, "post", self.fake_post)):
            p.start(); self.addCleanup(p.stop)

    def fake_resolve(self, host):
        if host == "inside.example.com":
            raise main.safe_webhook.Refused("the address is not public")
        return ["93.184.216.34"]

    def fake_post(self, url, payload, secret, event):
        self.posts.append((url, payload, secret, event))
        return self.answer

    def test_connect_returns_the_secret_once(self):
        r = self.set("webhook", HOOK)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["destination"], "webhook"); self.assertEqual(body["ends_with"], "am=7")
        self.assertTrue(body["signing_secret"].startswith("whsec_"))
        url, payload, secret, event = self.posts[0]
        self.assertEqual((url, event, secret), (HOOK, "connected", body["signing_secret"]))
        self.assertEqual(payload["type"], "connected"); self.assertEqual(payload["bot"], {"id": 41, "name": "Acme bot"})
        self.assertEqual(self.store[41], ("webhook", HOOK)); self.assertEqual(self.secrets[41], body["signing_secret"])
        with mock.patch.object(main, "_bot_health_for", lambda c: {"state": "ready"}):
            h = self.c.get("/bot/health", headers=self.h)
        self.assertEqual(h.json()["alerts"]["destination"], "webhook")
        self.assertNotIn(body["signing_secret"], h.text); self.assertNotIn("hooks.example.com", h.text)

    def test_a_receiver_that_checks_signatures_can_connect(self):
        self.answer = (401, "answered HTTP 401")      # it cannot know the new secret yet
        self.assertEqual(self.set("webhook", HOOK).status_code, 200)

    def test_other_answers_store_nothing(self):
        for answer in ((404, "answered HTTP 404"), (500, "answered HTTP 500"), (302, "redirects are not followed"),
                       (None, "timed out"), (None, "TLS certificate check failed")):
            self.answer = answer
            r = self.set("webhook", HOOK)
            self.assertEqual(r.status_code, 400, answer); self.assertIn(answer[1], r.json()["detail"])
        self.assertEqual(self.store, {})

    def test_refused_addresses_store_nothing_and_send_nothing(self):
        for url in ("http://hooks.example.com/x", "https://localhost/x", "https://10.0.0.1/x",
                    "https://169.254.169.254/x", "https://hooks.example.com:8443/x", "https://inside.example.com/x"):
            r = self.set("webhook", url)
            self.assertEqual(r.status_code, 400, url); self.assertIn("not allowed", r.json()["detail"])
        self.assertEqual(self.posts, []); self.assertEqual(self.store, {})

    def test_send_test_alert_uses_the_saved_secret(self):
        secret = self.set("webhook", HOOK).json()["signing_secret"]
        self.sent.clear()
        r = self.c.post("/bot/alerts/test", headers=self.h)
        self.assertEqual(r.json(), {"sent": True, "destination": "webhook"})
        dest, url, text, kw = self.sent[0]
        self.assertEqual((dest, url, kw["secret"], kw["event"]["type"]), ("webhook", HOOK, secret, "test"))

    def test_switching_away_clears_the_secret(self):
        self.set("webhook", HOOK)
        self.set("discord", DISCORD)
        self.assertEqual(self.store[41], ("discord", DISCORD)); self.assertIsNone(self.secrets[41])

    def test_incident_events(self):
        t = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        inc = {"id": 9, "severity": 2, "status": "open", "reasons": ["new version answers differently"],
               "opened_at": t, "closed_at": None, "flapping": False}
        result = {"id": 13, "written_by": "openai/gpt-oss-120b", "report": {
            "cause": "prompt_change", "confidence": 0.9, "headline": "h", "claims": [{"text": "c", "evidence_ids": ["R1"]}],
            "example_ids": ["volt-v2-000"], "suggested_check": "s"}}
        e = main._incident_event("Volt", inc, "open", result)
        self.assertEqual(e["type"], "incident.opened")
        self.assertEqual(e["incident"]["severity"], "SEV2"); self.assertEqual(e["incident"]["opened_at"], "2026-12-19T10:00:00+00:00")
        self.assertTrue(e["incident"]["url"].endswith("/#/incidents/9"))
        self.assertEqual(e["note"]["cause"], "prompt_change"); self.assertEqual(e["note"]["example_request_ids"], ["volt-v2-000"])
        self.assertEqual(main._incident_event("Volt", inc, "escalate")["type"], "incident.escalated")
        done = dict(inc, status="resolved", closed_at=t)
        r = main._incident_event("Volt", done, "resolve")
        self.assertEqual(r["type"], "incident.resolved"); self.assertNotIn("note", r)
        payload = alerts.webhook_payload("*Incident #9 opened*", e, 12)
        self.assertEqual(payload["version"], 1); self.assertEqual(payload["bot"], {"id": 12, "name": "Volt"})
        self.assertEqual(payload["incident"]["id"], 9); self.assertNotIn("bot_name", payload)
        json_text = __import__("json").dumps(payload)          # must be JSON as is
        self.assertIn("incident.opened", json_text)

    def test_routing_passes_event_and_secret(self):
        self.set("webhook", HOOK)
        main._webhooks.clear()
        self.sent.clear()
        main._notify(41, "digest text", {"type": "digest"})
        dest, url, text, kw = self.sent[0]
        self.assertEqual((dest, kw["event"], kw["company_id"]), ("webhook", {"type": "digest"}, 41))
        self.assertTrue(kw["secret"].startswith("whsec_"))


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


class ReopenWorse(unittest.TestCase):
    """Owner's rule (28 Dec 2026): a reopened incident that is worse than anything already reported
    sends one 'escalated' message, counted in the 3-message cap; a reopen at the same or a better
    severity stays quiet. The engine is shared, so the server and local mode follow it alike."""

    def run_steps(self, steps):
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        inc, sent = None, []
        for kind, value in steps:
            if kind == "signal":
                inc, actions = incidents.step(inc, {"severity": value, "reasons": [f"sev {value}"]}, now)
            else:
                now += timedelta(minutes=value)
                inc, actions = incidents.sweep(inc, now)
            for a in actions:
                if incidents.slack_allowed(inc, a):
                    inc["slack_messages"] += 1; sent.append((a, inc["severity"]))
            now += timedelta(minutes=1)
        return inc, sent

    def test_reopen_worse_sends_one_escalated_message(self):
        quiet = incidents.QUIET_MINUTES + 1
        inc, sent = self.run_steps([("signal", 2), ("wait", quiet), ("signal", 1), ("signal", 1)])
        self.assertEqual(sent, [("open", 2), ("resolve", 2), ("escalate", 1)])     # the CI case of 6daffab
        self.assertEqual(inc["slack_messages"], incidents.MAX_SLACK)
        text = main._incident_text("Bot", dict(inc, id=4), "escalate")
        self.assertIn("escalated to SEV1", text)
        self.assertIn("It had been resolved and opened again.", text)

    def test_reopen_then_worse_on_a_later_answer(self):
        """Reopens at the same severity (quiet), then gets worse on the next answer: one message."""
        quiet = incidents.QUIET_MINUTES + 1
        inc, sent = self.run_steps([("signal", 2), ("wait", quiet), ("signal", 2), ("signal", 1), ("signal", 1)])
        self.assertEqual(sent, [("open", 2), ("resolve", 2), ("escalate", 1)])

    def test_reopen_at_the_same_or_better_severity_stays_quiet(self):
        quiet = incidents.QUIET_MINUTES + 1
        for again in (2, 3):
            inc, sent = self.run_steps([("signal", 2), ("wait", quiet), ("signal", again)])
            self.assertEqual(sent, [("open", 2), ("resolve", 2)], again)
            self.assertTrue(inc["flapping"])

    def test_the_cap_still_holds(self):
        quiet = incidents.QUIET_MINUTES + 1
        inc, sent = self.run_steps([("signal", 3), ("signal", 2), ("wait", quiet), ("signal", 1)])
        self.assertEqual([a for a, _ in sent], ["open", "escalate", "resolve"])     # 3 used: nothing more
        self.assertEqual(inc["severity"], 1)

    def test_a_plain_escalation_still_keeps_the_last_slot(self):
        inc, sent = self.run_steps([("signal", 3), ("signal", 2), ("signal", 1)])
        self.assertEqual([a for a, _ in sent], ["open", "escalate"])


if __name__ == "__main__":
    unittest.main()
