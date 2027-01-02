"""
Isolation proof (phase 18). On a real, empty Postgres: user A, user B, a signed-out visitor and a
bot key from another account each try to read and change user B's bot. Only B may.

Needs TEST_DATABASE_URL pointing at a throwaway database on localhost (CI: a Postgres service;
locally: any Postgres you can wipe). Every test wipes and re-creates the `public` schema there.
Skipped without it. The token checks run for real (ES256 signatures from a test key pair); only
the lookup of the public key, Groq, Slack and the embedding model are replaced.

Every request is recorded; tearDownModule prints the table and writes it to
test-results/isolation.md (and to the GitHub job summary in CI).
"""
import json
import os
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")
LOCAL = (urlparse(TEST_DB).hostname or "") in ("localhost", "127.0.0.1")
ISS_BASE = "https://isolation-test.supabase.co"
UA, UB = str(uuid.UUID(int=0xA)), str(uuid.UUID(int=0xB))
SECRET_B = "secret-text-of-bot-B"          # appears only in bot B's rows
HOOK_B = "https://hooks.slack.com/services/T0BBB/B0BBB/bbbbBBBBbbbbBBBB"
DISCORD_A = "https://discord.com/api/webhooks/111111111111111111/aaaaAAAAaaaaAAAAaaaaAAAAaaaa"

RESULTS = []          # (group, request, actor, expected, got, ok)


def setUpModule():
    if not TEST_DB or not LOCAL:
        raise unittest.SkipTest("TEST_DATABASE_URL (a throwaway Postgres on localhost) is not set")


def tearDownModule():
    if not RESULTS:
        return
    lines = ["| # | Group | Request | Who | Expected | Got | Pass |", "|---|---|---|---|---|---|---|"]
    for i, (g, req, who, exp, got, ok) in enumerate(RESULTS, 1):
        lines.append(f"| {i} | {g} | `{req}` | {who} | {exp} | {got} | {'yes' if ok else '**NO**'} |")
    passed = sum(1 for r in RESULTS if r[5])
    lines.append(f"\n**{passed} of {len(RESULTS)} checks passed.**")
    text = "\n".join(lines)
    out = Path(__file__).resolve().parent.parent / "test-results"
    out.mkdir(exist_ok=True)
    (out / "isolation.md").write_text("# Isolation tests\n\n" + text + "\n", encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Isolation tests\n\n" + text + "\n")
    print(f"\nisolation: {passed} of {len(RESULTS)} checks passed (test-results/isolation.md)")


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives.asymmetric import ec
        cls.env = mock.patch.dict(os.environ, {
            "DATABASE_URL": TEST_DB, "SUPABASE_URL": ISS_BASE, "ALLOWED_PROVIDERS": "github",
            "SHIFTLENS_DATA_KEY": "k" * 43, "ADMIN_TOKEN": "admin-token-for-tests-only"})
        cls.env.start()
        import auth, main, database
        cls.auth, cls.main, cls.db = auth, main, database
        cls.priv = ec.generate_private_key(ec.SECP256R1())
        cls.other_priv = ec.generate_private_key(ec.SECP256R1())
        cls.patches = [
            mock.patch.object(auth, "signing_key", lambda token: cls.priv.public_key()),
            mock.patch.object(main, "send_slack_text", lambda text, webhook=None: True),
            mock.patch.object(main, "embed", lambda texts: [cls._vec(i) for i, _ in enumerate(texts)]),
            mock.patch.object(main.ask_agent, "groq_step", lambda: None),
            mock.patch.object(main.ask_agent, "answer", lambda q, ctx, step: {
                "intent": "test", "claims": [], "dropped": 0, "circular": 0, "tools_used": [], "tokens": 0,
                "answer": "stub"}),
            # nothing may outlive a test (a late thread would see the real .env): no background work
            mock.patch.object(main, "_schedule_investigation", lambda *a, **k: None),
            mock.patch.object(main.spotcheck, "submit", lambda *a, **k: None),
            mock.patch.object(main.munito_coverage, "submit", lambda *a, **k: None),
            mock.patch.object(main.review, "run", lambda *a, **k: None),
            mock.patch.object(main.importer, "submit", lambda *a, **k: False),
        ]
        for p in cls.patches:
            p.start()
        from fastapi.testclient import TestClient
        cls.client = TestClient(main.app)

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        cls.env.stop()

    @staticmethod
    def _vec(i):
        import numpy as np
        v = np.zeros(384, dtype=np.float32); v[i % 384] = 1.0
        return v

    # ---- fresh database, seeded through the owner role -----------------------------------
    def setUp(self):
        import psycopg2
        assert os.environ.get("DATABASE_URL") == TEST_DB, "the test database must be the only one in use"
        conn = psycopg2.connect(TEST_DB)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public")
        # what Supabase has: the public API roles, with rights on every new table
        for r in ("anon", "authenticated"):
            cur.execute(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{r}') "
                        f"THEN CREATE ROLE {r} NOLOGIN; END IF; END $$")
            cur.execute(f"GRANT USAGE ON SCHEMA public TO {r}")
            cur.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO {r}")
        conn.close()
        self.db.create_tables()
        self.main._cache.clear(); self.main._webhooks.clear(); self.main._runs_summary.clear()
        for lim in (self.main._me_bad_token, self.main._me_user_limit, self.main._claim_limit,
                    self.main._key_change_lim, self.main._ask_visitor_limit, self.main._admin_fail_limit):
            lim.hits.clear()
        with self.db.connection() as c:
            cur = c.cursor()
            self.keys, self.bots, self.inc, self.inv, self.runs = {}, {}, {}, {}, {}
            for name, owner in (("A", UA), ("B", UB), ("C", None), ("Volt", UA)):
                r = self.db.register_company(c, f"Bot {name}")
                self.keys[name], self.bots[name] = r["api_key"], r["company_id"]
                cur.execute("UPDATE companies SET owner_id = %s WHERE id = %s", (owner, r["company_id"]))
            for name in ("A", "B", "Volt"):
                cid, text = self.bots[name], (SECRET_B if name == "B" else f"text of {name}")
                for k in range(3):
                    cur.execute("""INSERT INTO outputs (company_id, prompt, response, request_id)
                                   VALUES (%s, %s, %s, %s)""", (cid, f"q {text}", f"a {text} {k}", f"{name}-{k}"))
                cur.execute("""INSERT INTO agent_runs (company_id, request_id, steps_count, steps)
                               VALUES (%s, %s, 1, %s) RETURNING id""",
                            (cid, f"run-{name}", json.dumps([[f"tool {text}", True, 5, "exact", None]])))
                self.runs[name] = cur.fetchone()[0]
                cur.execute("""INSERT INTO incidents (company_id, status, severity, opened_at, last_signal_at, reasons)
                               VALUES (%s, 'open', 2, now() - interval '1 hour', now(), %s) RETURNING id""",
                            (cid, json.dumps([f"reason {text}"])))
                self.inc[name] = cur.fetchone()[0]
                cur.execute("""INSERT INTO investigations (company_id, status, cause, confidence, written_by, report, incident_id)
                               VALUES (%s, 'done', 'prompt_change', 0.9, 'rules', %s, %s) RETURNING id""",
                            (cid, json.dumps({"report": {"headline": f"note {text}", "claims": []},
                                              "pack": {"flagged_examples": [f"example {text}"]}}), self.inc[name]))
                self.inv[name] = cur.fetchone()[0]
                cur.execute("INSERT INTO alerts (company_id, alert_type, message) VALUES (%s, 'drift', %s)", (cid, f"alert {text}"))
                cur.execute("INSERT INTO digests (company_id, day, body) VALUES (%s, current_date, %s)",
                            (cid, json.dumps({"lines": [f"digest {text}"]})))
                cur.execute("INSERT INTO baseline_reviews (company_id, body) VALUES (%s, %s)", (cid, json.dumps({"note": text})))
                cur.execute("INSERT INTO llm_usage (day, model, kind, company_id, units) VALUES (current_date, 'm', 'question', %s, 1)", (cid,))
                cur.execute("""INSERT INTO munito_topics (investigation_id, cluster_id, company_id, name, model)
                               VALUES (%s, 'c1', %s, %s, 'm')""", (self.inv[name], cid, f"topic {text}"))
                cur.execute("INSERT INTO weekly_reports (company_id, week, body) VALUES (%s, current_date, %s)",
                            (cid, json.dumps({"summary": text})))
            self.db.set_slack_webhook(c, self.bots["B"], HOOK_B)
            self.db.add_account_event(c, UB, "signed_in", detail={"provider": "github"})
        self.main.DEMO_COMPANY_ID = self.bots["Volt"]
        self.main._demo_cache.clear()

    # ---- tokens ------------------------------------------------------------------------------
    def token(self, sub=UA, provider="github", aud="authenticated", iss=None, exp_in=3600, alg="ES256",
              key=None, role="authenticated", anonymous=False):
        import jwt
        now = int(time.time())
        claims = {"sub": sub, "aud": aud, "iss": iss or f"{ISS_BASE}/auth/v1", "iat": now, "exp": now + exp_in,
                  "role": role, "is_anonymous": anonymous, "app_metadata": {"provider": provider}}
        if alg == "HS256":
            return jwt.encode(claims, "the-legacy-shared-secret", algorithm="HS256")
        if alg == "none":
            return jwt.encode(claims, None, algorithm="none")
        return jwt.encode(claims, key or self.priv, algorithm="ES256", headers={"kid": "test"})

    def as_user(self, sub):
        return {"Authorization": f"Bearer {self.token(sub=sub)}"}

    def call(self, method, path, headers=None, body=None):
        return self.client.request(method, path, headers=headers or {}, json=body)

    def check(self, group, method, path, who, headers, allowed, body=None, must_not_contain=(SECRET_B, HOOK_B)):
        """allowed: set of acceptable status codes. A 2xx must not contain B's secrets."""
        r = self.call(method, path, headers, body)
        leak = r.status_code < 300 and any(s in r.text for s in must_not_contain)
        ok = r.status_code in allowed and not leak
        RESULTS.append((group, f"{method} {path}", who, "/".join(map(str, sorted(allowed))),
                        f"{r.status_code}{' (leaked B data)' if leak else ''}", ok))
        self.assertTrue(ok, f"{who} {method} {path}: {r.status_code} {r.text[:200]}")
        return r


class AccountRoutes(Base):
    """Routes for signed-in users. B's bot by id: A, a visitor and a bot key all fail; B succeeds."""

    def routes_on_b(self):
        b, ib, ia = self.bots["B"], self.inc["B"], self.inc["A"]
        return [
            ("GET", f"/me/bots/{b}/health", None),
            ("GET", f"/me/bots/{b}/incidents", None),
            ("GET", f"/me/bots/{b}/incidents/{ib}", None),
            ("POST", f"/me/bots/{b}/incidents/{ib}/ask", {"question": "what changed?"}),
            ("GET", f"/me/bots/{b}/digests", None),
            ("POST", f"/me/bots/{b}/slack", {"webhook": None}),
            ("POST", f"/me/bots/{b}/alerts", {"destination": None}),
            ("POST", f"/me/bots/{b}/alerts/test", None),
            ("GET", f"/me/bots/{b}/runs", None),
            ("GET", f"/me/bots/{b}/runs/{self.runs['B']}", None),
            ("POST", f"/me/bots/{b}/key/rotate", None),
            ("POST", f"/me/bots/{b}/key/revoke", None),
            ("DELETE", f"/me/bots/{b}", None),
        ]

    def test_other_user_visitor_and_bot_key_cannot_touch_b(self):
        actors = [("user A", self.as_user(UA), {404}),
                  ("signed-out visitor", {}, {401}),
                  ("bot key of A", {"X-API-Key": self.keys["A"]}, {401}),
                  ("B's own bot key", {"X-API-Key": self.keys["B"]}, {401})]   # a bot key is not a sign-in
        for who, headers, allowed in actors:
            for method, path, body in self.routes_on_b():
                self.check("account", method, path, who, headers, allowed, body)
        self.assert_b_untouched()

    def test_guessed_ids(self):
        h, a, b = self.as_user(UA), self.bots["A"], self.bots["B"]
        self.check("guessed id", "GET", f"/me/bots/{a}/incidents/{self.inc['B']}", "user A (own bot, B's incident id)", h, {404})
        self.check("guessed id", "POST", f"/me/bots/{a}/incidents/{self.inc['B']}/ask", "user A (own bot, B's incident id)", h,
                   {404}, {"question": "x"})
        self.check("guessed id", "GET", f"/me/bots/{self.bots['C']}/health", "user A (unowned bot C)", h, {404})
        self.check("guessed id", "GET", "/me/bots/999999/health", "user A (no such bot)", h, {404})
        self.check("guessed id", "GET", f"/me/bots/{b}/incidents/999999", "user B (no such incident)", self.as_user(UB), {404})

    def test_lists_show_only_your_own(self):
        r = self.check("list", "GET", "/me", "user A", self.as_user(UA), {200})
        self.assertEqual(sorted(x["id"] for x in r.json()["bots"]), sorted([self.bots["A"], self.bots["Volt"]]))
        r = self.check("list", "GET", "/me/events", "user A", self.as_user(UA), {200})
        self.assertEqual(r.json()["events"], [])
        r = self.check("list", "GET", "/me", "user B", self.as_user(UB), {200}, must_not_contain=())
        self.assertEqual([x["id"] for x in r.json()["bots"]], [self.bots["B"]])

    def test_owner_succeeds(self):
        h = self.as_user(UB)
        for method, path, body in self.routes_on_b()[:5]:
            self.check("owner", method, path, "user B (owner)", h, {200}, body, must_not_contain=())
        r = self.check("owner", "POST", f"/me/bots/{self.bots['B']}/key/rotate", "user B (owner)", h, {200}, must_not_contain=())
        new_key = r.json()["api_key"]
        self.check("owner", "GET", "/bot/health", "B's old key after rotate", {"X-API-Key": self.keys["B"]}, {401})
        self.check("owner", "GET", "/bot/health", "B's new key after rotate", {"X-API-Key": new_key}, {200}, must_not_contain=())
        self.check("owner", "POST", f"/me/bots/{self.bots['B']}/key/revoke", "user B (owner)", h, {200}, must_not_contain=())
        self.check("owner", "GET", "/bot/health", "B's key after revoke", {"X-API-Key": new_key}, {401})

    def test_signed_in_is_logged_once(self):
        h = self.as_user(UA)
        self.check("activity", "POST", "/me/signed-in", "user A", h, {200})
        self.check("activity", "POST", "/me/signed-in", "user A again at once", h, {200})
        r = self.check("activity", "GET", "/me/events", "user A", h, {200})
        self.assertEqual([e["action"] for e in r.json()["events"]], ["signed_in"])
        self.check("activity", "POST", "/me/signed-in", "user B", self.as_user(UB), {200}, must_not_contain=())
        r = self.check("activity", "GET", "/me/events", "user A after B signed in", h, {200})
        self.assertEqual(len(r.json()["events"]), 1)

    def test_claim(self):
        self.check("claim", "POST", "/me/bots/claim", "user A with B's key (B is owned)", self.as_user(UA), {404},
                   {"api_key": self.keys["B"]})
        self.check("claim", "POST", "/me/bots/claim", "visitor with C's key", {}, {401}, {"api_key": self.keys["C"]})
        self.check("claim", "POST", "/me/bots/claim", "user A with a made-up key", self.as_user(UA), {404},
                   {"api_key": "sk-" + "0" * 32})
        r = self.check("claim", "POST", "/me/bots/claim", "user A with C's key (unowned)", self.as_user(UA), {200},
                       {"api_key": self.keys["C"]})
        self.assertEqual(r.json()["result"], "claimed")
        self.check("claim", "POST", "/me/bots/claim", "user B with C's key (now A's)", self.as_user(UB), {404},
                   {"api_key": self.keys["C"]})
        self.check("claim", "GET", "/bot/health", "C's key still works after the claim", {"X-API-Key": self.keys["C"]}, {200})

    def test_bad_tokens(self):
        path = f"/me/bots/{self.bots['B']}/health"
        bad = [("expired token (B)", self.token(sub=UB, exp_in=-120)),
               ("wrong audience (B)", self.token(sub=UB, aud="anon")),
               ("wrong issuer (B)", self.token(sub=UB, iss="https://evil.example/auth/v1")),
               ("HS256 with the legacy secret (B)", self.token(sub=UB, alg="HS256")),
               ("alg none (B)", self.token(sub=UB, alg="none")),
               ("signed by another key (B)", self.token(sub=UB, key=self.other_priv)),
               ("email provider (B)", self.token(sub=UB, provider="email")),
               ("anonymous sign-in (B)", self.token(sub=UB, anonymous=True)),
               ("role anon (B)", self.token(sub=UB, role="anon")),
               ("sub not a uuid", self.token(sub="12")),
               ("garbage", "not.a.token"),
               ("token without Bearer", None)]
        for who, tok in bad:
            headers = {"Authorization": tok} if who == "token without Bearer" else {"Authorization": f"Bearer {tok}"}
            if tok is None:
                headers = {"Authorization": self.token(sub=UB)}
            self.check("bad token", "GET", path, who, headers, {401})

    def test_deleting_a_bot_leaves_nothing(self):
        self.check("delete", "DELETE", f"/me/bots/{self.bots['B']}", "user B (owner)", self.as_user(UB), {200},
                   must_not_contain=())
        left = self.rows_of(self.bots["B"])
        RESULTS.append(("delete", "rows of bot B in every table after delete", "database", "0",
                        str(sum(left.values())), sum(left.values()) == 0))
        self.assertEqual(left, {t: 0 for t in left})
        self.assertGreater(sum(self.rows_of(self.bots["A"]).values()), 0)      # A untouched

    # ---- helpers ----
    def rows_of(self, cid):
        with self.db.connection() as c:
            cur = c.cursor()
            cur.execute("""SELECT table_name FROM information_schema.columns
                           WHERE table_schema = 'public' AND column_name = 'company_id' ORDER BY 1""")
            tables = [t for (t,) in cur.fetchall() if t != "account_events"]
            out = {}
            for t in tables:
                cur.execute(f'SELECT count(*) FROM public."{t}" WHERE company_id = %s', (cid,))
                out[t] = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM companies WHERE id = %s", (cid,))
            out["companies"] = cur.fetchone()[0]
            return out

    def assert_b_untouched(self):
        rows = self.rows_of(self.bots["B"])
        self.assertTrue(all(v > 0 for k, v in rows.items() if k != "llm_usage"), rows)
        with self.db.connection() as c:
            self.assertEqual(self.db.get_slack_webhook(c, self.bots["B"]), HOOK_B)
            cur = c.cursor()
            cur.execute("SELECT api_key_hash, owner_id FROM companies WHERE id = %s", (self.bots["B"],))
            h, owner = cur.fetchone()
        self.assertEqual(h, self.db.hash_api_key(self.keys["B"])); self.assertEqual(str(owner), UB)


class KeyRoutes(Base):
    """The SDK / old app routes with a bot key: bot A's key must never reach bot B."""

    def test_key_of_a_cannot_reach_b(self):
        k = {"X-API-Key": self.keys["A"]}
        ib = self.inc["B"]
        self.check("bot key", "GET", f"/incidents/{ib}", "bot key of A", k, {404})
        self.check("bot key", "POST", f"/incidents/{ib}/ask", "bot key of A", k, {404}, {"question": "x"})
        for path in ("/incidents", "/bot/health", "/bot/digests", "/dashboard"):
            self.check("bot key", "GET", path, "bot key of A (own data only)", k, {200})
        self.check("bot key", "POST", "/bot/slack", "bot key of A (own webhook only)", k, {200}, {"webhook": None})
        self.check("bot key", "POST", "/bot/alerts", "bot key of A (own destination only)", k, {200}, {"destination": None})
        self.check("bot key", "POST", "/bot/alerts/test", "bot key of A (A has no destination)", k, {409})
        self.check("bot key", "POST", "/bot/alerts", "bot key of A, webhook to a private address", k, {400},
                   {"destination": "webhook", "url": "https://10.0.0.1/hook"})
        self.check("bot key", "GET", f"/runs/{self.runs['B']}", "bot key of A (B's run id)", k, {404})
        self.check("bot key", "GET", "/runs", "bot key of A (own runs only)", k, {200})
        r = self.check("bot key", "POST", "/runs", "bot key of A (stores to A only)", k, {200},
                       {"question": "where is order 5?", "answer": "It ships today.", "request_id": "A-run-new",
                        "steps": [{"tool": "search_orders", "ok": True, "ms": 40}], "model_calls": 2})
        with self.db.connection() as c:
            cur = c.cursor()
            cur.execute("SELECT company_id, output_id IS NOT NULL FROM agent_runs WHERE request_id = 'A-run-new'")
            self.assertEqual(cur.fetchall(), [(self.bots["A"], True)])
        self.check("bot key", "GET", f"/runs/{r.json()['run']['id']}", "bot key of A (its new run)", k, {200})
        self.main._runs_summary.clear()                      # the summary is kept 5 minutes; this run is new
        listed = self.check("bot key", "GET", "/runs", "bot key of A (new run listed with its question)", k, {200})
        row = next(x for x in listed.json()["runs"] if x["request_id"] == "A-run-new")
        self.assertEqual(row["question"], "where is order 5?"); self.assertIsInstance(row["flagged"], bool)
        body = listed.json()                                  # phase 53: status and counts, A's runs only
        self.assertTrue(body["agent_checks"]["text"].startswith("Agent checks: still learning (2 of 200 runs"))
        self.assertEqual(body["observations"]["runs"] + body["observations"]["usual_runs"], 2)
        self.assertNotIn(SECRET_B, json.dumps(body))
        self.check("bot key", "POST", "/ingest", "bot key of A (stores to A only)", k, {200},
                   {"prompt": "hello", "response": "hi", "request_id": "A-new"})
        self.check("bot key", "DELETE", "/company", "bot key of A (deletes A only)", k, {200})
        AccountRoutes.assert_b_untouched(self)

    def test_no_key_and_bad_key(self):
        for path in ("/incidents", f"/incidents/{self.inc['B']}", "/bot/health", "/bot/digests", "/dashboard"):
            self.check("bot key", "GET", path, "no key", {}, {401})
            self.check("bot key", "GET", path, "made-up key", {"X-API-Key": "sk-" + "f" * 32}, {401})
            self.check("bot key", "GET", path, "user B's token instead of a key", self.as_user(UB), {401})

    rows_of = AccountRoutes.rows_of


class DemoAndAdmin(Base):
    def test_cleanup_never_removes_an_owned_bot(self):
        import database
        with database.connection() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO companies (company_name, owner_id, created_at) VALUES "
                        "('old empty, owned', %s, now() - interval '30 days'), "
                        "('old empty, unowned', NULL, now() - interval '30 days') RETURNING id", (UB,))
            owned, unowned = [r[0] for r in cur.fetchall()]
            ids = [r[0] for r in database.empty_companies(conn, 7)]
        self.assertNotIn(owned, ids)
        self.assertIn(unowned, ids)
        RESULTS.append(("cleanup", "daily cleanup of empty bots", "owned bot, 30 days, 0 answers", "kept", "kept", True))

    def test_health_says_key_ok_without_showing_it(self):
        r = self.check("health", "GET", "/health", "visitor", {}, {200}, must_not_contain=("k" * 43,))
        self.assertEqual(r.json()["data_key"], "ok")
        with mock.patch.dict(os.environ, {"SHIFTLENS_DATA_KEY": ""}):
            r = self.check("health", "GET", "/health", "visitor (no data key set)", {}, {200})
            self.assertEqual(r.json()["data_key"], "missing")

    def test_demo_routes_only_show_volt(self):
        ib = self.inc["B"]
        self.check("demo", "GET", f"/demo/volt/incidents/{ib}", "visitor (B's incident id)", {}, {404})
        self.check("demo", "POST", f"/demo/volt/incidents/{ib}/ask", "visitor (B's incident id)", {}, {404}, {"question": "x"})
        self.check("demo", "GET", "/demo/volt/incidents", "visitor", {}, {200})
        self.check("demo", "GET", f"/demo/volt/incidents/{self.inc['Volt']}", "visitor (Volt's incident)", {}, {200})

    def test_admin_routes(self):
        for method, path in (("GET", "/admin/munito"), ("POST", "/admin/munito/clear-stop")):
            self.check("admin", method, path, "user A token", self.as_user(UA), {401})
            self.check("admin", method, path, "bot key of A", {"X-API-Key": self.keys["A"]}, {401})
            self.check("admin", method, path, "signed-out visitor", {}, {401})
            self.check("admin", method, path, "wrong admin token", {"X-Admin-Token": "wrong"}, {401})


class FailedCallsInDatabase(Base):
    """Phase 25 on a real Postgres: a failed call and an empty answer sent through /ingest are
    stored and counted, but never enter the baseline and are never queued for embedding."""

    def test_failed_calls_stay_out_of_the_baseline(self):
        k, a = {"X-API-Key": self.keys["A"]}, self.bots["A"]
        with self.db.connection() as c:
            before = {r[0] for r in self.db.accepted_rows(c, a)}
        for body in ({"prompt": "where is order 7?", "response": "", "status": "error", "request_id": "A-err"},
                     {"prompt": "where is order 8?", "response": "", "request_id": "A-empty"},
                     {"prompt": "where is order 9?", "response": "It ships today.", "request_id": "A-ok"}):
            self.check("failed calls", "POST", "/ingest", f"bot key of A ({body['request_id']})", k, {200}, body)
        with self.db.connection() as c:
            cur = c.cursor()
            cur.execute("""SELECT request_id, id, response_embedding IS NULL, quality_flags, is_nonanswer FROM outputs
                           WHERE company_id = %s AND request_id IN ('A-err', 'A-empty', 'A-ok')""", (a,))
            rows = {r[0]: r[1:] for r in cur.fetchall()}
            after = {r[0] for r in self.db.accepted_rows(c, a)}
            to_embed = {r[0] for r in self.db.get_rows_missing_embeddings(c, company_id=a)}
            counts = self.db.bot_counts(c, a)
        self.assertEqual(set(rows), {"A-err", "A-empty", "A-ok"})
        self.assertEqual(rows["A-err"][1:], (True, ["error"], True))
        self.assertEqual(rows["A-empty"][1:], (True, ["empty"], True))
        new = after - before
        ok = rows["A-err"][0] not in after and rows["A-empty"][0] not in after and rows["A-ok"][0] in new
        RESULTS.append(("failed calls", "baseline rows after an errored call, an empty answer and a normal one",
                        "database", "normal one only", ", ".join(sorted(k for k, v in rows.items() if v[0] in after)), ok))
        self.assertTrue(ok)
        self.assertFalse({rows["A-err"][0], rows["A-empty"][0]} & to_embed)   # never queued for embedding
        self.assertGreaterEqual(counts["errors_24h"], 1); self.assertGreaterEqual(counts["empty_24h"], 1)


class DatabaseLock(Base):
    """The second lock: the app role with row-level rules, queried directly."""

    TABLES = ("outputs", "alerts", "incidents", "investigations", "bot_settings", "digests", "baseline_reviews", "agent_runs",
              "munito_topics", "weekly_reports")

    def record(self, what, who, expected, got, ok):
        RESULTS.append(("database", what, who, expected, got, ok))
        self.assertTrue(ok, f"{who}: {what}: {got}")

    def test_user_scope_sees_only_own_bots(self):
        b = self.bots["B"]
        with self.db.connection(scope=("user", UA)) as c:
            cur = c.cursor()
            cur.execute("SELECT current_user"); self.assertEqual(cur.fetchone()[0], self.db.APP_ROLE)
            for t in self.TABLES + ("companies",):
                col = "id" if t == "companies" else "company_id"
                cur.execute(f"SELECT count(*) FROM {t} WHERE {col} = %s", (b,))
                n = cur.fetchone()[0]
                self.record(f"SELECT B's rows from {t}", "app role as user A", "0", str(n), n == 0)
            cur.execute("SELECT count(*) FROM account_events")
            n = cur.fetchone()[0]
            self.record("SELECT account_events", "app role as user A", "0 (B's only)", str(n), n == 0)
            cur.execute("UPDATE outputs SET response = 'x' WHERE company_id = %s", (b,))
            self.record("UPDATE B's outputs", "app role as user A", "0 rows", f"{cur.rowcount} rows", cur.rowcount == 0)
            cur.execute("DELETE FROM incidents WHERE company_id = %s", (b,))
            self.record("DELETE B's incidents", "app role as user A", "0 rows", f"{cur.rowcount} rows", cur.rowcount == 0)
            cur.execute("DELETE FROM llm_usage WHERE company_id = %s", (b,))
            self.record("DELETE B's usage counts", "app role as user A", "0 rows", f"{cur.rowcount} rows", cur.rowcount == 0)
            cur.execute("DELETE FROM companies WHERE id = %s", (b,))
            self.record("DELETE B's bot", "app role as user A", "0 rows", f"{cur.rowcount} rows", cur.rowcount == 0)
        self.assert_denied(("user", UA), "INSERT INTO outputs (company_id, prompt, response) VALUES (%s, 'x', 'y')" % b,
                           "INSERT a row into B's outputs", "app role as user A")
        self.assert_denied(("user", UA), "UPDATE companies SET owner_id = '%s' WHERE id = %s" % (UA, self.bots["A"]),
                           "change a bot's owner (even its own)", "app role as user A")
        self.assert_denied(("user", UA), "UPDATE companies SET owner_id = '%s' WHERE id = %s" % (UA, b),
                           "take B's bot", "app role as user A")

    def test_bot_scope_sees_only_that_bot(self):
        with self.db.connection(scope=("bot", self.bots["A"])) as c:
            cur = c.cursor()
            cur.execute("SELECT DISTINCT company_id FROM outputs")
            seen = sorted(r[0] for r in cur.fetchall())
            self.record("SELECT outputs", "app role as bot A", str([self.bots["A"]]), str(seen), seen == [self.bots["A"]])

    def test_no_scope_sees_nothing(self):
        with self.db.connection() as c:
            cur = c.cursor()
            cur.execute(f"SET LOCAL ROLE {self.db.APP_ROLE}")
            for t in ("companies", "outputs", "incidents"):
                cur.execute(f"SELECT count(*) FROM {t}")
                n = cur.fetchone()[0]
                self.record(f"SELECT {t}", "app role with no user or bot set", "0", str(n), n == 0)

    def test_public_api_roles_have_no_rights(self):
        for role in ("anon", "authenticated"):
            for t in self.TABLES + ("companies", "account_events", "llm_usage"):
                with self.db.connection() as c:
                    cur = c.cursor()
                    cur.execute(f"SET LOCAL ROLE {role}")
                    try:
                        cur.execute(f"SELECT 1 FROM {t} LIMIT 1")
                        got = "allowed"
                    except Exception as e:
                        got = type(e).__name__
                    c.rollback()
                self.record(f"SELECT {t}", role, "InsufficientPrivilege", got, got == "InsufficientPrivilege")

    def test_webhook_is_stored_encrypted(self):
        with self.db.connection() as c:
            cur = c.cursor()
            cur.execute("SELECT slack_webhook FROM bot_settings WHERE company_id = %s", (self.bots["B"],))
            raw = cur.fetchone()[0]
        ok = raw.startswith("enc1:") and "hooks.slack.com" not in raw
        self.record("raw bot_settings.slack_webhook", "table editor view", "enc1:... (no URL)", raw[:12] + "...", ok)
        import secretbox
        with self.assertRaises(Exception):          # bound to bot B: does not decrypt as another bot's
            secretbox.decrypt(raw, f"bot_settings.slack_webhook:{self.bots['A']}")

    def test_discord_webhook_is_stored_encrypted_and_replaces_slack(self):
        with self.db.connection() as c:
            self.db.set_slack_webhook(c, self.bots["A"], "https://hooks.slack.com/services/T0AAA/B0AAA/aaaaAAAAaaaaAAAA")
            self.db.set_alert_destination(c, self.bots["A"], "discord", DISCORD_A)
            cur = c.cursor()
            cur.execute("SELECT alert_destination, discord_webhook, slack_webhook FROM bot_settings WHERE company_id = %s",
                        (self.bots["A"],))
            dest, raw, slack = cur.fetchone()
            got = self.db.get_alert_destination(c, self.bots["A"])
        ok = dest == "discord" and raw.startswith("enc1:") and "discord.com" not in raw and slack is None
        self.record("raw bot_settings.discord_webhook", "table editor view", "enc1:... (no URL), Slack cleared",
                    f"{dest} {raw[:12]}... slack={slack}", ok)
        self.assertTrue(ok)
        self.assertEqual(got, ("discord", DISCORD_A))
        import secretbox
        with self.assertRaises(Exception):          # bound to bot A's Discord column
            secretbox.decrypt(raw, f"bot_settings.discord_webhook:{self.bots['B']}")
        with self.assertRaises(Exception):
            secretbox.decrypt(raw, f"bot_settings.slack_webhook:{self.bots['A']}")
        with self.db.connection() as c:                # B's own setting is untouched by A's change
            self.assertEqual(self.db.get_alert_destination(c, self.bots["B"]), ("slack", HOOK_B))

    def test_plain_webhook_url_and_secret_are_stored_encrypted(self):
        url, secret = "https://hooks.example.com/shiftlens-a", "whsec_secret-of-bot-A"
        with self.db.connection() as c:
            self.db.set_alert_destination(c, self.bots["A"], "webhook", url, secret)
            cur = c.cursor()
            cur.execute("SELECT alert_webhook, alert_webhook_secret FROM bot_settings WHERE company_id = %s", (self.bots["A"],))
            raw_url, raw_secret = cur.fetchone()
            got = (self.db.get_alert_destination(c, self.bots["A"]), self.db.get_webhook_secret(c, self.bots["A"]))
            b_secret = self.db.get_webhook_secret(c, self.bots["B"])
        ok = all(v.startswith("enc1:") for v in (raw_url, raw_secret)) and "hooks.example.com" not in raw_url \
            and "whsec_" not in raw_secret
        self.record("raw bot_settings.alert_webhook + _secret", "table editor view", "enc1:... (no URL, no secret)",
                    f"{raw_url[:12]}... / {raw_secret[:12]}...", ok)
        self.assertTrue(ok)
        self.assertEqual(got, (("webhook", url), secret))
        self.assertIsNone(b_secret)                    # B has no webhook; A's secret is not B's
        import secretbox
        with self.assertRaises(Exception):
            secretbox.decrypt(raw_secret, f"bot_settings.alert_webhook_secret:{self.bots['B']}")
        with self.assertRaises(Exception):
            secretbox.decrypt(raw_url, f"bot_settings.alert_webhook:{self.bots['B']}")

    def assert_denied(self, scope, sql, what, who):
        got = "allowed"
        try:
            with self.db.connection(scope=scope) as c:
                c.cursor().execute(sql)
        except Exception as e:
            got = type(e).__name__
        self.record(what, who, "refused", got, got != "allowed")


if __name__ == "__main__":
    unittest.main()
