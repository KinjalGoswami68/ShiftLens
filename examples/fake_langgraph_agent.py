"""A LangGraph support agent and a LangChain RAG chain with LangChain's own fake chat model: no key,
no network call, no cost. ShiftLens records them in local mode, so nothing reaches our systems.

    pip install langgraph "shiftlens[local]"
    python examples/fake_langgraph_agent.py

shiftlens.auto() adds one callback handler to every LangChain call (through langchain-core's own
configure hook; you pass nothing). Each top-level invoke is one run: the question, each tool or
retriever step (its name, ok or failed, time and a keyed hash of the arguments; never the
arguments or results), and the answer. A retriever's documents are sent as the run's context,
which is used for a spot-check and never stored.
"""
import json
import sqlite3

import shiftlens
from langchain_core.documents import Document
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.retrievers import BaseRetriever
from langchain_core.runnables import RunnablePassthrough
from langchain_core.tools import tool
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from shiftlens import local

BOT = "Fake LangGraph bot"
print("patched:", shiftlens.auto(prompt_version="v1", mode="local", name=BOT)[-1:])


class FakeModel(GenericFakeChatModel):
    """LangChain's fake chat model; bind_tools is where a real model would take the tool schemas."""
    def bind_tools(self, tools, **kwargs):
        return self


@tool
def track_order(order: str) -> str:
    """Where an order is."""
    return json.dumps({"order": order, "status": "shipped", "eta_days": 2})


@tool
def check_stock(item: str) -> str:
    """Whether an item is in stock."""
    raise RuntimeError("stock service timed out")


def agent(replies):
    model = FakeModel(messages=iter(replies))
    g = StateGraph(MessagesState)
    g.add_node("model", lambda state: {"messages": [model.invoke(state["messages"])]})
    g.add_node("tools", ToolNode([track_order, check_stock], handle_tool_errors=True))
    g.add_edge(START, "model")
    g.add_conditional_edges("model", tools_condition)
    g.add_edge("tools", "model")
    return g.compile()


def ask_agent(question, replies):
    out = agent(replies).invoke({"messages": [("system", "You are the support bot of a phone shop."),
                                              ("user", question)]})
    print(f"Q: {question}\nA: {out['messages'][-1].content}\n")


ask_agent("Where is my order A1?", [
    AIMessage("", tool_calls=[{"name": "track_order", "args": {"order": "A1"}, "id": "c1"}]),
    AIMessage("Your order A1 has shipped and arrives in 2 days.")])
ask_agent("Is the Pixel 9 in stock?", [
    AIMessage("", tool_calls=[{"name": "check_stock", "args": {"item": "Pixel 9"}, "id": "c2"}]),
    AIMessage("Sorry, I can't check stock right now.")])


class Policies(BaseRetriever):
    """A retriever over the shop's policy pages (fixed here)."""
    def _get_relevant_documents(self, query, *, run_manager=None):
        return [Document(page_content="Refunds take 5 working days after we receive the item."),
                Document(page_content="Shipping is free on orders above Rs 500.")]


rag = ({"context": Policies(), "question": RunnablePassthrough()}
       | ChatPromptTemplate.from_messages([("system", "Answer from: {context}"), ("human", "{question}")])
       | GenericFakeChatModel(messages=iter(["Refunds take 5 working days after we receive the item."]))
       | StrOutputParser())
q = "How long do refunds take?"
print(f"Q: {q}\nA: {rag.invoke(q)}\n")

shiftlens.flush()
db = sqlite3.connect(f"file:{local.db_path(BOT)}?mode=ro", uri=True)
for status, calls, steps, prompt in db.execute(
        "SELECT r.status, r.model_calls, r.steps, o.prompt FROM runs r JOIN outputs o ON o.id = r.output_id ORDER BY r.id"):
    shown = ", ".join(f"{s[0]} {'ok' if s[1] else 'failed'} ({s[3]})" for s in json.loads(steps)) or "none"
    print(f"run: {prompt!r}: {status}, {calls} model call(s); steps: {shown}")
print(f'\nDone. Everything is in {local.db_path(BOT)}; `shiftlens local status "{BOT}"` shows the bot.')
