"""Phase 53 (agent C1 + D): the run checks (shiftlens.engine.runchecks), the agent simulator
(scripts/agent_sim.py) and the scorecard replay (scripts/agent_scorecard.py).

Parity: the same scripted runs go through shiftlens.run() (what the scorecard uses), the OpenAI
Agents SDK (its ScriptedModel), LangGraph (LangChain's fake chat model) and plain auto() on the
OpenAI library (a MockTransport); the run checks must see the same facts from each. Each framework
part is skipped when its library is not installed (the adapters job installs them all and sets
SHIFTLENS_REQUIRE_LIBS=1). No key, no network, no cost."""
import importlib
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "scripts"))

import agent_scorecard  # noqa: E402
import agent_sim  # noqa: E402
from shiftlens.engine import runchecks as rc  # noqa: E402

REQUIRE = os.environ.get("SHIFTLENS_REQUIRE_LIBS") == "1"


def run(*steps, rid=None, versions=("v1", "m", "t1")):
    """A run from (tool, ok, hash) steps."""
    return {"id": rid, "prompt_version": versions[0], "model_version": versions[1], "tools_version": versions[2],
            "steps": [{"tool": t, "ok": ok, "args_hash": h} for t, ok, h in steps]}


class Tests(unittest.TestCase):
    def test_exact_tests_match_known_values(self):
        # scipy.stats.fisher_exact / mannwhitneyu(method="asymptotic") on the same tables
        self.assertAlmostEqual(rc.fisher_more(3, 30, 1, 200), 0.007390243888481231, places=12)
        self.assertAlmostEqual(rc.fisher_fewer(5, 30, 100, 200), 0.0004133541586629938, places=12)
        rng = random.Random(1)
        a = [rng.randint(1, 4) for _ in range(30)]
        b = [rng.randint(1, 3) for _ in range(200)]
        self.assertAlmostEqual(rc.mann_whitney_more(a, b), 0.0738656656140857, places=10)
        self.assertEqual(rc.fisher_more(0, 30, 0, 200), 1.0)

    def test_facts_and_the_loop_rule(self):
        f = rc.facts(run(("search", True, "h1"), ("search", True, "h1"), ("search", True, "h1"), ("refund", False, "h2")))
        self.assertEqual((f["tools"], f["failed_tools"], f["steps"], f["loop"]), ({"search", "refund"}, {"refund"}, 4, True))
        # retries right after the same call failed are not a loop
        self.assertFalse(rc.facts(run(("search", False, "h1"), ("search", False, "h1"), ("search", True, "h1")))["loop"])
        # but calling it again after it worked is
        self.assertTrue(rc.facts(run(("search", False, "h1"), ("search", True, "h1"), ("search", True, "h1"),
                                     ("search", True, "h1")))["loop"])
        self.assertFalse(rc.facts(run(("search", True, "h1"), ("search", True, "h2"), ("search", True, "h3")))["loop"])
        # a stored run's steps are lists [tool, ok, ms, source, hash]
        stored = {"id": 5, "steps": [["search", True, 10, "exact", "h"]] * 3}
        self.assertEqual(rc.facts(stored)["loop"], True)

    def test_too_few_normal_runs_means_no_check(self):
        self.assertEqual(rc.check([run(("search", True, "h"))] * (rc.MIN_BASELINE_RUNS - 1), [run()] * 30), [])

    def test_each_kind_of_signal(self):
        rng = random.Random(3)
        base = [run(("search", True, f"a{i}"), *([("refund", True, "r")] if rng.random() < 0.3 else []), rid=i)
                for i in range(200)]
        def fired(window, alpha=0.001):
            return {(s["kind"], s["tool"]) for s in rc.signals(rc.check(base, window), alpha)}
        self.assertEqual(fired(base[-30:]), set())
        self.assertIn(("tool_dropped", "search"), fired([run(rid=1000 + i) for i in range(30)]))
        self.assertIn(("tool_new", "escalate"), fired([run(("search", True, "x"), ("escalate", True, "e")) for _ in range(30)]))
        self.assertIn(("loop", None), fired([run(*[("search", True, "same")] * 3) for _ in range(30)]))
        self.assertIn(("failures_up", "search"), fired([run(("search", False, "x"), ("search", True, "x")) for _ in range(30)]))
        self.assertIn(("more_steps", None), fired([run(("search", True, "a"), ("search", True, "b"), ("search", True, "c"))
                                                   for _ in range(30)]))

    def test_a_small_change_is_not_a_signal_even_if_significant(self):
        base = [run(("search", True, "h"), rid=i) for i in range(1000)]
        window = [run(("search", True, "h")) for _ in range(900)] + [run() for _ in range(100)]   # 100% -> 90%
        cands = [s for s in rc.check(base, window) if s["kind"] == "tool_dropped"]
        self.assertLess(cands[0]["p"], 1e-10)
        self.assertFalse(cands[0]["big_enough"])
        self.assertEqual(rc.signals(cands, 0.001), [])

    def test_the_cut_off_is_split_over_the_tools_tested(self):
        s = {"kind": "tool_dropped", "tool": "x", "p": 0.0004, "tests": 3, "big_enough": True}
        self.assertEqual(rc.signals([s], 0.001), [])                 # 0.0004 > 0.001 / 3
        self.assertEqual(rc.signals([{**s, "tests": 2}], 0.001), [{**s, "tests": 2}])

    def test_signals_carry_before_after_and_example_runs(self):
        base = [run(("search", True, f"a{i}"), rid=i) for i in range(100)]
        win = [run(rid=500 + i) for i in range(20)]
        s = next(x for x in rc.check(base, win) if x["kind"] == "tool_dropped")
        self.assertEqual((s["before"], s["after"], s["examples"]), (1.0, 0.0, [500, 501, 502]))

    def test_simulator_uses_the_real_recorder(self):
        runs = agent_sim.stream("loop", 1, before=40, after=20)
        self.assertEqual(len(runs), 60)
        self.assertEqual(runs[0]["_kind"], "run")
        for r in runs:
            for st in r["steps"]:
                self.assertEqual(set(st), {"tool", "ok", "ms", "status_source", "args_hash"})
                self.assertRegex(st["args_hash"], r"^[A-Za-z0-9_-]{22}$")
        self.assertNotIn('"order"', json.dumps(runs))                 # arguments are never sent, only hashed
        self.assertEqual({r["model_version"] for r in runs[40:]}, {"model-b"})
        self.assertEqual(agent_sim.stream("loop", 1, before=40, after=20)[5]["steps"][0]["tool"], runs[5]["steps"][0]["tool"])

    def test_scorecard_replay_on_one_seed(self):
        """Through the production run path (store, run watch, incident step) with the simulated clock:
        a quiet stream opens nothing, a loop opens one incident with a loop reason, and at 20 runs a day
        the same lasting change still makes one incident (the episode rule), not one per firing."""
        sc = agent_scorecard
        rec = agent_sim.Recorder()
        try:
            quiet = agent_sim.stream("quiet", 1, 300, 100, rec)
            loop = agent_sim.stream("loop", 1, 300, 100, rec)
            slow = agent_sim.stream("dropped_tool", 3, 200, 100, rec)
        finally:
            rec.close()
        _s, joined, opened, msgs = sc.replay(quiet, sc.times(300, 5, 100, 1))
        self.assertEqual((opened, msgs), ({}, []))
        _s, joined, opened, msgs = sc.replay(loop, sc.times(300, 5, 100, 1))
        self.assertEqual(len(opened), 1)
        self.assertGreaterEqual(min(opened.values()), 300)
        self.assertIn("loop", {k for _i, _iid, k, _t in joined})
        self.assertEqual([a for _i, a in msgs][:1], ["open"])
        signals, joined, opened, msgs = sc.replay(slow, sc.times(200, 72, 100, 72))
        fired = {i for i, _m, k, _t in signals if k == "tool_dropped"}
        self.assertGreaterEqual(len(fired), 3)                 # it fires every 10 runs (12 hours apart)...
        self.assertEqual(len(opened), 1)                       # ...but opens one incident
        self.assertLessEqual(sum(1 for _i, a in msgs if a == "open"), 1)

    def test_learning_rule_and_status(self):
        """The everyday check waits for LEARN_RUNS runs and LEARN_HOURS hours; the status says how far."""
        from datetime import timedelta
        from shiftlens.engine import runwatch
        from shiftlens.engine.sqlite_store import SqliteStore
        clock = {"t": agent_scorecard.START}
        store = SqliteStore(":memory:", clock=lambda: clock["t"], log=lambda *a: None)
        bot = store.create_bot("b")
        runwatch.forget()
        self.assertEqual(runwatch.status_text(runwatch.status(store, bot, clock["t"])), "Agent checks: no runs yet.")
        for i in range(83):                                    # 83 runs over about 5 hours
            clock["t"] = agent_scorecard.START + timedelta(minutes=4 * i)
            store.save_run(bot, None, {"request_id": f"r{i}", "steps": [{"tool": "search", "ok": True, "args_hash": str(i)}]})
        st = runwatch.status(store, bot, clock["t"])
        self.assertEqual((st["state"], st["runs"], st["version_check"]), ("learning", 83, True))
        self.assertEqual(runwatch.status_text(st), "Agent checks: still learning (83 of 200 runs, 5 of 12 hours); "
                                                   "version changes are already checked.")
        few = runwatch.status_text(dict(st, runs=20, hours=14.0, version_check=False))
        self.assertEqual(few, "Agent checks: still learning (20 of 200 runs, 12 of 12 hours); version changes are "
                              "checked from 30 runs over 2 hours.")
        for i in range(83, 260):                               # 260 runs, but under 12 hours: still learning
            clock["t"] = agent_scorecard.START + timedelta(minutes=2 * i)
            store.save_run(bot, None, {"request_id": f"r{i}", "steps": [{"tool": "search", "ok": True, "args_hash": str(i)}]})
        self.assertEqual(runwatch.status(store, bot, clock["t"])["state"], "learning")
        clock["t"] = agent_scorecard.START + timedelta(hours=12)
        self.assertEqual(runwatch.status(store, bot, clock["t"])["state"], "ready")
        self.assertEqual(runwatch.status_text(runwatch.status(store, bot, clock["t"])),
                         "Agent checks: on (tool dropped, new tool, repeated calls).")

    def test_observations_are_counts_with_rates_only_from_10_runs(self):
        from datetime import timedelta
        from shiftlens.engine import runwatch
        from shiftlens.engine.sqlite_store import SqliteStore
        t0 = agent_scorecard.START
        clock = {"t": t0}
        store = SqliteStore(":memory:", clock=lambda: clock["t"], log=lambda *a: None)
        bot = store.create_bot("b")
        def put(i, steps):
            store.save_run(bot, None, {"request_id": f"r{i}", "steps": steps})
        for i in range(40):                                    # the day before: search always, rarely failing
            clock["t"] = t0 + timedelta(minutes=10 * i)
            put(i, [{"tool": "search", "ok": i % 20 != 0}])
        for i in range(12):                                    # the last 24 hours: 12 searches, 5 failed; 3 tickets
            clock["t"] = t0 + timedelta(hours=30, minutes=10 * i)
            put(100 + i, [{"tool": "search", "ok": i >= 5}] + ([{"tool": "ticket", "ok": True}] if i < 3 else []))
        obs = runwatch.observations(store, bot, clock["t"])
        self.assertEqual((obs["runs"], obs["usual_runs"]), (12, 40))
        lines = runwatch.observation_lines(obs)
        self.assertEqual(lines[0], "Last 24 hours: 12 runs; usually = the 40 runs before that.")
        self.assertEqual(lines[1], "search: used in 12 of 12 runs (100%), failed in 5 of 12 (42%); "
                                   "usually 40 of 40 runs (100%), failed in 2 of 40 (5%).")
        self.assertEqual(lines[2], "ticket: used in 3 of 12 runs, failed in 0 of 3; usually 0 of 40 runs.")   # under 10: no rate
        self.assertEqual(lines[-1], "Counts, not checks: small differences can be chance.")
        store.conn.close()

    def test_runwatch_time_rules(self):
        """Runs younger than the delay are not normal runs yet; the version check needs a full group."""
        from datetime import timedelta
        from shiftlens.engine import runwatch
        from shiftlens.engine.sqlite_store import SqliteStore
        clock = {"t": agent_scorecard.START}
        store = SqliteStore(":memory:", clock=lambda: clock["t"], log=lambda *a: None)
        bot = store.create_bot("b")
        runwatch.forget()
        for i in range(60):                                   # 60 runs in one hour: nothing is old enough
            clock["t"] = agent_scorecard.START + timedelta(minutes=i)
            store.save_run(bot, None, {"request_id": f"r{i}", "steps": [{"tool": "search", "ok": True, "args_hash": str(i)}]})
            self.assertEqual(runwatch.after_run(store, bot, now=clock["t"]), [])
        self.assertEqual(len(store.run_rows(bot, 500, older_than_hours=6)), 0)
        clock["t"] += timedelta(hours=7)
        self.assertEqual(len(store.run_rows(bot, 500, older_than_hours=6)), 60)
        self.assertEqual([r["id"] for r in store.run_rows(bot, 3, before_id=10)], [9, 8, 7])


# ---- parity: the same scripted runs through each framework -----------------------------------
PARITY_CASES = (("failure_jump", 30, 30), ("loop", 30, 30), ("new_tool", 20, 20))
TOOL_NAMES = ("search_orders", "get_refund_policy", "create_ticket", "check_warranty", "escalate_to_human")


def plans():
    out = []
    for case, before, after in PARITY_CASES:
        rng = random.Random(f"parity:{case}")
        out += [agent_sim.plan(rng, agent_sim.NORMAL if i < before else agent_sim.CASES[case][1])
                for i in range(before + after)]
    return out


def key(payload):
    f = rc.facts(payload)
    return (sorted(f["tools"]), sorted(f["failed_tools"]), f["steps"], f["loop"])


class Parity(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("SHIFTLENS_", "OPENAI_AGENTS_", "LANGCHAIN_", "LANGSMITH_"))}
        self.env = mock.patch.dict(os.environ, {**keep, "SHIFTLENS_HOME": self.home, "SHIFTLENS_RELEASE": "off"}, clear=True)
        self.env.start()
        import shiftlens
        import shiftlens.runs
        importlib.reload(shiftlens.runs)
        self.sl = importlib.reload(shiftlens)
        self.sent = []
        self.sl._post = lambda payload: self.sent.append(payload) or 200
        self.sl.init(api_key="sk-test")
        self.plans = plans()
        self.outcomes = []

    def tearDown(self):
        for mod in ("shiftlens.agents_sdk", "shiftlens.langchain_cb"):
            if mod in sys.modules:
                sys.modules[mod].uninstall()
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def tool_result(self):
        """A tool body: the next planned outcome (raise on a planned failure)."""
        if not self.outcomes.pop(0):
            raise RuntimeError("service down")
        return '{"ok": true}'

    def each(self, go):
        """Run every plan through `go(question, steps)`; the payload of each (None if it was not a run)."""
        out = []
        for q, steps in self.plans:
            self.outcomes = [ok for _t, _a, ok, _ms in steps]
            n = len(self.sent)
            go(q, steps)
            self.sl.flush(10)
            got = self.sent[n:]
            self.assertLessEqual(len(got), 1, got)
            out.append(got[0] if got and got[0].get("_kind") == "run" else None)
        return out

    def expected(self):
        return [(sorted({t for t, *_ in s}), sorted({t for t, _a, ok, _m in s if not ok}), len(s),
                 rc.facts({"steps": [{"tool": t, "ok": ok, "args_hash": json.dumps(a, sort_keys=True)}
                                     for t, a, ok, _m in s]})["loop"]) for _q, s in self.plans]

    def test_shiftlens_run(self):
        def go(q, steps):
            with self.sl.run(q) as r:
                for t, a, ok, ms in steps:
                    r.tool(t, ok=ok, ms=ms, args=a)
                r.answer("done")
        got = self.each(go)
        self.assertEqual([key(p) for p in got], self.expected())
        self.assertTrue(any(e[3] for e in self.expected()), "the plans include loops")
        self.assertTrue(any(e[1] for e in self.expected()), "the plans include failures")

    def test_openai_agents_sdk(self):
        try:
            import agents
            from agents.testing import ScriptedModel, assistant_message, function_call
            from agents.tracing.provider import DefaultTraceProvider
            from agents.tracing.setup import set_trace_provider
        except ImportError:
            if REQUIRE:
                raise
            self.skipTest("openai-agents is not installed")
        set_trace_provider(DefaultTraceProvider())
        self.sl.auto(prompt_version="v1")
        sim = self

        @agents.function_tool
        def search_orders(order: str) -> str:
            """Find an order."""
            return sim.tool_result()

        @agents.function_tool
        def get_refund_policy(topic: str) -> str:
            """The refund policy."""
            return sim.tool_result()

        @agents.function_tool
        def create_ticket(order: str, reason: str) -> str:
            """Open a ticket."""
            return sim.tool_result()

        @agents.function_tool
        def check_warranty(order: str) -> str:
            """Warranty status."""
            return sim.tool_result()

        @agents.function_tool
        def escalate_to_human(reason: str) -> str:
            """Hand over to a person."""
            return sim.tool_result()
        tools = [search_orders, get_refund_policy, create_ticket, check_warranty, escalate_to_human]

        def go(q, steps):
            script = [[function_call(t, a, call_id=f"c{k}")] for k, (t, a, _ok, _ms) in enumerate(steps)]
            agent = agents.Agent(name="volt", instructions="Be brief.", tools=tools,
                                 model=ScriptedModel(script + [[assistant_message("done")]]))
            agents.Runner.run_sync(agent, q)
        got = self.each(go)
        self.assertEqual([key(p) if p else None for p in got], self.expected())

    def test_langgraph(self):
        try:
            from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
            from langchain_core.messages import AIMessage
            from langchain_core.tools import StructuredTool
            from langgraph.graph import START, MessagesState, StateGraph
            from langgraph.prebuilt import ToolNode, tools_condition
        except ImportError:
            if REQUIRE:
                raise
            self.skipTest("langchain-core / langgraph are not installed")
        self.sl.auto(prompt_version="v1")

        class ToolFake(GenericFakeChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        def make(name):
            def body(**kwargs):
                return self.tool_result()
            from pydantic import create_model
            fields = {"order": (str, ...)} if name in ("search_orders", "check_warranty") else \
                {"topic": (str, ...)} if name == "get_refund_policy" else \
                {"order": (str, ...), "reason": (str, ...)} if name == "create_ticket" else {"reason": (str, ...)}
            return StructuredTool.from_function(func=body, name=name, description=name,
                                                args_schema=create_model(f"{name}_args", **fields))
        node = ToolNode([make(n) for n in TOOL_NAMES], handle_tool_errors=True)

        def go(q, steps):
            msgs = [AIMessage(content="", tool_calls=[{"name": t, "args": a, "id": f"c{k}", "type": "tool_call"}])
                    for k, (t, a, _ok, _ms) in enumerate(steps)] + [AIMessage(content="done")]
            model = ToolFake(messages=iter(msgs))
            g = StateGraph(MessagesState)
            g.add_node("model", lambda state: {"messages": [model.invoke(state["messages"])]})
            g.add_node("tools", node)
            g.add_edge(START, "model")
            g.add_conditional_edges("model", tools_condition)
            g.add_edge("tools", "model")
            g.compile().invoke({"messages": [("user", q)]})
        got = self.each(go)
        self.assertEqual([key(p) if p else None for p in got], self.expected())

    def test_plain_auto_on_openai(self):
        """Plain auto(), nothing else: a tool's failure is guessed from its result text; a question
        answered without any tool while the app's tools were on offer is a run with zero steps."""
        try:
            import openai
        except ImportError:
            if REQUIRE:
                raise
            self.skipTest("openai is not installed")
        self.sl.auto(prompt_version="v1")
        base = importlib.import_module("openai._base_client")
        http = getattr(base, "httpx2", None) or base.httpx
        script = []

        def reply(request):
            message = script.pop(0)
            data = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1767225600, "model": "fake",
                    "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            return http.Response(200, json=data)
        client = openai.OpenAI(api_key="fake", base_url="http://fake-model.invalid/v1",
                               http_client=http.Client(transport=http.MockTransport(reply)))
        tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
                 for n in TOOL_NAMES]

        def go(q, steps):
            script[:] = [{"role": "assistant", "content": None, "tool_calls": [
                {"id": f"call_{k}_{abs(hash(q)) % 10**6}", "type": "function",
                 "function": {"name": t, "arguments": json.dumps(a)}}]} for k, (t, a, _ok, _ms) in enumerate(steps)]
            script.append({"role": "assistant", "content": "done"})
            messages = [{"role": "user", "content": q}]
            while True:
                msg = client.chat.completions.create(model="fake", messages=messages, tools=tools).choices[0].message
                if not msg.tool_calls:
                    return
                messages.append(msg.model_dump(exclude_none=True))
                for call in msg.tool_calls:
                    try:
                        result = self.tool_result()
                    except RuntimeError as e:
                        result = f"error: {e}"
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        got = self.each(go)
        want = self.expected()
        self.assertEqual([key(p) if p else None for p in got], want)
        for p in got:
            self.assertLessEqual({s["status_source"] for s in p["steps"]}, {"guessed"})
        self.assertTrue(any(not p["steps"] for p in got), "zero-step runs are included")


if __name__ == "__main__":
    unittest.main()
