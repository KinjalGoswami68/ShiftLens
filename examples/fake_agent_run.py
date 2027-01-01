"""A support agent with tools on OpenAI chat completions, with a fake model: no key, no network
call, no cost. ShiftLens records it in local mode, so nothing reaches our systems either.

    pip install openai "shiftlens[local]"
    python examples/fake_agent_run.py

What it shows (agent runs):
- Plain auto(), nothing else: a question that needs a tool becomes one run (the question, each
  tool step, the final answer). The tool's name, whether it worked (guessed from its result),
  how long it took and a keyed hash of its arguments are kept; the arguments and results are not.
- A tool that fails ("error: stock service timed out") is a failed step in its run.
- `with shiftlens.run(...)` for a step the model did not ask for (rendering an invoice) and an
  answer your app shows itself.
- Questions without tools are recorded as plain answers, as before.

The fake model is the OpenAI library's own HTTP client with a MockTransport: the library builds
the real request and parses the reply into its real objects, but the reply comes from reply()
below instead of the internet.
"""
import importlib
import json
import sqlite3
import time

import openai
import shiftlens
from shiftlens import local

BOT = "Fake agent bot"
TOOLS = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
         for n in ("track_order", "check_stock")]


def track_order(order):                   # the app's own tools
    time.sleep(0.05)
    return json.dumps({"order": order, "status": "shipped", "eta_days": 2})


def check_stock(item):
    time.sleep(0.02)
    return "error: stock service timed out"


def reply(request):
    """The fake model: asks for a tool when the question needs one, else answers (from the tool's
    result when there is one)."""
    body = json.loads(request.content)
    msgs = body["messages"]
    last = msgs[-1]
    question = next(m["content"] for m in reversed(msgs) if m["role"] == "user").lower()
    message = {"role": "assistant", "content": None}
    if last["role"] == "user" and body.get("tools") and ("order" in question or "stock" in question):
        name, args = ("track_order", {"order": "A1"}) if "order" in question else ("check_stock", {"item": "Pixel 9"})
        message["tool_calls"] = [{"id": f"call_{abs(hash(question)) % 10**6}", "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}}]
        finish = "tool_calls"
    else:
        finish = "stop"
        if last["role"] == "tool" and last["content"].startswith("error"):
            message["content"] = "Sorry, I can't check that right now. Please try again in a few minutes."
        elif last["role"] == "tool":
            message["content"] = "Your order A1 has shipped and arrives in 2 days."
        elif "refund" in question:
            message["content"] = "Refunds take 5 working days after we receive the item."
        else:
            message["content"] = "Shipping is free on orders above Rs 500."
    data = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1767225600, "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}
    return http.Response(200, json=data)


base = importlib.import_module("openai._base_client")
http = getattr(base, "httpx2", None) or base.httpx          # the HTTP library this openai version uses
client = openai.OpenAI(api_key="fake-key", base_url="http://fake-model.invalid/v1",
                       http_client=http.Client(transport=http.MockTransport(reply)))


def ask(question):
    """An ordinary agent loop: call the model, run the tools it asks for, call it again."""
    messages = [{"role": "system", "content": "You are the support bot of a phone shop."},
                {"role": "user", "content": question}]
    while True:
        r = client.chat.completions.create(model="fake-model-1", messages=messages, tools=TOOLS)
        msg = r.choices[0].message
        if not msg.tool_calls:
            return msg.content
        messages.append(msg.model_dump(exclude_none=True))
        for call in msg.tool_calls:
            args = json.loads(call.function.arguments)
            result = track_order(**args) if call.function.name == "track_order" else check_stock(**args)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})


print("patched:", shiftlens.auto(prompt_version="v1", mode="local", name=BOT))
for q in ["Where is my order A1?", "Is the Pixel 9 in stock?", "How long do refunds take?", "Is shipping free?"]:
    print(f"Q: {q}\nA: {ask(q)}\n")

q = "Show the invoice for order A2"
with shiftlens.run(q) as run:                   # exact control: a step the model did not ask for
    with run.step("render_invoice", args={"order": "A2"}):
        time.sleep(0.03)
    run.answer("Here is your invoice for order A2 (PDF attached).")
print(f"Q: {q}\nA: (shown by the app) invoice PDF\n")

shiftlens.flush()
stats = shiftlens.stats()
print(f"runs recorded: {stats['runs_sent']}, runs without a final answer: {stats['runs_unfinished']}\n")

db = sqlite3.connect(f"file:{local.db_path(BOT)}?mode=ro", uri=True)
for status, calls, steps, prompt in db.execute(
        "SELECT r.status, r.model_calls, r.steps, o.prompt FROM runs r JOIN outputs o ON o.id = r.output_id ORDER BY r.id"):
    shown = ", ".join(f"{s[0]} {'ok' if s[1] else 'failed'} {s[2]} ms ({s[3]})" for s in json.loads(steps))
    print(f"run: {prompt!r}: {status}, {calls} model call(s); steps: {shown}")
print(f'\nDone. Everything is in {local.db_path(BOT)}; `shiftlens local status "{BOT}"` shows the bot.')
