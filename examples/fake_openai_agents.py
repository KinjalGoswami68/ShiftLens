"""An OpenAI Agents SDK support agent with the SDK's own scripted model: no key, no network call,
no cost. ShiftLens records it in local mode, so nothing reaches our systems either.

    pip install openai-agents "shiftlens[local]"
    python examples/fake_openai_agents.py

shiftlens.auto() finds the Agents SDK and adds a tracing processor next to any you already have.
Each Runner.run becomes one run: the question, each tool step (its name, ok or failed, time and
a keyed hash of its arguments; never the arguments or results), handoffs, and the final answer.
"""
import json
import sqlite3

import agents
import shiftlens
from agents import Agent, Runner, function_tool
from agents.testing import ScriptedModel, assistant_message, function_call
from shiftlens import local

BOT = "Fake agents bot"
agents.set_trace_processors([])     # this example only: the SDK would otherwise export traces to OpenAI
                                    # when OPENAI_API_KEY is set. Your app keeps its own processors.
print("patched:", shiftlens.auto(prompt_version="v1", mode="local", name=BOT)[-4:])


@function_tool
def track_order(order: str) -> str:
    """Where an order is."""
    return json.dumps({"order": order, "status": "shipped", "eta_days": 2})


@function_tool
def check_stock(item: str) -> str:
    """Whether an item is in stock."""
    raise RuntimeError("stock service timed out")       # the SDK tells the model, and marks the step failed


billing = Agent(name="billing", model=ScriptedModel([[assistant_message("Your refund of Rs 899 is on its way.")]]))
support = Agent(
    name="support", instructions="You are the support agent of a phone shop.", handoffs=[billing],
    tools=[track_order, check_stock],
    model=ScriptedModel([
        # 1. Where is my order? -> one tool, then the answer
        [function_call("track_order", {"order": "A1"}, call_id="c1")],
        [assistant_message("Your order A1 has shipped and arrives in 2 days.")],
        # 2. Is it in stock? -> the tool fails, the model says so
        [function_call("check_stock", {"item": "Pixel 9"}, call_id="c2")],
        [assistant_message("Sorry, I can't check stock right now.")],
        # 3. A refund question -> handed off to billing
        [function_call("transfer_to_billing", {}, call_id="h1")],
        # 4. No tool at all
        [assistant_message("Shipping is free on orders above Rs 500.")],
    ]))

for q in ["Where is my order A1?", "Is the Pixel 9 in stock?", "Where is my refund?", "Is shipping free?"]:
    print(f"Q: {q}\nA: {Runner.run_sync(support, q).final_output}\n")

shiftlens.flush()
db = sqlite3.connect(f"file:{local.db_path(BOT)}?mode=ro", uri=True)
for status, calls, steps, prompt in db.execute(
        "SELECT r.status, r.model_calls, r.steps, o.prompt FROM runs r JOIN outputs o ON o.id = r.output_id ORDER BY r.id"):
    shown = ", ".join(f"{s[0]} {'ok' if s[1] else 'failed'} ({s[3]})" for s in json.loads(steps)) or "none"
    print(f"run: {prompt!r}: {status}, {calls} model call(s); steps: {shown}")
print(f'\nDone. Everything is in {local.db_path(BOT)}; `shiftlens local status "{BOT}"` shows the bot.')
