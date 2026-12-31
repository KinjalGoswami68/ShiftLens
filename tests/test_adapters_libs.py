"""C0: shiftlens.auto() against the real OpenAI and Groq client libraries (and, from C2,
Anthropic), with a fake transport: the library's own HTTP client gets a MockTransport, so no
request leaves the machine and no key is needed.

Skipped when a library is not installed (the everyday test run). The nightly "adapters" workflow
installs the newest versions and sets SHIFTLENS_REQUIRE_LIBS=1: there a missing library, a moved
class or a changed reply shape fails the run instead of being skipped."""
import asyncio
import importlib
import json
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
                    for attr in ("create", "stream"):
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


class OpenAIChat(ChatCompletionsMixin, LibCase):
    LIB, CLIENT, ASYNC_CLIENT, ERROR = "openai", "OpenAI", "AsyncOpenAI", "InternalServerError"


class GroqChat(ChatCompletionsMixin, LibCase):
    LIB, CLIENT, ASYNC_CLIENT, ERROR = "groq", "Groq", "AsyncGroq", "InternalServerError"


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
