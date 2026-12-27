"""Phase 25: failed calls and empty answers are stored and counted, but never embedded, never
compared with the baseline, never part of it, and never spot-checked. Normal answers are
unchanged. Database and model are fakes (the real-database part is in test_isolation.py)."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
import quality  # noqa: E402


class FakeConn:
    def __enter__(self): return self
    def __exit__(self, *a): return False


class Ingest(unittest.TestCase):
    # the fake store (this test case): only what the pipeline calls in these tests
    def output_exists(self, cid, request_id): return False
    def save_output(self, cid, **kw): return self.saved.append(kw) or 7
    def save_alert(self, *a, **k): return None

    def setUp(self):
        self.saved, self.embedded, self.steps, self.spot = [], [], [], []
        vec = [1.0] + [0.0] * 383
        state = {"state": "ready", "baseline": [vec], "threshold": 0.5, "dist_cusum": mock.Mock(update=lambda d: (False, 0.0)),
                 "rate_cusum": mock.Mock(update=lambda x: False)}
        patches = [
            mock.patch.object(main, "_authenticate", lambda key: {"id": 41, "company_name": "Acme bot"}),
            # phase 28: the per-answer steps run in shiftlens.engine.pipeline through a store
            mock.patch.object(main, "connection", lambda *a, **k: FakeConn()),
            mock.patch.object(main, "PgStore", lambda conn: self),
            mock.patch.object(main.engine, "get_state", lambda store, cid, **k: state),
            mock.patch.object(main, "_public_state", lambda st: {}),
            mock.patch.object(main, "embed", lambda texts: self.embedded.append(texts) or [vec, vec]),
            mock.patch.object(main.engine, "knn_distance", lambda base, v: 0.1),
            mock.patch.object(main.engine, "check_new_version", lambda *a: None),
            mock.patch.object(main.engine, "incident_step", lambda store, cid, alarms, signal, quality_only=False, **k:
                              self.steps.append(signal) or ([], None)),
            mock.patch.object(main.spotcheck, "sampled", lambda *a: True),
            mock.patch.object(main.spotcheck, "submit", lambda *a: self.spot.append(a)),
            mock.patch.object(main.munito_coverage, "wanted", lambda *a: False),
        ]
        for p in patches:
            p.start(); self.addCleanup(p.stop)
        self.c = TestClient(main.app)

    def ingest(self, **body):
        return self.c.post("/ingest", json={"prompt": "Where is my order?", **body}, headers={"X-API-Key": "sk-x"})

    def test_errored_call_is_stored_without_embedding(self):
        r = self.ingest(response="", status="error", request_id="call-1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["quality_flags"], ["error"])
        self.assertIsNone(r.json()["distance"]); self.assertFalse(r.json()["is_anomaly"])
        self.assertEqual(self.embedded, [])                         # never embedded
        row = self.saved[0]
        self.assertIsNone(row["prompt_embedding"]); self.assertIsNone(row["response_embedding"])
        self.assertIsNone(row["similarity"]); self.assertEqual(row["is_anomaly"], 0)
        self.assertEqual(row["meta"]["status"], "error"); self.assertTrue(row["meta"]["is_nonanswer"])
        self.assertEqual(self.steps, [True])                        # counts for the incident rules
        self.assertEqual(self.spot, [])                             # never spot-checked

    def test_timeout_with_error_text_is_a_failed_call_too(self):
        r = self.ingest(response="Request timed out after 30 s", status="timeout")
        self.assertEqual(r.status_code, 200)
        self.assertIn("error", r.json()["quality_flags"])
        self.assertEqual(self.embedded, []); self.assertIsNone(self.saved[0]["response_embedding"])

    def test_empty_answer_is_stored_and_flagged_empty(self):
        for body in ({"response": ""}, {"response": "   \n "}, {"response": "", "status": "ok"}):
            self.saved.clear()
            r = self.ingest(**body)
            self.assertEqual(r.status_code, 200, body)
            self.assertEqual(r.json()["quality_flags"], ["empty"])
            self.assertIsNone(self.saved[0]["response_embedding"])
        self.assertEqual(self.embedded, [])

    def test_normal_answer_is_unchanged(self):
        r = self.ingest(response="It ships tomorrow from our Pune warehouse.", status="ok")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.embedded), 1)
        self.assertEqual(r.json()["distance"], 0.1)
        self.assertIsNotNone(self.saved[0]["response_embedding"])
        self.assertEqual(len(self.spot), 1)

    def test_prompt_is_still_required(self):
        self.assertEqual(self.ingest(prompt="", response="x").status_code, 400)


class QualityFlags(unittest.TestCase):
    def test_empty_vs_error(self):
        self.assertEqual(quality.check("q", "", None, None), ["empty"])
        self.assertEqual(quality.check("q", "", None, "ok"), ["empty"])
        for s in ("error", "timeout", "failed", "failure", "ERROR"):
            self.assertEqual(quality.check("q", "", None, s), ["error"], s)

    def test_rates_count_them(self):
        window = [["error"]] * 3 + [["empty"]] * 3 + [[]] * 4
        reasons = quality.rate_reasons(window)
        self.assertTrue(any("errors (3 of 10)" in r for r in reasons), reasons)
        self.assertTrue(any("empty answers (3 of 10)" in r for r in reasons), reasons)


class BaselineQueries(unittest.TestCase):
    """The SQL that picks baseline rows and rows to embed names the failed calls (the real
    database check is test_isolation.FailedCallsInDatabase)."""

    def test_queries_exclude_failed_calls(self):
        import inspect
        import database
        for fn in (database.accepted_rows, database.get_baseline_outputs, database.get_rows_missing_embeddings):
            src = inspect.getsource(fn)
            self.assertIn("btrim(coalesce(response, '')) <> ''", src, fn.__name__)
            self.assertIn("NOT IN ('error', 'timeout', 'failed', 'failure')", src, fn.__name__)


if __name__ == "__main__":
    unittest.main()
