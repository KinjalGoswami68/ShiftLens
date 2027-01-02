"""B2: the shared run recorder (sdk/shiftlens/runs.py). Plain auto() groups tool steps into runs
by tool call id; `with shiftlens.run()` is the exact way. A fake chat module stands in for the
provider library (no network, no key); local mode uses a fake embedder.

Covered: a tool loop becomes one run; parallel conversations and a reused call id do not mix;
explicit runs (sync, async, run.tool / run.step, an exception); a run without a final answer is
not sent (and the developer is told once); idle runs are dropped; a run rebuilt from the request
when this process missed the earlier calls; a failed final call; what is never sent; the keyed
hash; the ok guess; local mode storage and the migration's backup."""
import asyncio
import importlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "tests"))

SYSTEM = "You are the Volt support bot. Secret system text."


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def fake_chat():
    """openai.resources.chat.completions with a scripted model: a request whose last message is the
    user's asks for the tool named in `tool` (call id from `call_id`); anything else is answered."""
    mod = types.ModuleType("openai.resources.chat.completions")

    def reply(kw):
        if kw.get("fail"):
            raise RuntimeError("provider down")
        msgs = kw["messages"]
        if kw.get("tools") and msgs[-1]["role"] == "user" and not kw.get("direct"):
            calls = [Obj(id=cid, type="function", function=Obj(name=kw.get("tool", "lookup_order"),
                                                                 arguments=kw.get("args", '{"order": "A1"}')))
                     for cid in kw.get("call_ids") or [kw.get("call_id", "call_1")]]
            return Obj(model="m-1", choices=[Obj(message=Obj(content=None, tool_calls=calls))])
        return Obj(model="m-1", choices=[Obj(message=Obj(content=kw.get("answer", "It ships tomorrow."), tool_calls=None))])

    class Completions:
        def create(self, **kw):
            return reply(kw)

    class AsyncCompletions:
        async def create(self, **kw):
            await asyncio.sleep(0)
            return reply(kw)

    mod.Completions, mod.AsyncCompletions = Completions, AsyncCompletions
    for name in ("openai", "openai.resources", "openai.resources.chat"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["openai.resources.chat.completions"] = mod
    return mod


def convo(question, call_id="call_1", result='{"eta": "tomorrow"}', tool="lookup_order", args='{"order": "A1"}'):
    """The follow-up request of a tool loop: the question, the model's tool call, the tool's result."""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": call_id, "type": "function", "function": {"name": tool, "arguments": args}}]},
            {"role": "tool", "tool_call_id": call_id, "content": result}]


TOOLS = [{"type": "function", "function": {"name": "lookup_order", "parameters": {}}}]


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("SHIFTLENS_", "SENTINELAI_"))}
        self.env = mock.patch.dict(os.environ, {**keep, "SHIFTLENS_HOME": self.home, "SHIFTLENS_RELEASE": "off"}, clear=True)
        self.env.start()
        sys.modules.pop("openai.resources.chat.completions", None)
        import shiftlens
        import shiftlens.runs
        importlib.reload(shiftlens.runs)
        self.sl = importlib.reload(shiftlens)
        self.runs = self.sl._runs
        self.sent = []
        self.sl._post = lambda payload: self.sent.append(payload) or 200
        self.oa = fake_chat()
        self.sl.init(api_key="sk-test")
        self.sl.auto(prompt_version="v1")
        self.c = self.oa.Completions()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def wait(self, n, timeout=5):
        end = time.monotonic() + timeout
        while len(self.sent) < n and time.monotonic() < end:
            time.sleep(0.01)
        time.sleep(0.05)
        return self.sent

    def loop(self, question, call_id="call_1", result='{"eta": "tomorrow"}', client=None):
        c = client or self.c
        c.create(model="m", messages=convo(question)[:2], tools=TOOLS, call_id=call_id)
        return c.create(model="m", messages=convo(question, call_id, result), tools=TOOLS)


class Automatic(Base):
    def test_a_tool_loop_is_one_run(self):
        self.loop("Where is order A1?")
        p = self.wait(1)
        self.assertEqual(len(p), 1)
        p = p[0]
        self.assertEqual((p["_kind"], p["question"], p["answer"], p["status"], p["model_calls"], p["prompt_version"]),
                         ("run", "Where is order A1?", "It ships tomorrow.", "ok", 2, "v1"))
        self.assertEqual([(s["tool"], s["ok"], s["status_source"]) for s in p["steps"]], [("lookup_order", True, "guessed")])
        self.assertIsInstance(p["steps"][0]["ms"], int)

    def test_never_sent_arguments_results_or_system_text(self):
        self.loop("Where is order A1?", result='{"eta": "tomorrow", "address": "12 Elm Street"}')
        blob = json.dumps(self.wait(1))
        for private in ("A1\\\"", '"order"', "12 Elm Street", "eta", "Secret system text"):
            self.assertNotIn(private, blob)
        self.assertEqual(set(self.sent[0]["steps"][0]), {"tool", "ok", "ms", "status_source", "args_hash"})

    def test_tools_offered_but_not_used_is_a_zero_step_run(self):
        # the app offered its own function tools and the model answered directly: a run with no
        # steps, so a tool the model stops using shows as a falling share of runs
        self.c.create(model="m", messages=[{"role": "user", "content": "Where is order A1?"}], tools=TOOLS, direct=True)
        p = self.wait(1)[0]
        self.assertEqual((p["_kind"], p["question"], p["answer"], p["steps"], p["model_calls"], p["status"]),
                         ("run", "Where is order A1?", "It ships tomorrow.", [], 1, "ok"))

    def test_tools_forbidden_or_not_offered_is_a_plain_answer(self):
        self.c.create(model="m", messages=[{"role": "user", "content": "Hi"}], tools=TOOLS, tool_choice="none", direct=True)
        self.c.create(model="m", messages=[{"role": "user", "content": "Hi again"}], tools=[], direct=True)
        sent = self.wait(2)
        self.assertEqual([("_kind" in p, p.get("prompt")) for p in sent], [(False, "Hi"), (False, "Hi again")])

    def test_which_tools_count_as_the_apps_own(self):
        offers = self.runs.offers_tools
        fn = {"type": "function", "name": "lookup_order", "parameters": {}}
        self.assertTrue(offers("chat", {"tools": TOOLS}))
        self.assertTrue(offers("chat", {"functions": [{"name": "f"}]}))
        self.assertFalse(offers("chat", {"functions": [{"name": "f"}], "function_call": "none"}))
        self.assertFalse(offers("responses", {"tools": [{"type": "web_search"}, {"type": "file_search"}]}))
        self.assertTrue(offers("responses", {"tools": [{"type": "web_search"}, fn]}))
        self.assertFalse(offers("responses", {"tools": [fn], "tool_choice": "none"}))
        self.assertTrue(offers("anthropic", {"tools": [{"name": "lookup_order", "input_schema": {}}]}))
        self.assertTrue(offers("anthropic", {"tools": [{"type": "bash_20250124", "name": "bash"}]}))     # the app runs it
        self.assertFalse(offers("anthropic", {"tools": [{"type": "web_search_20250305", "name": "web_search"}]}))
        self.assertFalse(offers("anthropic", {"tools": [{"name": "t", "input_schema": {}}], "tool_choice": {"type": "none"}}))
        self.assertFalse(offers("chat", {}))

    def test_an_answer_without_tools_is_sent_as_before(self):
        self.c.create(model="m", messages=[{"role": "user", "content": "Hi"}])
        p = self.wait(1)[0]
        self.assertNotIn("_kind", p)
        self.assertEqual((p["prompt"], p["response"]), ("Hi", "It ships tomorrow."))

    def test_parallel_conversations_do_not_mix(self):
        """Ten users at once, each with its own call id: ten runs, each with its own question and result."""
        errors = []

        def one(i):
            try:
                self.loop(f"Where is order {i}?", call_id=f"call_{i}",
                          result="error: not found" if i % 2 else '{"eta": "soon"}')
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=one, args=(i,)) for i in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        sent = self.wait(10)
        self.assertEqual(len(sent), 10)
        got = sorted((p["question"], p["steps"][0]["ok"], p["model_calls"]) for p in sent)
        self.assertEqual(got, sorted((f"Where is order {i}?", i % 2 == 0, 2) for i in range(10)))

    def test_a_reused_call_id_does_not_join_another_question(self):
        """Some servers number calls call_0, call_1... in every conversation: the same id with a
        different question stays a separate run."""
        self.c.create(model="m", messages=convo("Question one?")[:2], tools=TOOLS, call_id="call_0")
        self.c.create(model="m", messages=convo("Question two?")[:2], tools=TOOLS, call_id="call_0")
        self.c.create(model="m", messages=convo("Question one?", "call_0"), tools=TOOLS)
        self.c.create(model="m", messages=convo("Question two?", "call_0"), tools=TOOLS)
        sent = self.wait(2)
        self.assertEqual(sorted(p["question"] for p in sent), ["Question one?", "Question two?"])
        # each follow-up found its own run (timed steps; a run rebuilt from the request has no times)
        self.assertEqual([(p["model_calls"], isinstance(p["steps"][0]["ms"], int)) for p in sent], [(2, True), (2, True)])
        self.assertEqual(self.sl.stats()["runs_unfinished"], 0)

    def test_parallel_tool_calls_in_one_reply(self):
        self.c.create(model="m", messages=convo("Two orders?")[:2], tools=TOOLS, call_ids=["c1", "c2"])
        msgs = convo("Two orders?")[:2] + [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "lookup_order", "arguments": '{"o": 1}'}},
                                                 {"id": "c2", "function": {"name": "lookup_order", "arguments": '{"o": 2}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}, {"role": "tool", "tool_call_id": "c2", "content": "Error: timeout"}]
        self.c.create(model="m", messages=msgs, tools=TOOLS)
        p = self.wait(1)[0]
        self.assertEqual([(s["tool"], s["ok"]) for s in p["steps"]], [("lookup_order", True), ("lookup_order", False)])

    def test_the_same_call_twice_has_the_same_hash(self):
        self.c.create(model="m", messages=convo("Retry?")[:2], tools=TOOLS)
        msgs = convo("Retry?")
        msgs += [{"role": "assistant", "tool_calls": [{"id": "call_2", "function": {"name": "lookup_order",
                                                                                    "arguments": '{ "order" : "A1" }'}}]},
                 {"role": "tool", "tool_call_id": "call_2", "content": "error: busy"}]
        self.c.create(model="m", messages=msgs, tools=TOOLS)
        p = self.wait(1)[0]
        self.assertEqual(len(p["steps"]), 2)
        self.assertEqual(p["steps"][0]["args_hash"], p["steps"][1]["args_hash"])   # same arguments, spaced differently

    def test_rebuilt_from_the_request_when_this_process_missed_the_first_call(self):
        """Serverless or several workers: only the follow-up request reaches this process."""
        self.c.create(model="m", messages=convo("Where is order A1?"), tools=TOOLS)
        p = self.wait(1)[0]
        self.assertEqual((p["_kind"], p["question"], p["model_calls"]), ("run", "Where is order A1?", 2))
        self.assertEqual([(s["tool"], s["ok"], s["ms"]) for s in p["steps"]], [("lookup_order", True, None)])

    def test_a_failed_final_call_ends_the_run_as_an_error(self):
        self.c.create(model="m", messages=convo("Where is order A1?")[:2], tools=TOOLS)
        with self.assertRaises(RuntimeError):
            self.c.create(model="m", messages=convo("Where is order A1?"), tools=TOOLS, fail=True)
        sent = self.wait(1)
        self.assertEqual(len(sent), 1)                                  # the run only, no separate error answer
        self.assertEqual((sent[0]["_kind"], sent[0]["status"], sent[0]["answer"]), ("run", "error", ""))

    def test_a_run_that_never_finishes_is_not_sent_and_the_developer_is_told_once(self):
        logger = logging.getLogger("shiftlens")
        with self.assertLogs(logger, "WARNING") as cm:
            for i in range(3):
                self.c.create(model="m", messages=convo(f"Q{i}?")[:2], tools=TOOLS, call_id=f"x{i}")
            with mock.patch.object(self.runs, "RUN_IDLE_S", 0):
                self.runs.sweep(force=True)
            logger.warning("end")
        self.assertEqual(self.wait(0), [])
        self.assertEqual(self.sl.stats()["runs_unfinished"], 3)
        notes = [r for r in cm.output if "ended without a final answer" in r]
        self.assertEqual(len(notes), 1, cm.output)
        self.assertIn("run.answer(text)", notes[0])
        self.assertNotIn("track(", notes[0])

    def test_open_runs_are_capped(self):
        with mock.patch.object(self.runs, "RUN_OPEN_MAX", 5):
            for i in range(12):
                self.c.create(model="m", messages=convo(f"Q{i}?")[:2], tools=TOOLS, call_id=f"k{i}")
            self.assertLessEqual(len(self.runs._open), 6)
        self.assertGreaterEqual(self.sl.stats()["runs_unfinished"], 6)

    def test_async_tool_loop(self):
        ac = self.oa.AsyncCompletions()

        async def go():
            await ac.create(model="m", messages=convo("Async?")[:2], tools=TOOLS)
            await ac.create(model="m", messages=convo("Async?"), tools=TOOLS)
        asyncio.run(go())
        p = self.wait(1)[0]
        self.assertEqual((p["_kind"], p["question"], p["model_calls"]), ("run", "Async?", 2))

    def test_a_recorder_failure_never_breaks_the_call(self):
        with mock.patch.object(self.runs, "history", side_effect=RuntimeError("bug")):
            out = self.c.create(model="m", messages=convo("Q?"), tools=TOOLS)
        self.assertEqual(out.choices[0].message.content, "It ships tomorrow.")


class Explicit(Base):
    def test_with_run_groups_calls_and_hand_added_tools(self):
        with self.sl.run("Where is order A1?", session_id="s-1", tools_version="tools-3") as run:
            self.assertIs(self.sl.current_run(), run)
            with run.step("kb_search", args={"q": "shipping"}):
                pass
            run.tool("crm_lookup", ok=False, ms=40, args={"customer": "c-9"})
            self.loop("Where is order A1?")
        self.assertIsNone(self.sl.current_run())
        sent = self.wait(1)
        self.assertEqual(len(sent), 1)
        p = sent[0]
        self.assertEqual((p["question"], p["answer"], p["session_id"], p["tools_version"], p["model_calls"]),
                         ("Where is order A1?", "It ships tomorrow.", "s-1", "tools-3", 2))
        self.assertEqual([(s["tool"], s["ok"], s["status_source"]) for s in p["steps"]],
                         [("kb_search", True, "exact"), ("crm_lookup", False, "exact"), ("lookup_order", True, "guessed")])
        self.assertNotIn("shipping", json.dumps(p))

    def test_an_exception_in_the_block_is_raised_and_the_run_is_an_error(self):
        with self.assertRaises(KeyError):
            with self.sl.run("Q?") as run:
                run.answer("partial")
                with run.step("kb_search"):
                    raise KeyError("app bug")
        p = self.wait(1)[0]
        self.assertEqual((p["status"], [(s["tool"], s["ok"]) for s in p["steps"]]), ("error", [("kb_search", False)]))

    def test_answer_set_by_the_app(self):
        with self.sl.run("Show my invoice") as run:
            self.c.create(model="m", messages=convo("Show my invoice")[:2], tools=TOOLS)
            run.tool("render_invoice", ok=True)
            run.answer("Invoice #12 attached.")
        p = self.wait(1)[0]
        self.assertEqual((p["answer"], p["status"], p["model_calls"]), ("Invoice #12 attached.", "ok", 1))

    def test_without_an_answer_nothing_is_sent(self):
        with self.sl.run("Q?") as run:
            run.tool("kb_search", ok=True)
        self.assertEqual(self.wait(0), [])
        self.assertEqual(self.sl.stats()["runs_unfinished"], 1)

    def test_long_fields_are_cut_to_the_server_limits(self):
        with self.sl.run("q" * 30000, session_id="s" * 300, tools_version="t" * 200) as run:
            run.tool("x" * 150, ok=True)
            run.answer("a" * 30000)
        p = self.wait(1)[0]
        self.assertEqual([len(p[k]) for k in ("question", "answer", "session_id", "tools_version")], [20000, 20000, 256, 128])
        self.assertEqual(len(p["steps"][0]["tool"]), 100)

    def test_start_run_and_end(self):
        run = self.sl.start_run("Q?")
        self.c.create(model="m", messages=[{"role": "user", "content": "Q?"}])
        run.end()
        run.end()                                           # a second end sends nothing
        sent = self.wait(1)
        self.assertEqual([(p["_kind"], p["answer"]) for p in sent], [("run", "It ships tomorrow.")])
        self.assertIsNone(self.sl.current_run())

    def test_async_with(self):
        ac = self.oa.AsyncCompletions()

        async def go():
            async with self.sl.run("Async explicit?") as run:
                await ac.create(model="m", messages=[{"role": "user", "content": "Async explicit?"}])
                run.tool("kb_search", ok=True)
        asyncio.run(go())
        p = self.wait(1)[0]
        self.assertEqual((p["question"], p["answer"], len(p["steps"])), ("Async explicit?", "It ships tomorrow.", 1))


class Helpers(Base):
    def test_guess_ok(self):
        g = self.runs.guess_ok
        for text in ("error: not found", "Error 500", "Traceback (most recent call last):", '{"error": "x"}',
                     '{"ok": false}', '{"success": false}', '{"status": "failed"}', "FAILED to connect"):
            self.assertFalse(g(text), text)
        for text in ("", "ok", '{"eta": "tomorrow"}', '{"error": null, "data": 1}', "No errors found.", "Found 3 orders"):
            self.assertTrue(g(text), text)

    def test_the_hash_is_keyed_and_the_key_stays_on_this_machine(self):
        h = self.runs.args_hash("lookup_order", {"order": "A1"})
        self.assertRegex(h, r"^[A-Za-z0-9_-]{22}$")
        self.assertEqual(h, self.runs.args_hash("lookup_order", '{"order":"A1"}'))
        self.assertNotEqual(h, self.runs.args_hash("cancel_order", {"order": "A1"}))
        self.assertIsNone(self.runs.args_hash("t", None))
        key_file = Path(self.home) / "run_key"
        self.assertRegex(key_file.read_text(encoding="utf-8"), r"^[0-9a-f]{64}$")
        if os.name == "posix":
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
        self.runs._key.clear()
        key_file.write_text("00" * 32, encoding="utf-8")                  # another machine's key
        self.assertNotEqual(h, self.runs.args_hash("lookup_order", {"order": "A1"}))


class LocalMode(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"SHIFTLENS_HOME": self.home, "LEARNING_MIN_HOURS": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def test_a_run_is_stored_with_its_answer(self):
        from test_local_mode import Clock, fake_embed
        from shiftlens import local
        L = local.Local("agent bot", embed=fake_embed, clock=Clock(), log=lambda *a: None)
        run = {"_kind": "run", "question": "Where is order A1?", "answer": "It ships tomorrow.", "status": "ok",
               "request_id": "run-1", "model_calls": 2, "duration_ms": 900, "prompt_version": "v1",
               "steps": [{"tool": "lookup_order", "ok": True, "ms": 120, "status_source": "guessed", "args_hash": "h1"},
                         {"tool": "lookup_order", "ok": False, "ms": 80, "status_source": "exact", "args_hash": "h1"}]}
        L.put(run)
        L.put(dict(run))                                                       # a retry
        self.assertTrue(L.try_lock())
        self.assertEqual(L.process_pending(), 2)
        runs = L.store.list_runs(L.bot_id)
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual((r["steps_count"], r["failed_steps"], r["max_repeat"], r["model_calls"], r["tools"]),
                         (2, 1, 2, 2, ["lookup_order"]))
        full = L.store.get_run(L.bot_id, r["id"])
        self.assertEqual((full["question"], full["answer"], full["steps"][1]["ok"]), ("Where is order A1?", "It ships tomorrow.", False))
        out = L.store.conn.execute("SELECT prompt, response, latency_ms FROM outputs").fetchall()
        self.assertEqual(out, [("Where is order A1?", "It ships tomorrow.", 900)])   # the answer goes through detection as usual
        L.put({**run, "request_id": "run-2", "model_calls": 0, "steps": []})          # a run made by hand, no model call
        L.process_pending()
        self.assertEqual(L.store.list_runs(L.bot_id)[0]["model_calls"], 0)
        L.store.close()

    def _bot_with_runs(self):
        from test_local_mode import Clock, fake_embed
        from shiftlens import local
        L = local.Local("agent bot", embed=fake_embed, clock=Clock(), log=lambda *a: None)
        step = {"tool": "lookup_order", "ok": True, "ms": 120, "status_source": "guessed", "args_hash": "h1"}
        L.put({"_kind": "run", "question": "Where is order A1?", "answer": "It ships tomorrow.", "status": "ok",
               "request_id": "r1", "model_calls": 2, "duration_ms": 900, "steps": [step]})
        L.put({"_kind": "run", "question": "Is the Pixel 9 in stock?", "answer": "I can't check right now.",
               "status": "ok", "request_id": "r2", "model_calls": 4, "duration_ms": 2500,
               "steps": [{**step, "tool": "check_stock", "ok": False, "status_source": "exact"}] * 3})
        L.try_lock()
        L.process_pending()
        L.release()
        L.store.close()

    def cli(self, *argv):
        from shiftlens import cli
        lines = []
        with mock.patch.object(cli, "out", lambda t="": lines.append(str(t))):
            code = cli.main(list(argv))
        return code, "\n".join(lines)

    def test_shiftlens_runs_and_run(self):
        self._bot_with_runs()
        code, text = self.cli("runs")
        self.assertEqual(code, 0)
        self.assertLess(text.index("Is the Pixel 9 in stock?"), text.index("Where is order A1?"))   # newest first
        self.assertIn("3 failed, same call x3", text)
        self.assertIn("[check_stock]", text)
        self.assertIn("Agent checks: still learning (2 of 200 runs", text)          # phase 53: status and counts
        self.assertIn("What the tools did:", text)
        self.assertRegex(text, r"check_stock: (used in 1 of 2 runs, failed in 1 of 1|not used; usually 1 of 2 runs, failed in 1 of 1)")
        self.assertNotIn("%", text)                                                # 1 run: too few for a rate
        self.assertIn("Counts, not checks: small differences can be chance.", text)
        code, text = self.cli("runs", "--failed")
        self.assertNotIn("Where is order A1?", text)
        code, text = self.cli("run", "2")
        self.assertEqual(code, 0)
        self.assertIn("Question: Is the Pixel 9 in stock?", text)
        self.assertIn("4 model calls, 2.5 s", text)
        self.assertIn("same call as step 1", text)
        self.assertRegex(text, r"1\. check_stock\s+FAILED\s+120 ms  exact")
        self.assertTrue(all(ord(c) < 128 for c in text.replace("\u2019", "")))     # plain ASCII for any console

    def test_shiftlens_run_unknown_and_no_runs(self):
        from test_local_mode import Clock, fake_embed
        from shiftlens import local
        L = local.Local("agent bot", embed=fake_embed, clock=Clock(), log=lambda *a: None)
        L.store.close()
        self.assertIn("No agent runs", self.cli("runs")[1])
        with mock.patch("sys.stderr"):
            self.assertEqual(self.cli("run", "7")[0], 1)

    def test_upgrading_a_file_backs_it_up_first(self):
        from shiftlens.engine import sqlite_store
        path = os.path.join(self.home, "old.sqlite")
        with mock.patch.object(sqlite_store, "LOCAL_MIGRATIONS", sqlite_store.LOCAL_MIGRATIONS[:4]):
            s = sqlite_store.SqliteStore(path, log=lambda *a: None)
            s.create_bot("kept")
            s.close()
        logs = []
        s = sqlite_store.SqliteStore(path, log=logs.append)
        self.assertEqual(s.conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 5)
        s.conn.execute("SELECT * FROM runs").fetchall()
        s.close()
        backups = [f for f in os.listdir(self.home) if ".backup-v4-" in f]
        self.assertEqual(len(backups), 1)
        old = sqlite3.connect(os.path.join(self.home, backups[0]))
        self.assertEqual(old.execute("SELECT name FROM bots").fetchone()[0], "kept")
        self.assertIsNone(old.execute("SELECT name FROM sqlite_master WHERE name = 'runs'").fetchone())
        old.close()


if __name__ == "__main__":
    unittest.main()
