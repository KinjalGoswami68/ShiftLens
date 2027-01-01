"""C0: shiftlens.auto() against the real OpenAI (chat completions and, from C1, the Responses
API) and Groq client libraries (and, from C2, Anthropic), with a fake transport: the library's own HTTP client gets a MockTransport, so no
request leaves the machine and no key is needed.

Skipped when a library is not installed (the everyday test run). The nightly "adapters" workflow
installs the newest versions and sets SHIFTLENS_REQUIRE_LIBS=1: there a missing library, a moved
class or a changed reply shape fails the run instead of being skipped."""
import asyncio
import importlib
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

REQUIRE = os.environ.get("SHIFTLENS_REQUIRE_LIBS") == "1"
HOST_VARS = ("RENDER_GIT_COMMIT", "VERCEL_GIT_COMMIT_SHA", "RAILWAY_GIT_COMMIT_SHA", "HEROKU_BUILD_COMMIT",
             "HEROKU_SLUG_COMMIT", "NF_DEPLOYMENT_SHA", "KOYEB_GIT_SHA", "SOURCE_COMMIT", "GIT_REV", "GITHUB_SHA",
             "CI_COMMIT_SHA", "FLY_IMAGE_REF", "K_REVISION", "CONTAINER_APP_REVISION", "SHIFTLENS_REPO_URL",
             "SHIFTLENS_API_KEY", "SHIFTLENS_PROMPT_VERSION", "SHIFTLENS_MODE")
QUESTION = "How long do refunds take?"
ANSWER = "Refunds take 5 working days."


def need(name):
    """The library, or skip (fail when SHIFTLENS_REQUIRE_LIBS=1)."""
    try:
        return importlib.import_module(name)
    except ImportError:
        if REQUIRE:
            raise
        raise unittest.SkipTest(f"{name} is not installed (the nightly adapters workflow installs it)")


def http_module(lib):
    """The HTTP library the client library itself uses (httpx or its successor httpx2)."""
    base = importlib.import_module(f"{lib}._base_client")
    return getattr(base, "httpx2", None) or getattr(base, "httpx")


def sse(events):
    """A server-sent-events body: one `data:` line per event, then [DONE]."""
    return ("".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n").encode()


def chat_completion(content, tool_calls=None, model="served-model"):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1767139200, "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tool_calls else "stop"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 7, "total_tokens": 16}}


def chat_chunk(delta, finish=None):
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1767139200, "model": "served-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


TOOL_CALL = [{"id": "call_1", "type": "function", "function": {"name": "lookup_order", "arguments": "{\"id\": \"A1\"}"}}]


class Fake:
    """The MockTransport handler: replies come from a queue; every request is kept."""
    def __init__(self, hx):
        self.hx, self.replies, self.requests = hx, [], []

    def __call__(self, request):
        self.requests.append(request)
        status, body, kind = self.replies.pop(0)
        headers = {"content-type": "text/event-stream" if kind == "sse" else "application/json"}
        return self.hx.Response(status, headers=headers, content=body if kind == "sse" else json.dumps(body).encode())


class LibCase(unittest.TestCase):
    """Common set-up: a fresh SDK (hosted mode, payloads captured instead of sent), a fixed
    release and prompt_version, and the library classes restored afterwards."""
    LIB = None

    def setUp(self):
        self.lib = need(self.LIB)
        env = {k: v for k, v in os.environ.items() if k not in HOST_VARS}
        env.update(SHIFTLENS_HOME=tempfile.mkdtemp(), SHIFTLENS_RELEASE="rel-1")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        import shiftlens
        self.sl = importlib.reload(shiftlens)
        self.sent = []
        self.sl._post = lambda payload: self.sent.append(payload) or 200
        self.sl.init(api_key="sk-test")
        self.patched = self.sl.auto(prompt_version="v1")
        self.addCleanup(self.unpatch)
        self.hx = http_module(self.LIB)
        self.fake = Fake(self.hx)

    def unpatch(self):
        """Put the library's own methods back (the wrapper keeps the original in __wrapped__)."""
        for mod in list(sys.modules.values()):
            name = getattr(mod, "__name__", "")
            if not name.startswith(self.LIB + ".resources"):
                continue
            for obj in vars(mod).values():
                if isinstance(obj, type):
                    for attr in ("create", "parse", "stream"):
                        fn = obj.__dict__.get(attr)
                        if getattr(fn, "__shiftlens__", False):
                            setattr(obj, attr, fn.__wrapped__)

    def wait(self, n, timeout=5):
        end = time.monotonic() + timeout
        while len(self.sent) < n and time.monotonic() < end:
            time.sleep(0.01)
        return self.sent

    def quiet(self, seconds=0.3):
        """Nothing more is sent within `seconds` (for replies that must not be recorded)."""
        n = len(self.sent)
        time.sleep(seconds)
        return len(self.sent) == n

    def notices(self, run):
        """Run `run` with the SDK's logger captured; return the ShiftLens notices it logged."""
        logger = logging.getLogger("shiftlens")
        with self.assertLogs(logger, "WARNING") as cm:
            run()
            logger.warning("end")                        # assertLogs needs at least one line
        return [r for r in cm.output if "ShiftLens:" in r]

    def check_raw_responses(self, call, read):
        """with_raw_response / with_streaming_response: the app gets the library's raw object,
        nothing is recorded (0.3.0 recorded an empty answer as "ok"), and one line says so."""
        def go():
            for _ in range(2):
                read(call())
        logged = self.notices(go)
        self.assertTrue(self.quiet())
        self.assertEqual(self.sent, [])
        self.assertEqual(len(logged), 1, logged)          # once per call type, not once per call
        self.assertIn("not tracked", logged[0])
        self.assertIn("shiftlens.track(question, answer)", logged[0])

    def check_run(self, p, steps=(("lookup_order", True, "guessed"),), model_calls=2):
        """B2: a tool loop's final answer goes out once, as a run: question, answer, model, versions,
        and per step only the tool name, ok, timing, where ok came from and a keyed hash."""
        self.assertEqual(p["_kind"], "run")
        self.assertEqual((p["question"], p["answer"], p["model_version"], p["prompt_version"], p["release"], p["status"]),
                         (QUESTION, ANSWER, "test-model", "v1", "rel-1", "ok"))
        self.assertEqual(p["model_calls"], model_calls)
        self.assertEqual([(st["tool"], st["ok"], st["status_source"]) for st in p["steps"]], list(steps))
        for st in p["steps"]:
            self.assertEqual(set(st), {"tool", "ok", "ms", "status_source", "args_hash"})
            self.assertRegex(st["args_hash"], r"^[A-Za-z0-9_-]{22}$")
            self.assertGreaterEqual(st["ms"], 0)
        blob = json.dumps(p)
        for private in ("A1", "5 days", '\\"days\\": 5', "Be brief", "Find an order"):   # arguments, results, system text
            self.assertNotIn(private, blob)

    def check_payload(self, p, answer=ANSWER, model="test-model"):
        self.assertEqual(p["prompt"], QUESTION)
        self.assertEqual(p["response"], answer)
        self.assertEqual(p["model_version"], model)
        self.assertEqual(p["prompt_version"], "v1")
        self.assertEqual(p["release"], "rel-1")
        self.assertTrue(p["request_id"])


class ChatCompletionsMixin:
    """The same checks for every OpenAI-compatible chat client (OpenAI, Groq)."""
    CLIENT = ASYNC_CLIENT = ERROR = None

    def client(self, asynchronous=False):
        cls = getattr(self.lib, self.ASYNC_CLIENT if asynchronous else self.CLIENT)
        http = (self.hx.AsyncClient if asynchronous else self.hx.Client)(transport=self.hx.MockTransport(self.fake))
        return cls(api_key="test-key", base_url="http://fake.test/v1", http_client=http, max_retries=0)

    def ask(self, c, **kw):
        return c.chat.completions.create(model="test-model", messages=[{"role": "system", "content": "Be brief."},
                                                                       {"role": "user", "content": QUESTION}], **kw)

    def test_the_class_we_patch_is_still_there(self):
        self.assertIn(f"{self.LIB}.Completions", self.patched)
        self.assertIn(f"{self.LIB}.AsyncCompletions", self.patched)

    def test_answer_model_prompt_version_and_release(self):
        self.fake.replies.append((200, chat_completion(ANSWER), "json"))
        result = self.ask(self.client())
        self.assertEqual(type(result).__name__, "ChatCompletion")      # the app gets the library's own object
        self.assertEqual(result.choices[0].message.content, ANSWER)
        self.check_payload(self.wait(1)[0])
        self.assertEqual(len(self.fake.requests), 1)                   # one request, not a retry or a copy

    def test_tool_only_reply_is_not_sent_as_an_answer(self):
        self.fake.replies += [(200, chat_completion(None, TOOL_CALL), "json"), (200, chat_completion(ANSWER), "json")]
        c = self.client()
        first = self.ask(c, tools=[{"type": "function", "function": {"name": "lookup_order", "parameters": {"type": "object"}}}])
        self.assertTrue(first.choices[0].message.tool_calls)
        self.assertTrue(self.quiet())
        self.ask(c)
        sent = self.wait(1)
        self.assertEqual(len(sent), 1)
        self.check_payload(sent[0])

    def test_tool_loop_is_sent_once_as_a_run(self):
        self.fake.replies += [(200, chat_completion(None, TOOL_CALL), "json"), (200, chat_completion(ANSWER), "json")]
        c = self.client()
        tools = [{"type": "function", "function": {"name": "lookup_order", "parameters": {"type": "object"}}}]
        first = self.ask(c, tools=tools)
        self.assertEqual(first.choices[0].message.tool_calls[0].id, "call_1")
        self.assertTrue(self.quiet())
        c.chat.completions.create(model="test-model", tools=tools, messages=[
            {"role": "system", "content": "Be brief."}, {"role": "user", "content": QUESTION},
            {"role": "assistant", "content": None, "tool_calls": TOOL_CALL},
            {"role": "tool", "tool_call_id": "call_1", "content": "{\"days\": 5}"}])
        sent = self.wait(1)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.check_run(sent[0])

    def test_stream_passes_every_chunk_and_records_the_joined_text(self):
        parts = ["Refunds take ", "5 working ", "days."]
        self.fake.replies.append((200, sse([chat_chunk({"role": "assistant", "content": ""})]
                                           + [chat_chunk({"content": t}) for t in parts]
                                           + [chat_chunk({}, finish="stop")]), "sse"))
        got = [ch.choices[0].delta.content for ch in self.ask(self.client(), stream=True) if ch.choices]
        self.assertEqual("".join(x or "" for x in got), ANSWER)
        self.check_payload(self.wait(1)[0])

    def test_streamed_tool_call_is_not_sent(self):
        self.fake.replies.append((200, sse([chat_chunk({"role": "assistant", "tool_calls": [
            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "lookup_order", "arguments": "{}"}}]}),
            chat_chunk({}, finish="tool_calls")]), "sse"))
        list(self.ask(self.client(), stream=True))
        self.assertTrue(self.quiet())

    def test_async(self):
        self.fake.replies.append((200, chat_completion(ANSWER), "json"))

        async def go():
            return await self.ask(self.client(asynchronous=True))
        result = asyncio.run(go())
        self.assertEqual(result.choices[0].message.content, ANSWER)
        self.check_payload(self.wait(1)[0])

    def test_provider_error_reaches_the_app_unchanged_and_is_recorded(self):
        self.fake.replies.append((500, {"error": {"message": "boom", "type": "server_error"}}, "json"))
        with self.assertRaises(getattr(self.lib, self.ERROR)):
            self.ask(self.client())
        p = self.wait(1)[0]
        self.assertEqual((p["status"], p["response"], p["prompt"]), ("error", "", QUESTION))

    def test_a_shiftlens_failure_never_breaks_the_call(self):
        self.fake.replies.append((200, chat_completion(ANSWER), "json"))
        with mock.patch.object(self.sl, "track", side_effect=RuntimeError("shiftlens is broken")):
            result = self.ask(self.client())
        self.assertEqual(result.choices[0].message.content, ANSWER)


    def test_raw_response_is_not_recorded_and_the_developer_is_told_once(self):
        self.fake.replies += [(200, chat_completion(ANSWER), "json")] * 2
        c = self.client()
        raw = lambda: c.chat.completions.with_raw_response.create(
            model="test-model", messages=[{"role": "user", "content": QUESTION}])
        self.check_raw_responses(raw, lambda r: self.assertEqual(r.parse().choices[0].message.content, ANSWER))

    def test_streaming_response_is_not_recorded_and_the_developer_is_told_once(self):
        self.fake.replies += [(200, chat_completion(ANSWER), "json")] * 2
        c = self.client()

        def call():
            with c.chat.completions.with_streaming_response.create(
                    model="test-model", messages=[{"role": "user", "content": QUESTION}]) as r:
                return r.read()
        self.check_raw_responses(call, lambda body: self.assertIn(ANSWER.encode(), body))


def answer_model():
    """A pydantic model for the parse() helpers (pydantic comes with every one of these libraries)."""
    import pydantic

    class Refund(pydantic.BaseModel):
        days: int
    return Refund


JSON_ANSWER = '{"days": 5}'


class OpenAIChat(ChatCompletionsMixin, LibCase):
    LIB, CLIENT, ASYNC_CLIENT, ERROR = "openai", "OpenAI", "AsyncOpenAI", "InternalServerError"


    def test_parse_helper_records_the_answer(self):
        self.fake.replies.append((200, chat_completion(JSON_ANSWER), "json"))
        result = self.client().chat.completions.parse(
            model="test-model", messages=[{"role": "user", "content": QUESTION}], response_format=answer_model())
        self.assertEqual(result.choices[0].message.parsed.days, 5)        # the app's parsed object is intact
        sent = self.wait(1)
        self.check_payload(sent[0], answer=JSON_ANSWER)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.assertIn("openai.Completions.parse", self.patched)
        self.assertIn("openai.AsyncCompletions.parse", self.patched)

    def test_async_parse_helper(self):
        self.fake.replies.append((200, chat_completion(JSON_ANSWER), "json"))
        result = asyncio.run(self.client(asynchronous=True).chat.completions.parse(
            model="test-model", messages=[{"role": "user", "content": QUESTION}], response_format=answer_model()))
        self.assertEqual(result.choices[0].message.parsed.days, 5)
        self.check_payload(self.wait(1)[0], answer=JSON_ANSWER)

    def test_stream_helper_records_once(self):
        """chat.completions.stream() calls create(stream=True) inside: one record, not two."""
        chunks = [chat_chunk({"role": "assistant", "content": "Refunds take "}), chat_chunk({"content": "5 working days."}),
                  chat_chunk({}, finish="stop")]
        self.fake.replies.append((200, sse(chunks), "sse"))
        with self.client().chat.completions.stream(model="test-model",
                                                   messages=[{"role": "user", "content": QUESTION}]) as stream:
            for _ in stream:
                pass
            self.assertEqual(stream.get_final_completion().choices[0].message.content, ANSWER)
        sent = self.wait(1)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.check_payload(sent[0])


class GroqChat(ChatCompletionsMixin, LibCase):
    LIB, CLIENT, ASYNC_CLIENT, ERROR = "groq", "Groq", "AsyncGroq", "InternalServerError"


def response_obj(output, status="completed", model="served-model"):
    return {"id": "resp_1", "object": "response", "created_at": 1767139200, "model": model, "status": status,
            "output": output, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "error": None,
            "incomplete_details": None, "instructions": None, "metadata": {}, "temperature": 1.0, "top_p": 1.0}


def message_item(text):
    return {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


FUNCTION_CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "lookup_order",
                 "arguments": "{\"id\": \"A1\"}", "status": "completed"}
WEB_SEARCH = {"type": "web_search_call", "id": "ws_1", "status": "completed"}


def response_events(parts, final_output):
    events = [{"type": "response.created", "sequence_number": 0, "response": response_obj([], status="in_progress")}]
    for i, t in enumerate(parts, 1):
        events.append({"type": "response.output_text.delta", "sequence_number": i, "item_id": "msg_1",
                       "output_index": 0, "content_index": 0, "delta": t, "logprobs": []})
    events.append({"type": "response.completed", "sequence_number": len(parts) + 1, "response": response_obj(final_output)})
    return events


class OpenAIResponses(LibCase):
    """C1: client.responses.create behaves like chat completions for ShiftLens."""
    LIB = "openai"

    def client(self, asynchronous=False):
        cls = self.lib.AsyncOpenAI if asynchronous else self.lib.OpenAI
        http = (self.hx.AsyncClient if asynchronous else self.hx.Client)(transport=self.hx.MockTransport(self.fake))
        return cls(api_key="test-key", base_url="http://fake.test/v1", http_client=http, max_retries=0)

    def ask(self, c, **kw):
        kw.setdefault("input", QUESTION)
        return c.responses.create(model="test-model", instructions="Be brief.", **kw)

    def test_the_class_we_patch_is_still_there(self):
        self.assertIn("openai.Responses", self.patched)
        self.assertIn("openai.AsyncResponses", self.patched)

    def test_answer_model_prompt_version_and_release(self):
        self.fake.replies.append((200, response_obj([message_item(ANSWER)]), "json"))
        result = self.ask(self.client())
        self.assertEqual(type(result).__name__, "Response")
        self.assertEqual(result.output_text, ANSWER)
        self.check_payload(self.wait(1)[0])
        self.assertTrue(str(self.fake.requests[0].url).endswith("/responses"))

    def test_question_from_a_list_of_input_items(self):
        self.fake.replies.append((200, response_obj([message_item(ANSWER)]), "json"))
        self.ask(self.client(), input=[{"role": "developer", "content": "Be brief."},
                                       {"role": "user", "content": [{"type": "input_text", "text": QUESTION}]}])
        self.check_payload(self.wait(1)[0])

    def test_tool_step_is_not_sent_and_the_answer_after_it_is(self):
        self.fake.replies += [(200, response_obj([FUNCTION_CALL]), "json"), (200, response_obj([message_item(ANSWER)]), "json")]
        c = self.client()
        tools = [{"type": "function", "name": "lookup_order", "parameters": {"type": "object"}}]
        first = self.ask(c, tools=tools)
        self.assertEqual(first.output[0].type, "function_call")
        self.assertTrue(self.quiet())
        self.ask(c, tools=tools, input=[{"role": "user", "content": QUESTION}, FUNCTION_CALL,
                                        {"type": "function_call_output", "call_id": "call_1", "output": "{\"days\": 5}"}])
        sent = self.wait(1)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.check_run(sent[0])

    def test_tool_loop_with_previous_response_id(self):
        """The follow-up carries only the tool output and previous_response_id: joined through the response id."""
        self.fake.replies += [(200, response_obj([FUNCTION_CALL]), "json"), (200, response_obj([message_item(ANSWER)]), "json")]
        c = self.client()
        first = self.ask(c, tools=[{"type": "function", "name": "lookup_order", "parameters": {"type": "object"}}])
        self.ask(c, previous_response_id=first.id,
                 input=[{"type": "function_call_output", "call_id": "call_1", "output": "error: order service down"}])
        p = self.wait(1)[0]
        self.assertEqual((p["_kind"], p["question"], p["answer"], p["model_calls"]), ("run", QUESTION, ANSWER, 2))
        self.assertEqual([(st["tool"], st["ok"], st["status_source"]) for st in p["steps"]], [("lookup_order", False, "guessed")])

    def test_provider_run_tools_still_count_as_an_answer(self):
        self.fake.replies.append((200, response_obj([WEB_SEARCH, message_item(ANSWER)]), "json"))
        self.ask(self.client(), tools=[{"type": "web_search"}])
        self.check_payload(self.wait(1)[0])

    def test_background_response_is_not_an_answer_yet(self):
        self.fake.replies.append((200, response_obj([], status="queued"), "json"))
        self.ask(self.client(), background=True)
        self.assertTrue(self.quiet())

    def test_stream_passes_every_event_and_records_the_answer(self):
        parts = ["Refunds take ", "5 working ", "days."]
        self.fake.replies.append((200, sse(response_events(parts, [message_item(ANSWER)])), "sse"))
        events = list(self.ask(self.client(), stream=True))
        self.assertEqual([e.type for e in events][:2], ["response.created", "response.output_text.delta"])
        self.assertEqual("".join(e.delta for e in events if e.type == "response.output_text.delta"), ANSWER)
        self.check_payload(self.wait(1)[0])

    def test_streamed_tool_step_is_not_sent(self):
        events = [{"type": "response.created", "sequence_number": 0, "response": response_obj([], status="in_progress")},
                  {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": FUNCTION_CALL},
                  {"type": "response.completed", "sequence_number": 2, "response": response_obj([FUNCTION_CALL])}]
        self.fake.replies.append((200, sse(events), "sse"))
        list(self.ask(self.client(), stream=True))
        self.assertTrue(self.quiet())

    def test_async_and_async_stream(self):
        self.fake.replies += [(200, response_obj([message_item(ANSWER)]), "json"),
                              (200, sse(response_events(["Refunds take 5 ", "working days."], [message_item(ANSWER)])), "sse")]

        async def go():
            c = self.client(asynchronous=True)
            first = await self.ask(c)
            stream = await self.ask(c, stream=True)
            return first, [e async for e in stream]
        first, events = asyncio.run(go())
        self.assertEqual(first.output_text, ANSWER)
        self.assertEqual(events[-1].type, "response.completed")
        sent = self.wait(2)
        self.assertEqual(len(sent), 2)
        for p in sent:
            self.check_payload(p)

    def test_provider_error_reaches_the_app_unchanged_and_is_recorded(self):
        self.fake.replies.append((500, {"error": {"message": "boom", "type": "server_error"}}, "json"))
        with self.assertRaises(self.lib.InternalServerError):
            self.ask(self.client())
        p = self.wait(1)[0]
        self.assertEqual((p["status"], p["response"], p["prompt"]), ("error", "", QUESTION))

    def test_a_shiftlens_failure_never_breaks_the_call(self):
        self.fake.replies.append((200, response_obj([message_item(ANSWER)]), "json"))
        with mock.patch.object(self.sl, "track", side_effect=RuntimeError("shiftlens is broken")):
            self.assertEqual(self.ask(self.client()).output_text, ANSWER)


    def test_parse_helper_records_the_answer(self):
        self.fake.replies.append((200, response_obj([message_item(JSON_ANSWER)]), "json"))
        result = self.client().responses.parse(model="test-model", input=QUESTION, text_format=answer_model())
        self.assertEqual(result.output_parsed.days, 5)
        sent = self.wait(1)
        self.check_payload(sent[0], answer=JSON_ANSWER)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.assertIn("openai.Responses.parse", self.patched)
        self.assertIn("openai.AsyncResponses.parse", self.patched)

    def test_async_parse_helper(self):
        self.fake.replies.append((200, response_obj([message_item(JSON_ANSWER)]), "json"))
        result = asyncio.run(self.client(asynchronous=True).responses.parse(
            model="test-model", input=QUESTION, text_format=answer_model()))
        self.assertEqual(result.output_parsed.days, 5)
        self.check_payload(self.wait(1)[0], answer=JSON_ANSWER)

    def test_stream_helper_records_once(self):
        """responses.stream() calls create(stream=True) inside: one record, not two."""
        item = {**message_item(""), "status": "in_progress", "content": []}
        part = {"type": "output_text", "text": "", "annotations": []}
        parts = ["Refunds take ", "5 working days."]
        ev = [{"type": "response.created", "response": response_obj([], status="in_progress")},
              {"type": "response.output_item.added", "output_index": 0, "item": item},
              {"type": "response.content_part.added", "item_id": "msg_1", "output_index": 0, "content_index": 0, "part": part}]
        ev += [{"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0,
                "delta": t, "logprobs": []} for t in parts]
        ev += [{"type": "response.output_text.done", "item_id": "msg_1", "output_index": 0, "content_index": 0,
                "text": ANSWER, "logprobs": []},
               {"type": "response.content_part.done", "item_id": "msg_1", "output_index": 0, "content_index": 0,
                "part": {**part, "text": ANSWER}},
               {"type": "response.output_item.done", "output_index": 0, "item": message_item(ANSWER)},
               {"type": "response.completed", "response": response_obj([message_item(ANSWER)])}]
        for i, e in enumerate(ev):
            e["sequence_number"] = i
        self.fake.replies.append((200, sse(ev), "sse"))
        with self.client().responses.stream(model="test-model", input=QUESTION) as stream:
            for _ in stream:
                pass
            self.assertEqual(stream.get_final_response().output_text, ANSWER)
        sent = self.wait(1)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.check_payload(sent[0])

    def test_raw_response_is_not_recorded_and_the_developer_is_told_once(self):
        self.fake.replies += [(200, response_obj([message_item(ANSWER)]), "json")] * 2
        c = self.client()
        self.check_raw_responses(lambda: c.responses.with_raw_response.create(model="test-model", input=QUESTION),
                                 lambda r: self.assertEqual(r.parse().output_text, ANSWER))


def anthropic_message(content, stop="end_turn", model="served-model"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 7}}


TEXT = [{"type": "text", "text": ANSWER}]
TOOL_USE = {"type": "tool_use", "id": "toolu_1", "name": "lookup_order", "input": {"id": "A1"}}


def named_sse(events):
    """Anthropic's stream: every event has an `event:` line with its type."""
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def anthropic_events(parts, stop="end_turn", tool=False):
    ev = [{"type": "message_start", "message": anthropic_message([], stop=None)}]
    if tool:
        ev += [{"type": "content_block_start", "index": 0, "content_block": {**TOOL_USE, "input": {}}},
               {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
               {"type": "content_block_stop", "index": 0}]
    else:
        ev.append({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        ev += [{"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t}} for t in parts]
        ev.append({"type": "content_block_stop", "index": 0})
    ev += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 7}},
           {"type": "message_stop"}]
    return ev


class AnthropicMessages(LibCase):
    """C2: client.messages.create behaves like chat completions for ShiftLens."""
    LIB = "anthropic"

    def client(self, asynchronous=False):
        cls = self.lib.AsyncAnthropic if asynchronous else self.lib.Anthropic
        http = (self.hx.AsyncClient if asynchronous else self.hx.Client)(transport=self.hx.MockTransport(self.fake))
        return cls(api_key="test-key", base_url="http://fake.test", http_client=http, max_retries=0)

    def ask(self, c, messages=None, **kw):
        return c.messages.create(model="test-model", max_tokens=200, system="Be brief.",
                                 messages=messages or [{"role": "user", "content": QUESTION}], **kw)

    def test_the_class_we_patch_is_still_there(self):
        self.assertIn("anthropic.Messages", self.patched)
        self.assertIn("anthropic.AsyncMessages", self.patched)

    def test_answer_model_prompt_version_and_release(self):
        self.fake.replies.append((200, anthropic_message(TEXT), "json"))
        result = self.ask(self.client())
        self.assertEqual(type(result).__name__, "Message")
        self.assertEqual(result.content[0].text, ANSWER)
        self.check_payload(self.wait(1)[0])
        self.assertTrue(str(self.fake.requests[0].url).endswith("/v1/messages"))

    def test_question_from_content_blocks(self):
        self.fake.replies.append((200, anthropic_message(TEXT), "json"))
        self.ask(self.client(), messages=[{"role": "user", "content": [{"type": "text", "text": QUESTION}]}])
        self.check_payload(self.wait(1)[0])

    def test_tool_step_is_not_sent_and_the_answer_after_it_is(self):
        self.fake.replies += [(200, anthropic_message([TOOL_USE], stop="tool_use"), "json"),
                              (200, anthropic_message(TEXT), "json")]
        c = self.client()
        tools = [{"name": "lookup_order", "description": "Find an order", "input_schema": {"type": "object"}}]
        first = self.ask(c, tools=tools)
        self.assertEqual(first.stop_reason, "tool_use")
        self.assertTrue(self.quiet())
        self.ask(c, tools=tools, messages=[
            {"role": "user", "content": QUESTION}, {"role": "assistant", "content": [TOOL_USE]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "5 days"}]}])
        sent = self.wait(1)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.check_run(sent[0])                           # the question, not the tool result

    def test_tool_result_is_error_is_exact(self):
        self.fake.replies += [(200, anthropic_message([TOOL_USE], stop="tool_use"), "json"),
                              (200, anthropic_message(TEXT), "json")]
        c = self.client()
        self.ask(c)
        self.ask(c, messages=[
            {"role": "user", "content": QUESTION}, {"role": "assistant", "content": [TOOL_USE]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "5 days", "is_error": True}]}])
        self.check_run(self.wait(1)[0], steps=(("lookup_order", False, "exact"),))

    def test_pause_turn_is_not_an_answer_yet(self):
        self.fake.replies.append((200, anthropic_message([{"type": "server_tool_use", "id": "srv_1", "name": "web_search",
                                                           "input": {"query": "refunds"}}], stop="pause_turn"), "json"))
        self.ask(self.client())
        self.assertTrue(self.quiet())

    def test_provider_run_tools_still_count_as_an_answer(self):
        self.fake.replies.append((200, anthropic_message([
            {"type": "server_tool_use", "id": "srv_1", "name": "web_search", "input": {"query": "refunds"}},
            {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []}, *TEXT]), "json"))
        self.ask(self.client())
        self.check_payload(self.wait(1)[0])

    def test_stream_passes_every_event_and_records_the_answer(self):
        self.fake.replies.append((200, named_sse(anthropic_events(["Refunds take ", "5 working ", "days."])), "sse"))
        events = list(self.ask(self.client(), stream=True))
        self.assertEqual(events[0].type, "message_start")
        self.assertEqual("".join(e.delta.text for e in events if e.type == "content_block_delta"), ANSWER)
        self.check_payload(self.wait(1)[0])

    def test_streamed_tool_step_is_not_sent(self):
        self.fake.replies.append((200, named_sse(anthropic_events([], stop="tool_use", tool=True)), "sse"))
        list(self.ask(self.client(), stream=True))
        self.assertTrue(self.quiet())

    def test_async_and_async_stream(self):
        self.fake.replies += [(200, anthropic_message(TEXT), "json"),
                              (200, named_sse(anthropic_events(["Refunds take 5 ", "working days."])), "sse")]

        async def go():
            c = self.client(asynchronous=True)
            first = await self.ask(c)
            stream = await self.ask(c, stream=True)
            return first, [e async for e in stream]
        first, events = asyncio.run(go())
        self.assertEqual(first.content[0].text, ANSWER)
        self.assertEqual(events[-1].type, "message_stop")
        sent = self.wait(2)
        self.assertEqual(len(sent), 2)
        for p in sent:
            self.check_payload(p)

    def test_provider_error_reaches_the_app_unchanged_and_is_recorded(self):
        self.fake.replies.append((500, {"type": "error", "error": {"type": "api_error", "message": "boom"}}, "json"))
        with self.assertRaises(self.lib.InternalServerError):
            self.ask(self.client())
        p = self.wait(1)[0]
        self.assertEqual((p["status"], p["response"], p["prompt"]), ("error", "", QUESTION))

    def test_a_shiftlens_failure_never_breaks_the_call(self):
        self.fake.replies.append((200, anthropic_message(TEXT), "json"))
        with mock.patch.object(self.sl, "track", side_effect=RuntimeError("shiftlens is broken")):
            self.assertEqual(self.ask(self.client()).content[0].text, ANSWER)


    def test_parse_helper_records_the_answer(self):
        self.fake.replies.append((200, anthropic_message([{"type": "text", "text": JSON_ANSWER}]), "json"))
        result = self.client().messages.parse(model="test-model", max_tokens=200, output_format=answer_model(),
                                              messages=[{"role": "user", "content": QUESTION}])
        self.assertEqual(result.parsed_output.days, 5)
        sent = self.wait(1)
        self.check_payload(sent[0], answer=JSON_ANSWER)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.assertIn("anthropic.Messages.parse", self.patched)
        self.assertIn("anthropic.AsyncMessages.parse", self.patched)

    def test_async_parse_helper(self):
        self.fake.replies.append((200, anthropic_message([{"type": "text", "text": JSON_ANSWER}]), "json"))
        result = asyncio.run(self.client(asynchronous=True).messages.parse(
            model="test-model", max_tokens=200, output_format=answer_model(),
            messages=[{"role": "user", "content": QUESTION}]))
        self.assertEqual(result.parsed_output.days, 5)
        self.check_payload(self.wait(1)[0], answer=JSON_ANSWER)

    def stream(self, c, **kw):
        return c.messages.stream(model="test-model", max_tokens=200, system="Be brief.",
                                 messages=[{"role": "user", "content": QUESTION}], **kw)

    def test_stream_helper_passes_the_text_and_records_the_answer_once(self):
        self.fake.replies.append((200, named_sse(anthropic_events(["Refunds take ", "5 working ", "days."])), "sse"))
        with self.stream(self.client()) as stream:
            text = "".join(stream.text_stream)
            final = stream.get_final_message()
        self.assertEqual(text, ANSWER)
        self.assertEqual(type(final).__name__, "ParsedMessage")
        sent = self.wait(1)
        self.assertTrue(self.quiet())
        self.assertEqual(len(sent), 1)
        self.check_payload(sent[0])
        self.assertIn("anthropic.Messages.stream", self.patched)
        self.assertIn("anthropic.AsyncMessages.stream", self.patched)

    def test_stream_helper_with_only_get_final_message(self):
        self.fake.replies.append((200, named_sse(anthropic_events(["Refunds take 5 working days."])), "sse"))
        with self.stream(self.client()) as stream:
            self.assertEqual(stream.get_final_message().content[0].text, ANSWER)
        self.check_payload(self.wait(1)[0])

    def test_stream_helper_tool_step_is_not_sent(self):
        self.fake.replies.append((200, named_sse(anthropic_events([], stop="tool_use", tool=True)), "sse"))
        with self.stream(self.client()) as stream:
            self.assertEqual(stream.get_final_message().stop_reason, "tool_use")
        self.assertTrue(self.quiet())

    def test_async_stream_helper(self):
        self.fake.replies.append((200, named_sse(anthropic_events(["Refunds take ", "5 working days."])), "sse"))

        async def go():
            async with self.stream(self.client(asynchronous=True)) as stream:
                return "".join([t async for t in stream.text_stream])
        self.assertEqual(asyncio.run(go()), ANSWER)
        self.check_payload(self.wait(1)[0])

    def test_stream_helper_provider_error_reaches_the_app_and_is_recorded(self):
        self.fake.replies.append((500, {"type": "error", "error": {"type": "api_error", "message": "boom"}}, "json"))
        with self.assertRaises(self.lib.InternalServerError):
            with self.stream(self.client()) as stream:
                stream.get_final_message()
        p = self.wait(1)[0]
        self.assertEqual((p["status"], p["response"], p["prompt"]), ("error", "", QUESTION))

    def test_stream_helper_app_error_inside_the_block_is_not_recorded(self):
        """The app's own exception inside the `with` block: re-raised unchanged, nothing recorded."""
        self.fake.replies.append((200, named_sse(anthropic_events(["Refunds take 5 working days."])), "sse"))
        with self.assertRaises(KeyError):
            with self.stream(self.client()) as stream:
                next(iter(stream.text_stream))
                raise KeyError("the app's own bug")
        self.assertTrue(self.quiet())

    def test_raw_response_is_not_recorded_and_the_developer_is_told_once(self):
        self.fake.replies += [(200, anthropic_message(TEXT), "json")] * 2
        c = self.client()
        raw = lambda: c.messages.with_raw_response.create(model="test-model", max_tokens=200,
                                                          messages=[{"role": "user", "content": QUESTION}])
        self.check_raw_responses(raw, lambda r: self.assertEqual(r.parse().content[0].text, ANSWER))


class Versions(unittest.TestCase):
    def test_print_the_versions_tested(self):
        found = {}
        for name in ("openai", "groq", "anthropic"):
            try:
                found[name] = importlib.import_module(name).__version__
            except ImportError:
                found[name] = "not installed"
        print("\nadapter libraries:", ", ".join(f"{k} {v}" for k, v in found.items()))


if __name__ == "__main__":
    unittest.main()
