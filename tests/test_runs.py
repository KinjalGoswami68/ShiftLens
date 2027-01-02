"""Phase 25 B1: POST /runs and the run summary. The final answer goes through the same path as
POST /ingest (_ingest_core), and the run is stored inside that transaction. Database faked
(the real-database and isolation part is in test_isolation.py)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

STEPS = [{"tool": "search_orders", "ok": True, "ms": 120, "args_hash": "a1"},
         {"tool": "search_orders", "ok": False, "ms": 30, "args_hash": "a1"},
         {"tool": "search_orders", "ok": True, "ms": 110, "args_hash": "a1"},
         {"tool": "get_refund_policy", "ok": None, "ms": 80, "status_source": "guessed"}]


class Runs(unittest.TestCase):
    def setUp(self):
        self.core, self.runs = [], []

        def fake_core(company, data, after_save=None, after_run=None):
            self.core.append(data)
            self.watch = after_run
            out = {"status": "ready", "id": 7, "request_id": data.request_id}
            if after_save:
                out["run"] = after_save("conn", 7)
            return out
        for p in (mock.patch.object(main, "_authenticate", lambda key: {"id": 41, "company_name": "Agent bot"}),
                  mock.patch.object(main, "_ingest_core", fake_core),
                  mock.patch.object(main, "save_run", lambda conn, cid, oid, run: self.runs.append((cid, oid, run)) or 99)):
            p.start(); self.addCleanup(p.stop)
        self.c = TestClient(main.app)
        self.h = {"X-API-Key": "sk-x"}

    def post(self, **body):
        return self.c.post("/runs", json={"question": "Where is order A1?", **body}, headers=self.h)

    def test_run_is_stored_with_its_answer(self):
        r = self.post(answer="It ships tomorrow.", steps=STEPS, model_calls=3, duration_ms=2400,
                      prompt_version="v1", model_version="m", tools_version="t-3f2a", request_id="run-1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["run"], {"id": 99, "steps": 4, "failed_steps": 1, "max_repeat": 3})
        ans = self.core[0]
        self.assertEqual((ans.prompt, ans.response, ans.request_id, ans.status, ans.latency_ms, ans.prompt_version),
                         ("Where is order A1?", "It ships tomorrow.", "run-1", "ok", 2400, "v1"))
        cid, oid, run = self.runs[0]
        self.assertEqual((cid, oid), (41, 7))
        self.assertEqual(run["steps"][0], ["search_orders", True, 120, "exact", "a1"])
        self.assertEqual(run["steps"][3], ["get_refund_policy", None, 80, "guessed", None])
        self.assertEqual((run["tools_version"], run["model_calls"], run["status"]), ("t-3f2a", 3, "ok"))
        self.assertTrue(callable(self.watch))         # the agent checks run after the run is stored (phase 53)

    def test_failed_run_with_empty_answer(self):
        r = self.post(answer="", status="error", steps=[{"tool": "create_ticket", "ok": False}])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.core[0].status, "error"); self.assertEqual(self.core[0].response, "")
        self.assertTrue(self.core[0].request_id.startswith("run-"))         # made by the server

    def test_no_tool_arguments_or_results_are_accepted(self):
        r = self.post(answer="x", steps=[{"tool": "search_orders", "ok": True, "arguments": {"order": "A1"},
                                          "result": "Rahul, 22 MG Road"}])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.runs[0][2]["steps"], [["search_orders", True, None, "exact", None]])
        self.assertNotIn("Rahul", repr(self.runs)); self.assertNotIn("A1", repr(self.runs[0][2]["steps"]))

    def test_validation(self):
        bad = [dict(steps=[{"tool": "t"}] * 101), dict(steps=[{"tool": ""}]), dict(steps=[{"tool": "t", "ms": -1}]),
               dict(steps=[{"tool": "t", "args_hash": "not a hash!"}]), dict(status="maybe"),
               dict(steps=[{"tool": "t", "status_source": "made-up"}]), dict(model_calls=-1)]
        for b in bad:
            self.assertEqual(self.post(answer="x", **b).status_code, 422, b)
        self.assertEqual(self.c.post("/runs", json={"question": "", "answer": "x"}, headers=self.h).status_code, 422)
        self.assertEqual(self.c.post("/runs", json={"question": "q"}).status_code, 401)
        self.assertEqual(self.core, [])

    def test_summary(self):
        S = main.RunStep
        self.assertEqual(main.run_summary([]), (0, 0))
        self.assertEqual(main.run_summary([S(tool="a"), S(tool="a"), S(tool="b", ok=False)]), (1, 2))
        self.assertEqual(main.run_summary([S(tool="a", args_hash="x"), S(tool="a", args_hash="y")]), (0, 1))


if __name__ == "__main__":
    unittest.main()
