"""Phase 44 (A1): the release label. The SDK reads the deployed commit (or deploy id) from the
host, sends it with each answer, and both stores keep it next to prompt_version. It is context
only: no version check runs on it."""
import importlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sdk"))

HOST_VARS = ("SHIFTLENS_RELEASE", "SHIFTLENS_REPO_URL", "RENDER_GIT_COMMIT", "RENDER_GIT_REPO_SLUG",
             "VERCEL_GIT_COMMIT_SHA", "VERCEL_GIT_PROVIDER", "VERCEL_GIT_REPO_OWNER", "VERCEL_GIT_REPO_SLUG",
             "RAILWAY_GIT_COMMIT_SHA", "RAILWAY_GIT_REPO_OWNER", "RAILWAY_GIT_REPO_NAME", "HEROKU_BUILD_COMMIT",
             "HEROKU_SLUG_COMMIT", "NF_DEPLOYMENT_SHA", "KOYEB_GIT_SHA", "SOURCE_COMMIT", "GIT_REV", "GITHUB_SHA",
             "GITHUB_REPOSITORY", "GITHUB_SERVER_URL", "CI_COMMIT_SHA", "CI_PROJECT_URL", "FLY_IMAGE_REF",
             "K_REVISION", "CONTAINER_APP_REVISION")
SHA = "3f2a9c1e5b7d40aa8e1c2b3d4f5a6b7c8d9e0f12"


def clean_env(**extra):
    """os.environ without any host variable (CI sets GITHUB_SHA), plus `extra`."""
    env = {k: v for k, v in os.environ.items() if k not in HOST_VARS}
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class Detection(unittest.TestCase):
    def setUp(self):
        import shiftlens
        self.sl = shiftlens

    def test_nothing_set_means_no_release(self):
        with clean_env():
            self.assertIsNone(self.sl._release())

    def test_each_host_variable_is_read(self):
        for name in self.sl.RELEASE_VARS:
            with clean_env(**{name: f" {name.lower()}-x "}):
                self.assertEqual(self.sl._release(), f"{name.lower()}-x", name)

    def test_own_value_wins_and_off_sends_none(self):
        with clean_env(RENDER_GIT_COMMIT=SHA, SHIFTLENS_RELEASE="2026.12.31"):
            self.assertEqual(self.sl._release(), "2026.12.31")
        with clean_env(RENDER_GIT_COMMIT=SHA, SHIFTLENS_RELEASE="OFF"):
            self.assertIsNone(self.sl._release())

    def test_cut_to_the_server_limit(self):
        with clean_env(SHIFTLENS_RELEASE="r" * 300):
            self.assertEqual(len(self.sl._release()), 128)

    def test_repo_address_hosted_only_when_set(self):
        with clean_env(VERCEL_GIT_PROVIDER="github", VERCEL_GIT_REPO_OWNER="acme", VERCEL_GIT_REPO_SLUG="bot",
                       GITHUB_REPOSITORY="acme/bot", GITHUB_SHA=SHA):
            self.assertIsNone(self.sl._repo_url(local=False))
            self.assertEqual(self.sl._repo_url(local=True), "https://github.com/acme/bot")
        with clean_env(SHIFTLENS_REPO_URL="https://gitlab.com/acme/bot"):
            self.assertEqual(self.sl._repo_url(local=False), "https://gitlab.com/acme/bot")
        with clean_env(RAILWAY_GIT_REPO_OWNER="acme", RAILWAY_GIT_REPO_NAME="bot"):
            self.assertEqual(self.sl._repo_url(local=True), "https://github.com/acme/bot")
        with clean_env(GITHUB_REPOSITORY="acme/bot", GITHUB_SHA=SHA):
            self.assertEqual(self.sl._repo_url(local=True), "https://github.com/acme/bot")
        with clean_env(RENDER_GIT_REPO_SLUG="acme/bot"):       # Render does not say which git host
            self.assertIsNone(self.sl._repo_url(local=True))


class Sending(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = clean_env(SHIFTLENS_HOME=self.home)
        self.env.start()
        self.addCleanup(self.env.stop)
        import shiftlens
        self.sl = importlib.reload(shiftlens)
        self.sent = []
        self.sl._post = lambda payload: self.sent.append(payload) or 200

    def wait(self, n):
        end = time.monotonic() + 5
        while len(self.sent) < n and time.monotonic() < end:
            time.sleep(0.01)
        return self.sent

    def test_release_sent_repo_address_not_without_the_variable(self):
        os.environ.update(RENDER_GIT_COMMIT=SHA, RENDER_GIT_REPO_SLUG="acme/bot", GITHUB_REPOSITORY="acme/bot")
        self.sl.init(api_key="sk-test")
        self.sl.track("q", "a")
        p = self.wait(1)[0]
        self.assertEqual(p["release"], SHA)
        self.assertNotIn("repo_url", p)

    def test_repo_address_sent_when_set_and_track_argument_wins(self):
        os.environ.update(RENDER_GIT_COMMIT=SHA, SHIFTLENS_REPO_URL="https://github.com/acme/bot")
        self.sl.init(api_key="sk-test")
        self.sl.track("q", "a")
        self.sl.track("q", "a", release="hand-1")
        p1, p2 = self.wait(2)[:2]
        self.assertEqual((p1["release"], p1["repo_url"]), (SHA, "https://github.com/acme/bot"))
        self.assertEqual(p2["release"], "hand-1")

    def test_nothing_sent_without_a_release(self):
        os.environ["SHIFTLENS_REPO_URL"] = "https://github.com/acme/bot"
        self.sl.init(api_key="sk-test")
        self.sl.track("q", "a")
        p = self.wait(1)[0]
        self.assertNotIn("release", p)
        self.assertNotIn("repo_url", p)      # an address alone links nothing


class Cleaning(unittest.TestCase):
    def test_repo_url_rules(self):
        from shiftlens.engine.pipeline import clean_repo_url
        self.assertEqual(clean_repo_url("https://github.com/acme/bot.git/"), "https://github.com/acme/bot")
        self.assertEqual(clean_repo_url(" https://git.example.com:8443/team/acme/bot "), "https://git.example.com:8443/team/acme/bot")
        for bad in ("https://user:tok@github.com/acme/bot", "http://github.com/acme/bot", "https://github.com/acme/bot?x=1",
                    "https://github.com/acme/bot#readme", "https://github.com", "javascript:alert(1)", "", None, 5,
                    "https://github.com/" + "a" * 300):
            self.assertIsNone(clean_repo_url(bad), bad)

    def test_meta_keeps_release_and_no_check_reads_it(self):
        from shiftlens.engine import pipeline
        m = pipeline.make_meta(1, release=f" {SHA} ", repo_url="https://github.com/acme/bot")
        self.assertEqual((m["release"], m["repo_url"]), (SHA, "https://github.com/acme/bot"))
        self.assertIsNone(pipeline.make_meta(1, release="  ")["release"])
        self.assertEqual(len(pipeline.make_meta(1, release="x" * 400)["release"]), 128)
        self.assertNotIn("release", pipeline.VERSION_FIELDS)
        self.assertNotIn("release_label", pipeline.VERSION_FIELDS)

    def test_server_passes_both_fields(self):
        import main
        body = main.OutputData(prompt="q", response="a", release=SHA, repo_url="https://user:x@github.com/a/b")
        m = main._meta(body, 3)
        self.assertEqual((m["release"], m["repo_url"]), (SHA, None))
        import database
        self.assertNotIn("release", database.VERSION_FIELDS)
        self.assertIn(("release", "release_label"), database.TIMELINE_COLUMNS)
        self.assertEqual(database.MIGRATIONS[-1][0], 13)


class LocalStore(unittest.TestCase):
    def test_migration_adds_columns_and_the_incident_shows_the_release(self):
        from shiftlens import cli
        from shiftlens.engine import pipeline
        from shiftlens.engine.sqlite_store import SqliteStore
        path = os.path.join(tempfile.mkdtemp(), "local.db")
        store = SqliteStore(path)
        bot = store.conn.execute("INSERT INTO bots (name, created_at) VALUES ('b', '2026-12-31T00:00:00.000000+00:00')").lastrowid
        cols = {r[1] for r in store.conn.execute("PRAGMA table_info(outputs)")}
        self.assertTrue({"release_label", "repo_url"} <= cols)
        t0 = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        for i, rel in enumerate(["aaaaaaa1111", "aaaaaaa1111", "bbbbbbb2222", None]):
            meta = pipeline.make_meta(bot, request_id=f"r{i}", release=rel)
            meta["timestamp"] = t0 + timedelta(minutes=i)
            store.save_output(bot, "q", "a", None, 0, meta=meta)
        store.conn.commit()
        inc = {"opened_at": t0 + timedelta(minutes=1), "last_signal_at": t0 + timedelta(minutes=3), "closed_at": None}
        self.assertEqual(cli.release_line(store.conn, bot, inc),
                         "Release when it opened: aaaaaaa; then bbbbbbb (shown as context; no check runs on it)")
        self.assertIsNone(cli.release_line(store.conn, bot, {"opened_at": t0 - timedelta(hours=1),
                                                              "last_signal_at": t0 - timedelta(minutes=30), "closed_at": None}))
        self.assertEqual(cli.short_release("v2.1"), "v2.1")
        store.close()


def rows(spec, t0, step=2):
    """spec: [(release, flagged)] oldest first, one answer every `step` minutes."""
    return [{"id": i, "request_id": f"r{i}", "ts": t0 + timedelta(minutes=step * i), "prompt": f"question {i}",
             "response": f"answer number {i} about the order", "is_anomaly": int(f), "similarity": 0.9, "status": "ok",
             "prompt_version": "v1", "model_version": "m1", "latency_ms": None, "prompt_embedding": None,
             "response_embedding": None, "release_label": rel, "repo_url": "https://github.com/acme/bot" if rel else None}
            for i, (rel, f) in enumerate(spec)]


class ReleaseNote(unittest.TestCase):
    """Phase 44 (A2): the release as context in the note. No check runs on it."""
    A, B, C = "a" * 40, "b" * 40, "c" * 40
    T0 = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)

    def split(self, spec, start_index):
        all_rows = rows(spec, self.T0)
        return all_rows[:start_index], all_rows[start_index:], all_rows[start_index]["ts"]

    def test_deploy_before_the_incident(self):
        from shiftlens.engine import notes
        base, inc, start = self.split([(self.A, 0)] * 10 + [(self.B, 0)] * 4 + [(self.B, 1)] * 6, 14)
        r = notes.release_context(base, inc, start, versions=[])
        self.assertEqual((r["changed"], r["answers_before_start"], r["previous"], r["check_deploy"]), ("before", 4, self.A, True))
        self.assertEqual(r["text"], "the incident started 4 answers after release `bbbbbbb` (its first answer: 10:20 UTC; "
                                    "before it: `aaaaaaa`). No prompt_version or model_version change was seen, so check "
                                    "this deploy first. https://github.com/acme/bot/commit/" + self.B)
        r2 = notes.release_context(base, inc, start, versions=[{"id": "V1"}])
        self.assertFalse(r2["check_deploy"])
        self.assertNotIn("check this deploy", r2["text"])

    def test_no_change_and_a_change_during_the_incident(self):
        from shiftlens.engine import notes
        base, inc, start = self.split([(self.A, 0)] * 8 + [(self.A, 1)] * 3 + [(self.C, 1)] * 3, 8)
        r = notes.release_context(base, inc, start, versions=[])
        self.assertIsNone(r["changed"])
        self.assertEqual(r["text"], "`aaaaaaa` (no release change in the 8 answers before the incident that carry one). "
                                    "Then the release changed to `ccccccc` at 10:22 UTC, after the incident started. "
                                    "https://github.com/acme/bot/commit/" + self.C)

    def test_deploy_ids_get_no_link_and_no_release_means_no_note(self):
        from shiftlens.engine import notes
        base, inc, start = self.split([("web-v41", 0)] * 5 + [("web-v42", 0)] * 2 + [("web-v42", 1)] * 3, 7)
        for r in base + inc:
            r["repo_url"] = None
        r = notes.release_context(base, inc, start, versions=[])
        self.assertIsNone(r["link"])
        self.assertIn("release `web-v42`", r["text"])
        base, inc, start = self.split([(None, 0)] * 6 + [(None, 1)] * 4, 6)
        self.assertIsNone(notes.release_context(base, inc, start, versions=[]))
        self.assertEqual(notes.commit_link("https://bitbucket.org/acme/bot", self.A), "https://bitbucket.org/acme/bot/commits/" + self.A)

    def test_message_line_and_the_llm_never_sees_it(self):
        import investigation
        from shiftlens.engine import notes
        spec = [(self.A, 0)] * 30 + [(self.B, 0)] * 2 + [(self.B, 1)] * 8
        base, inc, start = self.split(spec, 32)
        pack = notes.analyse("Shop bot", start, base, inc, past=[])
        self.assertIn("release", pack)
        self.assertNotIn("release", investigation.llm_pack(pack))
        report = notes.rules_only_report(pack)
        text = notes.slack_text("Shop bot", 5, report, "rules", pack)
        self.assertIn("*Release:* The incident started 2 answers after release `bbbbbbb`", text)
        # the same answers without a release: no line, and the text is what it was before phase 44
        plain_base, plain_inc, _ = self.split([(None, f) for _, f in spec], 32)
        plain = notes.analyse("Shop bot", start, plain_base, plain_inc, past=[])
        self.assertNotIn("release", plain)
        plain_text = notes.slack_text("Shop bot", 5, notes.rules_only_report(plain), "rules", plain)
        self.assertNotIn("Release", plain_text)
        self.assertEqual(text.replace("\n" + next(l for l in text.splitlines() if l.startswith("*Release:*")), ""), plain_text)
        # and the note's cause does not depend on the release
        self.assertEqual(report["cause"], notes.rules_only_report(plain)["cause"])

    def test_discord_keeps_the_release_and_link(self):
        from shiftlens.engine.notify import to_discord
        line = ("*Release:* The incident started 4 answers after release `bbbbbbb` (its first answer: 10:20 UTC). "
                "https://github.com/acme/bot/commit/" + self.B)
        self.assertEqual(to_discord(line), "**Release:** The incident started 4 answers after release `bbbbbbb` "
                                           "(its first answer: 10:20 UTC). https://github.com/acme/bot/commit/" + self.B)


if __name__ == "__main__":
    unittest.main()
