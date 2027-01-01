"""C3: the OpenAI Agents SDK (openai-agents) through its official trace processor, feeding the run
recorder. Every test runs real Runner calls with the SDK's own ScriptedModel (agents.testing): no
key, no network, no cost. One test uses the SDK's real OpenAIResponsesModel over the openai
library with a fake transport, to show a run is counted once and not again by the OpenAI adapter.

Skipped when openai-agents is not installed; the nightly adapter check installs the newest one
and sets SHIFTLENS_REQUIRE_LIBS=1, so there a missing library or a moved class fails instead."""
import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

REQUIRE = os.environ.get("SHIFTLENS_REQUIRE_LIBS") == "1"
try:
    agents = importlib.import_module("agents")
    from agents.testing import ScriptedModel, assistant_message, function_call
except ImportError:
    agents = None

PRIVATE = ('"A1"', '"P9"', "shipped", "stock service down", "Be brief", "secret-order-note")


def setUpModule():
    if agents is None and REQUIRE:
        raise RuntimeError("openai-agents is not installed (SHIFTLENS_REQUIRE_LIBS=1)")


@unittest.skipIf(agents is None, "openai-agents is not installed")
class AgentsSDK(unittest.TestCase):
    def setUp(self):
        from agents.tracing.provider import DefaultTraceProvider
        from agents.tracing.setup import set_trace_provider
        set_trace_provider(DefaultTraceProvider())       # no default exporter: nothing leaves the test
        self.home = tempfile.mkdtemp()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("SHIFTLENS_", "OPENAI_AGENTS_"))}
        self.env = mock.patch.dict(os.environ, {**keep, "SHIFTLENS_HOME": self.home, "SHIFTLENS_RELEASE": "off"},
                                   clear=True)
        self.env.start()
        import shiftlens
        import shiftlens.agents_sdk
        import shiftlens.runs
        shiftlens.agents_sdk.uninstall()
        importlib.reload(shiftlens.runs)
        importlib.reload(shiftlens.agents_sdk)
        self.sl = importlib.reload(shiftlens)
        self.sent = []
        self.sl._post = lambda payload: self.sent.append(payload) or 200
        self.sl.init(api_key="sk-test")
        self.patched = self.sl.auto(prompt_version="v1")

    def tearDown(self):
        self.sl.agents_sdk.uninstall()
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def wait(self, n):
        self.sl.flush(10)
        self.assertEqual(len(self.sent), n, self.sent)
        return self.sent

    # -- a small support agent --
    def tools(self):
        @agents.function_tool
        def lookup_order(order: str) -> str:
            """Look up an order."""
            return '{"status": "shipped", "note": "secret-order-note"}'

        @agents.function_tool
        def check_stock(item: str) -> str:
            """Check stock."""
            raise RuntimeError("stock service down")
        return [lookup_order, check_stock]

    def tool_script(self, answer="Order A1 shipped; stock unknown."):
        return [[function_call("lookup_order", {"order": "A1"}, call_id="c1"),
                 function_call("check_stock", {"item": "P9"}, call_id="c2")],
                [assistant_message(answer)]]

    def agent(self, steps, **kw):
        return agents.Agent(name="support", instructions="Be brief.", model=ScriptedModel(steps),
                            tools=kw.pop("tools", None) or self.tools(), **kw)

    def check_run(self, p, question, answer, tools, model_calls):
        self.assertEqual((p["_kind"], p["question"], p["answer"], p["status"], p["model_calls"], p["prompt_version"]),
                         ("run", question, answer, "ok", model_calls, "v1"))
        self.assertEqual([(s["tool"], s["ok"], s["status_source"]) for s in p["steps"]], tools)
        for s in p["steps"]:
            self.assertEqual(set(s), {"tool", "ok", "ms", "status_source", "args_hash"})
            self.assertIsInstance(s["ms"], int)
        blob = json.dumps({k: v for k, v in p.items() if k not in ("question", "answer")})
        for private in PRIVATE:
            self.assertNotIn(private, blob)

    def test_set_up_by_auto(self):
        self.assertIn("agents.AgentRunner.run", self.patched)
        self.assertIn("agents.tracing", self.patched)
        self.assertEqual(self.sl.auto()[-4:], self.patched[-4:])          # a second auto() adds nothing

    def test_run_sync_is_one_run_with_its_steps(self):
        res = agents.Runner.run_sync(self.agent(self.tool_script()), "Where is A1 and is P9 in stock?")
        self.assertEqual(res.final_output, "Order A1 shipped; stock unknown.")
        p = self.wait(1)[0]
        self.check_run(p, "Where is A1 and is P9 in stock?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)
        self.assertRegex(p["steps"][0]["args_hash"], r"^[A-Za-z0-9_-]{22}$")

    def test_async_run(self):
        res = asyncio.run(agents.Runner.run(self.agent(self.tool_script()), "Where is A1?"))
        self.assertEqual(res.final_output, "Order A1 shipped; stock unknown.")
        self.check_run(self.wait(1)[0], "Where is A1?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)

    def test_streamed_run_is_sent_when_it_finishes(self):
        async def go():
            result = agents.Runner.run_streamed(self.agent(self.tool_script()), "Where is A1?")
            self.assertIsNone(self.sl.current_run())             # the caller is not left inside the run
            async for _ in result.stream_events():
                pass
            await asyncio.sleep(0)
            return result
        res = asyncio.run(go())
        self.assertEqual(res.final_output, "Order A1 shipped; stock unknown.")
        self.check_run(self.wait(1)[0], "Where is A1?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)

    def test_parallel_runs_do_not_mix(self):
        async def go():
            runs = [agents.Runner.run(self.agent([[function_call("lookup_order", {"order": f"A{i}"}, call_id="c1")],
                                                  [assistant_message(f"answer {i}")]]), f"question {i}")
                    for i in range(5)]
            return await asyncio.gather(*runs)
        asyncio.run(go())
        got = sorted((p["question"], p["answer"], len(p["steps"]), p["model_calls"]) for p in self.wait(5))
        self.assertEqual(got, [(f"question {i}", f"answer {i}", 1, 2) for i in range(5)])

    def test_a_handoff_is_a_step(self):
        billing = agents.Agent(name="billing", model=ScriptedModel([[assistant_message("Your refund is on its way.")]]))
        triage = agents.Agent(name="triage", model=ScriptedModel([[function_call("transfer_to_billing", {}, call_id="h1")]]),
                              handoffs=[billing])
        res = agents.Runner.run_sync(triage, "Where is my refund?")
        self.assertEqual(res.final_output, "Your refund is on its way.")
        p = self.wait(1)[0]
        self.assertEqual([(s["tool"], s["ok"], s["status_source"]) for s in p["steps"]], [("handoff to billing", True, "exact")])
        self.assertEqual((p["answer"], p["model_calls"]), ("Your refund is on its way.", 2))

    def test_structured_output_is_sent_as_json(self):
        from pydantic import BaseModel

        class Refund(BaseModel):
            days: int

        agent = agents.Agent(name="support", model=ScriptedModel([[assistant_message('{"days": 5}')]]), output_type=Refund)
        res = agents.Runner.run_sync(agent, "How long do refunds take?")
        self.assertEqual(res.final_output.days, 5)
        self.assertEqual(json.loads(self.wait(1)[0]["answer"]), {"days": 5})

    def test_a_model_error_is_raised_unchanged_and_the_run_is_an_error(self):
        agent = self.agent([[function_call("lookup_order", {"order": "A1"}, call_id="c1")], RuntimeError("model down")])
        with self.assertRaisesRegex(RuntimeError, "model down"):
            agents.Runner.run_sync(agent, "Where is A1?")
        p = self.wait(1)[0]
        self.assertEqual((p["status"], p["answer"], [s["tool"] for s in p["steps"]]), ("error", "", ["lookup_order"]))

    def test_a_guardrail_that_stops_the_run_sends_nothing(self):
        @agents.input_guardrail
        def block(ctx, agent, input):
            return agents.GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)
        agent = self.agent([[assistant_message("never")]], input_guardrails=[block])
        with self.assertRaises(agents.InputGuardrailTripwireTriggered):
            agents.Runner.run_sync(agent, "Something off-topic")
        self.wait(0)
        self.assertEqual(self.sl.stats()["runs_unfinished"], 1)

    def test_inside_an_explicit_run(self):
        with self.sl.run("Where is A1?", session_id="s-1") as run:
            run.tool("load_profile", ok=True, ms=5)
            agents.Runner.run_sync(self.agent(self.tool_script()), "Where is A1?")
            self.assertIs(self.sl.current_run(), run)
        p = self.wait(1)[0]
        self.assertEqual([s["tool"] for s in p["steps"]], ["load_profile", "lookup_order", "check_stock"])
        self.assertEqual((p["answer"], p["session_id"]), ("Order A1 shipped; stock unknown.", "s-1"))

    def test_an_agent_used_as_a_tool_stays_in_one_run(self):
        inner = agents.Agent(name="researcher", model=ScriptedModel([[assistant_message("inner finding")]]))
        outer = agents.Agent(name="lead", model=ScriptedModel([
            [function_call("research", {"input": "shipping"}, call_id="r1")],
            [assistant_message("Shipping is free.")]]),
            tools=[inner.as_tool(tool_name="research", tool_description="Research a topic.")])
        res = agents.Runner.run_sync(outer, "Is shipping free?")
        self.assertEqual(res.final_output, "Shipping is free.")
        p = self.wait(1)[0]
        self.assertEqual((p["question"], p["answer"], p["model_calls"]), ("Is shipping free?", "Shipping is free.", 3))
        self.assertEqual([s["tool"] for s in p["steps"]], ["research"])

    def test_sensitive_data_off_gives_unknown_ok_and_no_hash(self):
        cfg = agents.RunConfig(trace_include_sensitive_data=False)
        agents.Runner.run_sync(self.agent(self.tool_script()), "Where is A1?", run_config=cfg)
        p = self.wait(1)[0]
        self.assertEqual([(s["tool"], s["ok"], s["args_hash"]) for s in p["steps"]],
                         [("lookup_order", None, None), ("check_stock", False, None)])

    def test_tracing_off_still_records_the_answer(self):
        cfg = agents.RunConfig(tracing_disabled=True)
        agents.Runner.run_sync(self.agent(self.tool_script()), "Where is A1?", run_config=cfg)
        p = self.wait(1)[0]
        self.assertEqual((p["question"], p["answer"], p["steps"]), ("Where is A1?", "Order A1 shipped; stock unknown.", []))

    def test_a_shiftlens_failure_never_breaks_the_run(self):
        with mock.patch.object(self.sl.agents_sdk, "_enter", side_effect=RuntimeError("bug")):
            res = agents.Runner.run_sync(self.agent(self.tool_script()), "Where is A1?")
        self.assertEqual(res.final_output, "Order A1 shipped; stock unknown.")

    def test_counted_once_with_the_real_openai_responses_model(self):
        """The SDK's OpenAIResponsesModel calls client.responses.create, which auto() also wraps:
        the run is sent once, by the agents integration, with the model name from the trace."""
        import openai
        base = importlib.import_module("openai._base_client")
        http = getattr(base, "httpx2", None) or base.httpx
        replies = iter([
            [{"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "lookup_order",
              "arguments": "{\"order\": \"A1\"}", "status": "completed"}],
            [{"type": "message", "id": "m1", "status": "completed", "role": "assistant",
              "content": [{"type": "output_text", "text": "Order A1 shipped.", "annotations": []}]}]])

        def reply(request):
            body = json.loads(request.content)
            return http.Response(200, json={"id": "resp_1", "object": "response", "created_at": 1767225600,
                                            "model": body["model"], "status": "completed", "output": next(replies),
                                            "tools": [], "tool_choice": "auto", "parallel_tool_calls": True})
        client = openai.AsyncOpenAI(api_key="fake-key", base_url="http://fake-model.invalid/v1",
                                    http_client=http.AsyncClient(transport=http.MockTransport(reply)))
        model = agents.OpenAIResponsesModel(model="fake-model-1", openai_client=client)
        agent = agents.Agent(name="support", model=model, tools=self.tools()[:1])
        res = agents.Runner.run_sync(agent, "Where is A1?")
        self.assertEqual(res.final_output, "Order A1 shipped.")
        p = self.wait(1)[0]
        self.assertEqual((p["_kind"], p["model_calls"], p.get("model_version"), [s["tool"] for s in p["steps"]]),
                         ("run", 2, "fake-model-1", ["lookup_order"]))


if __name__ == "__main__":
    unittest.main()
