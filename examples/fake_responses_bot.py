"""A support bot on the OpenAI Responses API with a fake model: no key, no network call, no cost.
ShiftLens records it in local mode, so nothing reaches our systems either.

    pip install openai "shiftlens[local]"
    python examples/fake_responses_bot.py
    shiftlens local status "Fake Responses bot"

The fake model is the OpenAI library's own HTTP client with a MockTransport: the library builds
the real request and parses the reply into its real Response objects, but the reply comes from
answer() below instead of the internet. One question first gets a tool call (a step, not an
answer), so ShiftLens records 12 answers for 13 model replies.
"""
import importlib
import json

import openai
import shiftlens

POLICY = {"cod": "Cash on delivery is available for orders up to Rs 10,000.",    # before shipping: "cash on delivery"
          "refund": "Refunds take 5 working days after we receive the item.",
          "shipping": "Shipping is free on orders above Rs 500.",
          "warranty": "Every phone has a one-year warranty."}
QUESTIONS = ["How long do refunds take?", "Is shipping free?", "What warranty does my phone have?",
             "Can I pay cash on delivery?", "When will I get my refund?", "Do you charge for shipping?",
             "Is there a warranty on phones?", "Is COD available?", "Refund timeline please",
             "Free delivery on a Rs 800 order?", "Warranty length?", "Where is my order A1?"]


def answer(question):
    q = question.lower()
    for key, text in POLICY.items():
        if key in q or (key == "cod" and "cash" in q) or (key == "shipping" and "deliver" in q):
            return text
    return "Your order A1 left our warehouse today and arrives in 2 days."


def reply(request):
    """The fake model: a Responses API reply (JSON) for one request."""
    body = json.loads(request.content)
    items = body["input"] if isinstance(body["input"], list) else [{"role": "user", "content": body["input"]}]
    question = next(i["content"] for i in reversed(items) if i.get("role") == "user")
    asked_tool = any(i.get("type") == "function_call_output" for i in items)
    if "order a1" in question.lower() and not asked_tool:     # first a tool call, as a real model would
        output = [{"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "track_order",
                   "arguments": "{\"order\": \"A1\"}", "status": "completed"}]
    else:
        output = [{"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
                   "content": [{"type": "output_text", "text": answer(question), "annotations": []}]}]
    data = {"id": "resp_1", "object": "response", "created_at": 1767139200, "model": body["model"],
            "status": "completed", "output": output, "tools": [], "tool_choice": "auto", "parallel_tool_calls": True}
    return http.Response(200, json=data)


base = importlib.import_module("openai._base_client")
http = getattr(base, "httpx2", None) or base.httpx          # the HTTP library this openai version uses
client = openai.OpenAI(api_key="fake-key", base_url="http://fake-model.invalid/v1",
                       http_client=http.Client(transport=http.MockTransport(reply)))

print("patched:", shiftlens.auto(prompt_version="v1", mode="local", name="Fake Responses bot"))
for q in QUESTIONS:
    r = client.responses.create(model="fake-model-1", instructions="Answer from the policy.", input=q)
    if r.output[0].type == "function_call":                   # run the tool, then ask again
        r = client.responses.create(model="fake-model-1", input=[
            {"role": "user", "content": q}, r.output[0].model_dump(),
            {"type": "function_call_output", "call_id": "call_1", "output": "{\"status\": \"shipped\"}"}])
    print(f"Q: {q}\nA: {r.output_text}\n")
shiftlens.flush()
print('Done. Now run: shiftlens local status "Fake Responses bot"')
