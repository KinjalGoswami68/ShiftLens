"""The run watch reads runs the same way from Postgres (pg_store.PgStore, the server) as from
the local store (SqliteStore): the same scripted agent streams, stored at the same simulated times,
give the same signals at the same runs. Needs TEST_DATABASE_URL pointing at a throwaway Postgres on
localhost (CI: the tests job's Postgres service); skipped without it."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "sdk"), str(ROOT / "scripts")]

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")
LOCAL = (urlparse(TEST_DB).hostname or "") in ("localhost", "127.0.0.1")


def setUpModule():
    if not TEST_DB or not LOCAL:
        raise unittest.SkipTest("TEST_DATABASE_URL (a throwaway Postgres on localhost) is not set")


class RunWatchOnPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = mock.patch.dict(os.environ, {"DATABASE_URL": TEST_DB})
        cls.env.start()
        import agent_scorecard as sc
        import agent_sim
        import database
        from shiftlens.engine import runwatch
        global PgStore
        from pg_store import PgStore
        cls.sc, cls.sim, cls.db, cls.rw = sc, agent_sim, database, runwatch
        database.create_tables()
        cls.rec = agent_sim.Recorder()

    @classmethod
    def tearDownClass(cls):
        cls.rec.close()
        cls.env.stop()

    def replay_postgres(self, runs, ts):
        clock = {"t": ts[0]}
        hits = []
        self.rw.forget()
        with self.db.connection() as conn:
            cid = self.db.register_company(conn, "runwatch parity")["company_id"]
            try:
                cur = conn.cursor()
                for i, (r, t) in enumerate(zip(runs, ts)):
                    clock["t"] = t
                    run = {"request_id": f"rw-{i}", "status": r.get("status", "ok"), "model_calls": 1,
                           "steps_count": len(r.get("steps") or []), "failed_steps": 0, "max_repeat": 0,
                           "prompt_version": r.get("prompt_version"), "model_version": r.get("model_version"),
                           "tools_version": r.get("tools_version"), "duration_ms": r.get("duration_ms"),
                           "steps": [[s["tool"], s.get("ok"), s.get("ms"), s.get("status_source") or "exact", s.get("args_hash")]
                                     for s in (r.get("steps") or [])]}
                    rid = self.db.save_run(conn, cid, None, run)
                    cur.execute("UPDATE agent_runs SET created_at = %s WHERE id = %s", (t, rid))
                    store = PgStore(conn, clock=lambda: clock["t"])      # a new one per request, as on the server
                    for mode, s in self.rw.after_run(store, cid, now=t):
                        hits.append((i, mode, s["kind"], s["tool"]))
            finally:
                cur.execute("DELETE FROM companies WHERE id = %s", (cid,))
        self.rw.forget()
        return hits

    def test_same_signals_as_the_local_store(self):
        sc = self.sc
        for case in ("quiet_version_bump", "dropped_tool", "loop", "failure_jump", "new_tool"):
            with self.subTest(case=case):
                runs = self.sim.stream(case, 1, 300, sc.AFTER, self.rec, agent="volt")
                ts = sc.times(300, sc.AFTER, 5)
                local = sc.replay(runs, ts)
                self.assertEqual(self.replay_postgres(runs, ts), local)
                if case != "quiet_version_bump":
                    self.assertTrue(local, "the scripted change should raise a signal")

    def test_a_loop_opens_one_agent_incident_on_postgres(self):
        """The server's path: PgStore, runwatch.incident_reasons, pipeline.incident_step."""
        from shiftlens.engine import pipeline
        sc = self.sc
        runs = self.sim.stream("loop", 1, 300, sc.AFTER, self.rec, agent="volt")
        ts = sc.times(300, 5, sc.AFTER, 1)
        clock = {"t": ts[0]}
        self.rw.forget()
        with self.db.connection() as conn:
            cid = self.db.register_company(conn, "runwatch incident")["company_id"]
            try:
                cur = conn.cursor()
                opened = []
                for i, (r, t) in enumerate(zip(runs, ts)):
                    clock["t"] = t
                    rid = self.db.save_run(conn, cid, None, self._row(r, i))
                    cur.execute("UPDATE agent_runs SET created_at = %s WHERE id = %s", (t, rid))
                    store = PgStore(conn, clock=lambda: clock["t"])
                    reasons, opens = self.rw.incident_reasons(store, cid, now=t)
                    actions, inc = pipeline.incident_step(store, cid, set(), bool(reasons), quality_only=True, now=t,
                                                          log=lambda *a: None, agent=(reasons, opens))
                    if "open" in actions:
                        opened.append((i, inc))
                self.assertEqual(len(opened), 1)
                i, inc = opened[0]
                self.assertGreaterEqual(i, 300)
                self.assertEqual(inc["severity"], 2)
                self.assertTrue(any(r.startswith("agent runs: ") and "same arguments" in r for r in inc["reasons"]))
                self.assertTrue(pipeline.agent_only(inc))
                cur.execute("SELECT count(*) FROM alerts WHERE company_id = %s AND alert_type = 'agent_run' "
                            "AND message LIKE '[loop:-] %%'", (cid,))
                self.assertGreaterEqual(cur.fetchone()[0], 1)
                self.assertTrue(store.agent_alert_since(cid, "[loop:-]"))
                self.assertFalse(store.agent_alert_since(cid, "[tool_new:escalate_to_human]"))
            finally:
                cur.execute("DELETE FROM alerts WHERE company_id = %s", (cid,))
                cur.execute("DELETE FROM incidents WHERE company_id = %s", (cid,))
                cur.execute("DELETE FROM companies WHERE id = %s", (cid,))
        self.rw.forget()

    @staticmethod
    def _row(r, i):
        return {"request_id": f"rw-{i}", "status": r.get("status", "ok"), "model_calls": 1,
                "steps_count": len(r.get("steps") or []), "failed_steps": 0, "max_repeat": 0,
                "prompt_version": r.get("prompt_version"), "model_version": r.get("model_version"),
                "tools_version": r.get("tools_version"), "duration_ms": r.get("duration_ms"),
                "steps": [[s["tool"], s.get("ok"), s.get("ms"), s.get("status_source") or "exact", s.get("args_hash")]
                          for s in (r.get("steps") or [])]}

    def test_rows_before_a_run_and_older_than(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2027, 1, 4, 3, 30, tzinfo=timezone.utc)
        with self.db.connection() as conn:
            cid = self.db.register_company(conn, "runwatch rows")["company_id"]
            other = self.db.register_company(conn, "runwatch other")["company_id"]
            try:
                cur = conn.cursor()
                ids = []
                for i in range(5):
                    for c in (cid, other):
                        rid = self.db.save_run(conn, c, None, {"request_id": f"r{i}", "status": "ok", "model_calls": 1,
                                                               "steps_count": 0, "failed_steps": 0, "max_repeat": 0,
                                                               "steps": []})
                        cur.execute("UPDATE agent_runs SET created_at = %s WHERE id = %s", (t0 + timedelta(hours=i), rid))
                        if c == cid:
                            ids.append(rid)
                store = PgStore(conn, clock=lambda: t0 + timedelta(hours=4))
                self.assertEqual([r["id"] for r in store.run_rows(cid, 10)], ids[::-1])
                self.assertEqual([r["id"] for r in store.run_rows(cid, 10, older_than_hours=2)], ids[:3][::-1])
                self.assertEqual([r["id"] for r in store.run_rows(cid, 2, before_id=ids[3])], [ids[2], ids[1]])
                self.assertEqual(store.run_rows(other, 10, before_id=ids[3]), [])    # another bot's run id: nothing
                self.assertEqual(store.run_span(cid), (5, t0))
            finally:
                cur.execute("DELETE FROM companies WHERE id = ANY(%s)", ([cid, other],))


if __name__ == "__main__":
    unittest.main()
