"""A support bot on the Anthropic Messages API with a fake model: no key, no network call, no cost.
ShiftLens records it in local mode, so nothing reaches our systems either.

    pip install anthropic "shiftlens[local]"
    python examples/fake_anthropic_bot.py
    shiftlens local status "Fake Anthropic bot"

The fake model is the Anthropic library's own HTTP client with a MockTransport: the library builds
the real request and parses the reply into its real Message objects, but the reply comes from
answer() below instead of the internet. One question first gets a tool_use reply (a step, not an
answer), so ShiftLens records 12 answers for 13 model replies.
"""
import importlib
import json

import anthropic
import shiftlens

POLICY = {"cod": "Cash on delivery is available for orders up to Rs 10,000.",    # before shipping: "cash on delivery"
          "refund": "Refunds take 5 working days after we receive the item.",
          "shipping": "Shipping is free on orders above Rs 500.",
          "warranty": "Every phone has a one-year warranty."}
QUESTIONS = ["How long do refunds take?", "Is shipping free?", "What warranty does my phone have?",
             "Can I pay cash on delivery?", "When will I get my refund?", "Do you charge for shipping?",
             "Is there a warranty on phones?", "Is COD available?", "Refund timeline please",
             "Free delivery on a Rs 800 order?", "Warranty length?", "Where is my order A1?"]
TOOL_USE = {"type": "tool_use", "id": "toolu_1", "name": "track_order", "input": {"order": "A1"}}


def answer(question):
    q = question.lower()
    for key, text in POLICY.items():
        if key in q or (key == "cod" and "cash" in q) or (key == "shipping" and "deliver" in q):
            return text
    return "Your order A1 left our warehouse today and arrives in 2 days."


def reply(request):
    """The fake model: a Messages API reply (JSON) for one request."""
    body = json.loads(request.content)
    last = body["messages"][-1]["content"]
    after_tool = isinstance(last, list) and any(b.get("type") == "tool_result" for b in last)
    question = next(m["content"] for m in body["messages"] if m["role"] == "user" and isinstance(m["content"], str))
    if "order a1" in question.lower() and not after_tool:      # first a tool call, as a real model would
        content, stop = [TOOL_USE], "tool_use"
    else:
        content, stop = [{"type": "text", "text": answer(question)}], "end_turn"
    data = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 20, "output_tokens": 12}}
    return http.Response(200, json=data)


base = importlib.import_module("anthropic._base_client")
http = getattr(base, "httpx2", None) or base.httpx            # the HTTP library this anthropic version uses
client = anthropic.Anthropic(api_key="fake-key", base_url="http://fake-model.invalid",
                             http_client=http.Client(transport=http.MockTransport(reply)))

print("patched:", shiftlens.auto(prompt_version="v1", mode="local", name="Fake Anthropic bot"))
for q in QUESTIONS:
    messages = [{"role": "user", "content": q}]
    m = client.messages.create(model="fake-model-1", max_tokens=300, system="Answer from the policy.", messages=messages)
    if m.stop_reason == "tool_use":                            # run the tool, then ask again
        messages += [{"role": "assistant", "content": [TOOL_USE]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "shipped"}]}]
        m = client.messages.create(model="fake-model-1", max_tokens=300, system="Answer from the policy.", messages=messages)
    print(f"Q: {q}\nA: {m.content[0].text}\n")
shiftlens.flush()
print('Done. Now run: shiftlens local status "Fake Anthropic bot"')
