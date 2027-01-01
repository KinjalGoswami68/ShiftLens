"""C4: LangChain and LangGraph through a callback handler (langchain-core's configure hook), feeding
the run recorder. Real LangChain runnables and real LangGraph graphs with LangChain's own fake chat
model (GenericFakeChatModel): no key, no network, no cost.

Skipped when langchain-core or langgraph is not installed; the nightly adapter check installs the
newest ones and sets SHIFTLENS_REQUIRE_LIBS=1, so there a missing library or a moved class fails."""
import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

REQUIRE = os.environ.get("SHIFTLENS_REQUIRE_LIBS") == "1"
try:
    from langchain_core.documents import Document
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_core.output_parsers import StrOutputParser
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_core.retrievers import BaseRetriever
    from langchain_core.runnables import RunnableLambda, RunnablePassthrough
    from langchain_core.tools import tool
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition
    HAVE = True
except ImportError:
    HAVE = False

PRIVATE = ('"A1"', '"P9"', "shipped", "stock service down", "You are the support bot", "secret-doc-id")


def setUpModule():
    if not HAVE and REQUIRE:
        raise RuntimeError("langchain-core / langgraph are not installed (SHIFTLENS_REQUIRE_LIBS=1)")


if HAVE:
    class ToolFake(GenericFakeChatModel):
        """LangChain's fake chat model, with bind_tools (a real model binds the schemas)."""
        def bind_tools(self, tools, **kwargs):
            return self

    @tool
    def lookup_order(order: str) -> str:
        """Where an order is."""
        return '{"status": "shipped"}'

    @tool
    def check_stock(item: str) -> str:
        """Whether an item is in stock."""
        raise RuntimeError("stock service down")

    class Shelf(BaseRetriever):
        """A retriever with fixed documents."""
        def _get_relevant_documents(self, query, *, run_manager=None):
            return [Document(page_content="Refunds take 5 working days.", metadata={"id": "secret-doc-id"}),
                    Document(page_content="Shipping is free above Rs 500.")]


def tool_replies(answer="Order A1 shipped; stock unknown."):
    return [AIMessage(content="", tool_calls=[{"name": "lookup_order", "args": {"order": "A1"}, "id": "c1"},
                                              {"name": "check_stock", "args": {"item": "P9"}, "id": "c2"}]),
            AIMessage(content=answer)]


def graph(model, asynchronous=False):
    g = StateGraph(MessagesState)
    if asynchronous:
        async def call(state):
            return {"messages": [await model.ainvoke(state["messages"])]}
    else:
        def call(state):
            return {"messages": [model.invoke(state["messages"])]}
    g.add_node("model", call)
    g.add_node("tools", ToolNode([lookup_order, check_stock], handle_tool_errors=True))
    g.add_edge(START, "model")
    g.add_conditional_edges("model", tools_condition)
    g.add_edge("tools", "model")
    return g.compile()


@unittest.skipIf(not HAVE, "langchain-core / langgraph are not installed")
class LangChain(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("SHIFTLENS_", "LANGCHAIN_", "LANGSMITH_"))}
        self.env = mock.patch.dict(os.environ, {**keep, "SHIFTLENS_HOME": self.home, "SHIFTLENS_RELEASE": "off"},
                                   clear=True)
        self.env.start()
        import shiftlens
        import shiftlens.langchain_cb
        import shiftlens.runs
        shiftlens.langchain_cb.uninstall()
        importlib.reload(shiftlens.runs)
        importlib.reload(shiftlens.langchain_cb)
        self.sl = importlib.reload(shiftlens)
        self.sent = []
        self.sl._post = lambda payload: self.sent.append(payload) or 200
        self.sl.init(api_key="sk-test")
        self.patched = self.sl.auto(prompt_version="v1")

    def tearDown(self):
        self.sl.langchain_cb.uninstall()
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def wait(self, n):
        self.sl.flush(10)
        self.assertEqual(len(self.sent), n, self.sent)
        return self.sent

    def check_run(self, p, question, answer, tools, model_calls):
        self.assertEqual((p["_kind"], p["question"], p["answer"], p["status"], p["model_calls"], p["prompt_version"]),
                         ("run", question, answer, "ok", model_calls, "v1"))
        self.assertEqual([(s["tool"], s["ok"], s["status_source"]) for s in p["steps"]], tools)
        for s in p["steps"]:
            self.assertEqual(set(s), {"tool", "ok", "ms", "status_source", "args_hash"})
            self.assertIsInstance(s["ms"], int)
        blob = json.dumps({k: v for k, v in p.items() if k not in ("question", "answer", "context")})
        for private in PRIVATE:
            self.assertNotIn(private, blob)

    def test_set_up_by_auto(self):
        self.assertIn("langchain.callbacks", self.patched)
        self.assertNotIn("langchain.callbacks", self.sl.auto()[len(self.patched):])

    def test_a_langgraph_agent_is_one_run(self):
        out = graph(ToolFake(messages=iter(tool_replies()))).invoke(
            {"messages": [("system", "You are the support bot."), ("user", "Where is A1 and is P9 in stock?")]})
        self.assertEqual(out["messages"][-1].content, "Order A1 shipped; stock unknown.")
        p = self.wait(1)[0]
        self.check_run(p, "Where is A1 and is P9 in stock?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)
        self.assertRegex(p["steps"][0]["args_hash"], r"^[A-Za-z0-9_-]{22}$")

    def test_async_graph(self):
        asyncio.run(graph(ToolFake(messages=iter(tool_replies())), asynchronous=True).ainvoke(
            {"messages": [HumanMessage("Where is A1?")]}))
        self.check_run(self.wait(1)[0], "Where is A1?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)

    def test_a_model_call_that_lost_its_parent_stays_in_the_run(self):
        """On Python 3.10 an async node that calls a model without passing `config` loses the
        parent link; cutting the callbacks off does the same on any version."""
        model = ToolFake(messages=iter(tool_replies()))
        g = StateGraph(MessagesState)
        g.add_node("model", lambda state: {"messages": [model.invoke(state["messages"], {"callbacks": []})]})
        g.add_node("tools", ToolNode([lookup_order, check_stock], handle_tool_errors=True))
        g.add_edge(START, "model")
        g.add_conditional_edges("model", tools_condition)
        g.add_edge("tools", "model")
        g.compile().invoke({"messages": [("user", "Where is A1?")]})
        p = self.wait(1)[0]                          # one run, no separate answer for the model calls
        self.check_run(p, "Where is A1?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)

    def test_streamed_graph(self):
        for _ in graph(ToolFake(messages=iter(tool_replies()))).stream({"messages": [("user", "Where is A1?")]}):
            pass
        self.check_run(self.wait(1)[0], "Where is A1?", "Order A1 shipped; stock unknown.",
                       [("lookup_order", True, "guessed"), ("check_stock", False, "exact")], 2)

    def test_parallel_graphs_do_not_mix(self):
        def one(i):
            replies = [AIMessage(content="", tool_calls=[{"name": "lookup_order", "args": {"order": f"A{i}"}, "id": "c1"}]),
                       AIMessage(content=f"answer {i}")]
            graph(ToolFake(messages=iter(replies))).invoke({"messages": [("user", f"question {i}")]})
        threads = [threading.Thread(target=one, args=(i,)) for i in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        got = sorted((p["question"], p["answer"], len(p["steps"]), p["model_calls"]) for p in self.wait(6))
        self.assertEqual(got, [(f"question {i}", f"answer {i}", 1, 2) for i in range(6)])

    def test_rag_chain_sends_the_documents_as_context(self):
        prompt = ChatPromptTemplate.from_messages([("system", "You are the support bot. Use: {context}"),
                                                   ("human", "{question}")])
        chain = ({"context": Shelf(), "question": RunnablePassthrough()} | prompt
                 | GenericFakeChatModel(messages=iter(["Refunds take 5 working days."])) | StrOutputParser())
        self.assertEqual(chain.invoke("How long do refunds take?"), "Refunds take 5 working days.")
        p = self.wait(1)[0]
        self.check_run(p, "How long do refunds take?", "Refunds take 5 working days.", [("Shelf", True, "exact")], 1)
        self.assertIn("Refunds take 5 working days.", p["context"])
        self.assertIn("Shipping is free above Rs 500.", p["context"])
        self.assertNotIn("secret-doc-id", p["context"])                 # page text only, no metadata

    def test_a_chain_error_is_raised_and_the_run_is_an_error(self):
        def broken(_):
            raise ValueError("app bug")
        chain = RunnableLambda(lambda q: q) | RunnableLambda(broken)
        with self.assertRaisesRegex(ValueError, "app bug"):
            chain.invoke({"question": "Where is A1?"})
        p = self.wait(1)[0]
        self.assertEqual((p["question"], p["status"], p["answer"]), ("Where is A1?", "error", ""))

    def test_an_interrupted_graph_sends_nothing(self):
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import interrupt

        def ask_human(state):
            interrupt("approve the refund?")
            return {}
        g = StateGraph(MessagesState)
        g.add_node("ask", ask_human)
        g.add_edge(START, "ask")
        g.add_edge("ask", END)
        out = g.compile(checkpointer=InMemorySaver()).invoke({"messages": [("user", "Refund please")]},
                                                             {"configurable": {"thread_id": "t1"}})
        self.assertIn("__interrupt__", out)
        self.wait(0)
        self.assertEqual(self.sl.stats()["runs_unfinished"], 1)

    def test_inside_an_explicit_run(self):
        with self.sl.run("Where is A1?", session_id="s-1") as run:
            run.tool("load_profile", ok=True)
            graph(ToolFake(messages=iter(tool_replies()))).invoke({"messages": [("user", "Where is A1?")]})
        p = self.wait(1)[0]
        self.assertEqual([s["tool"] for s in p["steps"]], ["load_profile", "lookup_order", "check_stock"])
        self.assertEqual((p["answer"], p["session_id"], p["model_calls"]), ("Order A1 shipped; stock unknown.", "s-1", 2))

    def test_passing_the_handler_as_well_records_once(self):
        handler = self.sl.langchain_cb.handler()
        graph(ToolFake(messages=iter(tool_replies()))).invoke({"messages": [("user", "Where is A1?")]},
                                                             {"callbacks": [handler]})
        self.assertEqual(len(self.wait(1)[0]["steps"]), 2)

    def test_a_chat_model_alone_is_an_ordinary_answer(self):
        GenericFakeChatModel(messages=iter(["Shipping is free."])).invoke([HumanMessage("Is shipping free?")])
        p = self.wait(1)[0]
        self.assertNotIn("_kind", p)
        self.assertEqual((p["prompt"], p["response"]), ("Is shipping free?", "Shipping is free."))

    def test_a_hand_written_tool_loop_with_a_chat_model_is_one_run(self):
        model = ToolFake(messages=iter(tool_replies()))
        msgs = [HumanMessage("Where is A1?")]
        ai = model.invoke(msgs)
        msgs += [ai, ToolMessage('{"status": "shipped"}', tool_call_id="c1"),
                 ToolMessage("stock service down", tool_call_id="c2", status="error")]
        self.assertEqual(model.invoke(msgs).content, "Order A1 shipped; stock unknown.")
        p = self.wait(1)[0]
        self.assertEqual((p["_kind"], p["question"], p["model_calls"]), ("run", "Where is A1?", 2))
        self.assertEqual([(s["tool"], s["ok"]) for s in p["steps"]], [("lookup_order", True), ("check_stock", False)])

    def test_a_shiftlens_failure_never_breaks_the_graph(self):
        with mock.patch.object(self.sl._runs, "Run", side_effect=RuntimeError("bug")):
            out = graph(ToolFake(messages=iter(tool_replies()))).invoke({"messages": [("user", "Where is A1?")]})
        self.assertEqual(out["messages"][-1].content, "Order A1 shipped; stock unknown.")

    def test_the_openai_adapter_stands_aside(self):
        """A LangChain model that calls a client auto() wraps: counted once, by the run."""
        mod = types.ModuleType("openai.resources.chat.completions")

        class Completions:
            def create(self, **kw):
                msg = types.SimpleNamespace(content="Order A1 shipped.", tool_calls=None)
                return types.SimpleNamespace(model="m-1", choices=[types.SimpleNamespace(message=msg)])
        mod.Completions = Completions
        mod.AsyncCompletions = type("AsyncCompletions", (), {"create": None})
        saved = sys.modules.get("openai.resources.chat.completions")
        sys.modules["openai.resources.chat.completions"] = mod
        try:
            self.sl.auto()
            client = Completions()

            def call(messages):
                return AIMessage(client.create(model="m-1", messages=[{"role": "user", "content": "x"}]).choices[0].message.content)
            chain = RunnableLambda(lambda q: [HumanMessage(q["question"])]) | RunnableLambda(call)
            chain.invoke({"question": "Where is A1?"})
            p = self.wait(1)[0]
            self.assertEqual((p["_kind"], p["answer"]), ("run", "Order A1 shipped."))
        finally:
            if saved is None:
                sys.modules.pop("openai.resources.chat.completions", None)
            else:
                sys.modules["openai.resources.chat.completions"] = saved


if __name__ == "__main__":
    unittest.main()
