"""Per-bot Slack webhook (POST /bot/slack) and routing (_notify). Fakes for DB and Slack."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

HOOK = "https://hooks.slack.com/services/T0AAA/B0BBB/abcdEFGH1234wxyz"


class FakeConn:
    def __enter__(self): return self
    def __exit__(self, *a): return False


class Slack(unittest.TestCase):
    def setUp(self):
        self.store, self.sent = {}, []
        self.orig = {n: getattr(main, n) for n in ("connection", "set_slack_webhook", "get_alert_destination",
                                                    "send_slack_text", "_authenticate", "OWNER_COMPANY_IDS")}
        self.orig_alert_slack = main.alert_send.send_slack_text
        main.connection = lambda *a, **k: FakeConn()
        main.set_slack_webhook = lambda conn, cid, url: self.store.__setitem__(cid, url)
        # phase 24: routing reads the destination setting; a stored Slack URL means destination "slack"
        main.get_alert_destination = lambda conn, cid: ("slack", self.store[cid]) if self.store.get(cid) else (None, None)
        main.send_slack_text = lambda text, webhook=None: self.sent.append((webhook, text)) or True
        main.alert_send.send_slack_text = main.send_slack_text
        main._authenticate = lambda key: {"id": 41, "company_name": "Acme bot"}
        main.OWNER_COMPANY_IDS = {12}
        main._webhooks.clear()
        self.env = mock.patch.dict(os.environ, {"SHIFTLENS_DATA_KEY": "x" * 43})   # webhooks need the data key
        self.env.start()
        self.c = TestClient(main.app)

    def tearDown(self):
        self.env.stop()
        for n, f in self.orig.items():
            setattr(main, n, f)
        main.alert_send.send_slack_text = self.orig_alert_slack
        main._webhooks.clear()

    def test_without_the_data_key_nothing_is_stored(self):
        os.environ.pop("SHIFTLENS_DATA_KEY")
        r = self.post(HOOK)
        self.assertEqual(r.status_code, 503); self.assertEqual(self.store, {}); self.assertEqual(self.sent, [])

    def post(self, webhook):
        return self.c.post("/bot/slack", json={"webhook": webhook}, headers={"X-API-Key": "sk-x"})

    def test_rejects_non_slack_urls(self):
        for bad in ("https://example.com/hook", "http://hooks.slack.com/services/a/b/c", "https://hooks.slack.com/services/a/b"):
            self.assertEqual(self.post(bad).status_code, 400)
        self.assertEqual(self.store, {})

    def test_test_message_must_succeed(self):
        main.send_slack_text = lambda text, webhook=None: False
        r = self.post(HOOK)
        self.assertEqual(r.status_code, 400); self.assertEqual(self.store, {})

    def test_connect_never_returns_the_url(self):
        r = self.post(HOOK)
        self.assertEqual(r.status_code, 200); self.assertEqual(r.json(), {"connected": True, "ends_with": "wxyz"})
        self.assertNotIn("hooks.slack.com", r.text); self.assertEqual(self.store[41], HOOK)
        self.assertEqual(self.sent[0][0], HOOK); self.assertIn("connected for Acme bot", self.sent[0][1])

    def test_remove(self):
        self.post(HOOK)
        r = self.post(None)
        self.assertEqual(r.json(), {"connected": False, "ends_with": None}); self.assertIsNone(self.store[41])

    def test_routing(self):
        self.store[41] = HOOK
        self.assertTrue(main._notify(41, "own bot"))           # own webhook
        self.assertTrue(main._notify(12, "owner bot"))         # owner's channel (default webhook)
        self.assertFalse(main._notify(77, "someone else"))     # dashboard only
        self.assertEqual([w for w, _ in self.sent], [HOOK, None])


if __name__ == "__main__":
    unittest.main()
