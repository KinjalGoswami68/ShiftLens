"""Agent runs (B2): one user question, the tool steps taken for it, and the final answer.

Plain auto() groups them by itself: a reply that asks for tools opens a run, and the request
that sends the tool results back carries the tool call ids (chat `tool_call_id`, Responses
`call_id`, Anthropic `tool_use_id`) that join it to that run. The request also carries the
earlier tool calls and their results (the providers keep no conversation), so a run is rebuilt
from the request itself when this process did not see the earlier calls.

`with shiftlens.run(question) as run:` is the optional, exact way: every model call inside
the block belongs to this run, and run.tool() / run.step() add tools the model did not ask for.

Sent for each step: the tool's name, ok / failed / unknown, how long it took, whether that came
from your code ("exact") or was guessed by the SDK ("guessed"), and a keyed hash of the
arguments (to spot the same call repeated). Never sent: tool arguments, tool results, system
prompts, or the model's text between steps. The hash key is random, made on this machine and
kept in ~/.shiftlens/run_key, so the hash cannot be reversed by trying likely arguments.

A run that never gets a final answer (the app stops after a tool, or gives up) is not sent: an
empty answer would count as a bad answer. It is counted in shiftlens.stats() and the developer
is told once. A failed model call ends the run as an error, as a failed call does today.
"""
import base64
import contextvars
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path

RUN_IDLE_S = 600          # an automatic run with no new model call for 10 minutes is dropped
RUN_OPEN_MAX = 1000       # open automatic runs kept in memory; beyond this the oldest is dropped
MAX_STEPS = 100           # the server's limit per run
TOOL_MAX = 100            # characters of a tool name
UNKNOWN_TOOL = "(unknown tool)"

_current = contextvars.ContextVar("shiftlens_run", default=None)   # the run of `with shiftlens.run()`
_lock = threading.RLock()
_by_key = {}              # (call id or "resp:<response id>", question) -> automatic Run
_open = {}                # id(run) -> automatic Run, oldest first
_last_sweep = [0.0]
_hooks = {"send": None, "notice": None, "home": None, "record": None}
counts = {"runs_sent": 0, "runs_unfinished": 0}


def _g(obj, name, default=None):
    if obj is None:
        return default
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(str(_g(p, "text") or "") if not isinstance(p, str) else p for p in content)
    return str(content)


# ---- privacy: tool names and a keyed hash, nothing else about a tool call ----------------------

_key = []


def _run_key():
    """32 random bytes, made once per machine and kept next to the config; in memory only if the
    folder cannot be written (the hashes then differ per process, which only weakens repeat spotting)."""
    if _key:
        return _key[0]
    key = None
    try:
        home = Path(_hooks["home"]() if _hooks["home"] else (Path.home() / ".shiftlens"))
        path = home / "run_key"
        if path.exists():
            key = bytes.fromhex(path.read_text(encoding="utf-8").strip())
        else:
            home.mkdir(parents=True, exist_ok=True)
            key = secrets.token_bytes(32)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(key.hex())
    except FileExistsError:
        try:
            key = bytes.fromhex((home / "run_key").read_text(encoding="utf-8").strip())
        except Exception:
            key = None
    except Exception:
        key = None
    _key.append(key if key and len(key) >= 16 else secrets.token_bytes(32))
    return _key[0]


def args_hash(name, args):
    """A keyed hash of the tool's name and arguments (22 URL-safe characters), or None."""
    if args is None:
        return None
    try:
        if isinstance(args, (bytes, bytearray)):
            args = args.decode("utf-8", "replace")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        canon = args if isinstance(args, str) else json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
        mac = hmac.new(_run_key(), f"{name}\0{canon}".encode("utf-8"), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:22]
    except Exception:
        return None


_FAIL_START = re.compile(r"^\s*[\[{(\"']?\s*(error|exception|traceback|failed|failure|fatal)\b", re.I)


def guess_ok(text):
    """Did a tool call work? Guessed from its result text (status_source "guessed"): a JSON object
    with an error, ok: false, success: false or status error/failed, or text that starts with
    'error', 'exception', 'traceback' or 'failed'. Anything else counts as ok."""
    t = _text(text).strip()
    if not t:
        return True
    if t[:1] == "{":
        try:
            obj = json.loads(t)
            if isinstance(obj, dict):
                if obj.get("error") or obj.get("errors"):
                    return False
                if obj.get("ok") is False or obj.get("success") is False:
                    return False
                if str(obj.get("status", "")).lower() in ("error", "failed", "failure"):
                    return False
                return True
        except ValueError:
            pass
    return not _FAIL_START.match(t)


# ---- reading tool calls and results out of requests and replies --------------------------------

def _last_question_index(items, is_question):
    for i in range(len(items) - 1, -1, -1):
        if is_question(items[i]):
            return i
    return -1


def history(kind, kwargs):
    """The tool calls and tool results a request carries after its last real user question:
    {"calls": [(id, name, args)], "results": [(id, ok, source)], "prev": previous_response_id,
    "turns": model replies that asked for tools}."""
    out = {"calls": [], "results": [], "prev": None, "turns": 0}
    if kind == "chat":
        msgs = list(kwargs.get("messages") or [])
        start = _last_question_index(msgs, lambda m: _g(m, "role") == "user") + 1
        for m in msgs[start:]:
            role = _g(m, "role")
            if role == "assistant":
                tcs = _g(m, "tool_calls") or []
                if tcs:
                    out["turns"] += 1
                for tc in tcs:
                    fn = _g(tc, "function")
                    out["calls"].append((_g(tc, "id"), _g(fn, "name"), _g(fn, "arguments")))
            elif role == "tool":
                out["results"].append((_g(m, "tool_call_id"), guess_ok(_g(m, "content")), "guessed"))
    elif kind == "responses":
        out["prev"] = kwargs.get("previous_response_id")
        items = kwargs.get("input")
        if not isinstance(items, (list, tuple)):
            return out
        items = list(items)
        start = _last_question_index(items, lambda it: _g(it, "role") == "user") + 1
        was_call = False
        for it in items[start:]:
            t = str(_g(it, "type") or "")
            is_call = t.endswith("_call") or t == "mcp_approval_request"
            if is_call:
                if not was_call:
                    out["turns"] += 1
                name = _g(it, "name") or t[:-5] if t.endswith("_call") else t
                out["calls"].append((_g(it, "call_id") or _g(it, "id"), _g(it, "name") or name,
                                     _g(it, "arguments") if _g(it, "arguments") is not None else _g(it, "input")))
            elif t.endswith("_call_output"):
                out["results"].append((_g(it, "call_id"), guess_ok(_g(it, "output")), "guessed"))
            was_call = is_call
    elif kind == "anthropic":
        msgs = list(kwargs.get("messages") or [])

        def has_text(m):
            c = _g(m, "content")
            return _g(m, "role") == "user" and (isinstance(c, str) and c.strip() != "" or any(
                _g(b, "type") == "text" and str(_g(b, "text") or "").strip() for b in (c if isinstance(c, list) else [])))
        start = _last_question_index(msgs, has_text) + 1
        for m in msgs[start:]:
            content = _g(m, "content")
            if not isinstance(content, (list, tuple)):
                continue
            if _g(m, "role") == "assistant":
                uses = [b for b in content if _g(b, "type") == "tool_use"]
                if uses:
                    out["turns"] += 1
                out["calls"] += [(_g(b, "id"), _g(b, "name"), _g(b, "input")) for b in uses]
            elif _g(m, "role") == "user":
                for b in content:
                    if _g(b, "type") == "tool_result":
                        err = _g(b, "is_error")
                        out["results"].append((_g(b, "tool_use_id"),
                                               (not err) if err is not None else guess_ok(_g(b, "content")),
                                               "exact" if err is not None else "guessed"))
    return out


# tools a provider runs itself (its answer arrives in one call): they are not the app's tools
_PROVIDER_TOOLS = ("web_search", "web_fetch", "file_search", "code_interpreter", "code_execution", "computer_use_preview",
                   "image_generation", "mcp", "local_shell")


def offers_tools(kind, kwargs):
    """True when the request offers the model at least one of the app's own function tools (and
    does not forbid using them). Then an answer with no tool call is still a run, with zero steps
    (plain auto() sees every such question, so a tool the model stops using shows as a falling
    share). Tools the provider runs itself do not count."""
    try:
        choice = kwargs.get("tool_choice")
        if choice == "none" or (isinstance(choice, dict) and _g(choice, "type") == "none"):
            return False
        tools = list(kwargs.get("tools") or [])
        if kind == "chat":
            if kwargs.get("functions") and kwargs.get("function_call") != "none":
                return True
            return any(_g(t, "type", "function") == "function" for t in tools)
        if kind == "responses":
            return any(_g(t, "type") == "function" for t in tools)
        if kind == "anthropic":
            # client tools: custom ones (no type, or "custom") and the Anthropic-defined tools the app
            # runs (bash, text editor, computer, memory); web search / fetch / code execution run at Anthropic
            return any(not str(_g(t, "type") or "custom").startswith(_PROVIDER_TOOLS) for t in tools)
    except Exception:
        pass
    return False


def reply_calls(kind, result):
    """The tool calls a step reply asks for: [(id, name, args)]."""
    try:
        if kind == "chat":
            return [(_g(tc, "id"), _g(_g(tc, "function"), "name"), _g(_g(tc, "function"), "arguments"))
                    for tc in (result.choices[0].message.tool_calls or [])]
        if kind == "responses":
            out = []
            for it in _g(result, "output") or []:
                t = str(_g(it, "type") or "")
                if t.endswith("_call") or t == "mcp_approval_request":
                    out.append((_g(it, "call_id") or _g(it, "id"), _g(it, "name") or (t[:-5] if t.endswith("_call") else t),
                                _g(it, "arguments") if _g(it, "arguments") is not None else _g(it, "input")))
            return out
        if kind == "anthropic":
            return [(_g(b, "id"), _g(b, "name"), _g(b, "input")) for b in _g(result, "content") or []
                    if _g(b, "type") == "tool_use"]
    except Exception:
        pass
    return []


# ---- one run ----------------------------------------------------------------------------------

class Run:
    """One agent run. Use `with shiftlens.run(question) as run:` (or `async with`); or
    shiftlens.start_run(question) and run.end() yourself."""

    def __init__(self, question=None, session_id=None, context=None, tools_version=None, _auto=False):
        self.question = None if question is None else str(question)
        self.session_id, self.context, self.tools_version = session_id, context, tools_version
        self.auto = _auto
        self.t0 = self.last = time.monotonic()
        self.steps, self._by_id, self._keys = [], {}, []
        self.model_calls, self.model, self.status = 0, None, None
        self.final, self.ended, self._token = None, False, None
        self.request_id = str(uuid.uuid4())
        self._external = 0       # > 0 while an agent framework (agents_sdk.py) feeds this run

    # -- what your code can add --
    def tool(self, name, ok=None, ms=None, args=None):
        """One tool step by hand: ok True / False (None = unknown), ms, and optionally the
        arguments, which are only hashed (never sent)."""
        try:
            name = str(name or UNKNOWN_TOOL)[:TOOL_MAX]
            with _lock:
                self.steps.append({"tool": name, "ok": None if ok is None else bool(ok),
                                   "ms": None if ms is None else max(0, int(ms)), "status_source": "exact",
                                   "args_hash": args_hash(name, args)})
        except Exception:
            pass

    def step(self, name, args=None):
        """`with run.step("search", args):` times the block; an exception in it marks the step
        failed (and is raised unchanged)."""
        run = self

        class _Step:
            def __enter__(s):
                s.t = time.monotonic()
                return s

            def __exit__(s, et, ev, tb):
                run.tool(name, ok=et is None, ms=(time.monotonic() - s.t) * 1000, args=args)
                return False
        return _Step()

    def answer(self, text):
        """The answer the user saw, when it is not the model's last reply (for example a tool's
        result shown as it is)."""
        self.final = "" if text is None else str(text)

    def end(self, status=None):
        """Finish and send (once). status: "ok", "error" or "timeout"; default: ok if there is an
        answer. A run without an answer is not sent (see the module notes)."""
        with _lock:
            if self.ended:
                return
            self.ended = True
            for k in self._keys:
                if _by_key.get(k) is self:
                    del _by_key[k]
            _open.pop(id(self), None)
        if self._token is not None:
            try:
                _current.reset(self._token)
            except (ValueError, RuntimeError):
                if _current.get() is self:
                    _current.set(None)
            self._token = None
        try:
            self._send(status)
        except Exception:
            pass

    def __enter__(self):
        self._token = _current.set(self)
        return self

    def __exit__(self, et, ev, tb):
        self.end("error" if et is not None else None)
        return False

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, et, ev, tb):
        return self.__exit__(et, ev, tb)

    # -- filled in by auto() --
    def _note_call(self, cid, name, args, asked=None):
        if cid is None:
            return
        st = self._by_id.get(cid)
        name = str(name or UNKNOWN_TOOL)[:TOOL_MAX]
        if st is None:
            st = {"tool": name, "ok": None, "ms": None, "status_source": "guessed", "args_hash": args_hash(name, args),
                  "_asked": asked}
            self._by_id[cid] = st
            self.steps.append(st)
        else:
            if st["tool"] == UNKNOWN_TOOL and name != UNKNOWN_TOOL:
                st["tool"] = name
            if st["args_hash"] is None:
                st["args_hash"] = args_hash(st["tool"], args)
            if st.get("_asked") is None:
                st["_asked"] = asked

    def _note_result(self, cid, ok, source, at):
        if cid is None:
            return
        st = self._by_id.get(cid)
        if st is None:
            self._note_call(cid, None, None)
            st = self._by_id[cid]
        if st.get("_seen"):
            return
        st["_seen"] = True
        st["ok"], st["status_source"] = bool(ok), source
        if st.get("_asked") is not None and at is not None:
            st["ms"] = max(0, int((at - st["_asked"]) * 1000))

    def _send(self, status):
        status = status or self.status or ("ok" if self.final is not None else "incomplete")
        question = (self.question or "").strip()
        if status == "incomplete" or not question:
            counts["runs_unfinished"] += 1
            if _hooks["notice"]:
                _hooks["notice"]("a run with tool steps", "ended without a final answer, so it was not recorded (an "
                                 "empty answer would count as a bad one); if your app shows a tool's result to the "
                                 "user, record it with run.answer(text) inside shiftlens.run(...)")
            return
        steps = [{k: v for k, v in st.items() if not k.startswith("_")} for st in self.steps[:MAX_STEPS]]
        payload = {"question": question, "answer": self.final or "", "steps": steps,
                   "model_calls": max(self.model_calls, 0), "status": status,
                   "duration_ms": int((time.monotonic() - self.t0) * 1000), "request_id": self.request_id}
        for k, v in (("model_version", self.model), ("tools_version", self.tools_version),
                     ("session_id", self.session_id), ("context", self.context)):
            if v is not None:
                payload[k] = v
        if _hooks["send"]:
            _hooks["send"](payload)
            counts["runs_sent"] += 1


def current():
    """The run of the enclosing `with shiftlens.run(...)`, or None."""
    run = _current.get()
    return run if run is not None and not run.ended else None


# ---- automatic grouping (called by auto()'s wrappers; never raises) ------------------------------

def _register(run, key):
    """Keyed by call id and question: servers that number calls call_0, call_1... in every
    conversation reuse ids, and the question keeps those conversations apart."""
    if key and run.auto:
        for k in ((key, run.question or ""), (key, None)):      # None: the latest run with this id
            _by_key[k] = run
            run._keys.append(k)


def _sweep(now):
    """Drop automatic runs idle for RUN_IDLE_S, and the oldest beyond RUN_OPEN_MAX."""
    if now - _last_sweep[0] < 30 and len(_open) <= RUN_OPEN_MAX:
        return
    _last_sweep[0] = now
    stale = [r for r in _open.values() if now - r.last > RUN_IDLE_S]
    extra = len(_open) - len(stale) - RUN_OPEN_MAX
    if extra > 0:
        stale += [r for r in _open.values() if r not in stale][:extra]
    for r in stale:
        r.end()


def sweep(force=False):
    try:
        with _lock:
            if force:
                _last_sweep[0] = 0.0
            _sweep(time.monotonic())
    except Exception:
        pass


def begin(kind, kwargs, prompt, t0):
    """Before a model call: the run it belongs to (None: an ordinary answer), after noting the
    tool calls and results its request carries."""
    try:
        run = current()
        if run is not None and run._external:
            return run          # an agent framework records this run; the adapter stands aside
        hist = history(kind, kwargs)
        with _lock:
            _sweep(t0)
            if run is None:
                keys = [c[0] for c in hist["calls"]] + [r[0] for r in hist["results"]]
                if hist["prev"]:
                    keys.append(f"resp:{hist['prev']}")
                for key in keys:
                    # same id and same question: a reused id from another conversation does not join
                    # (a follow-up with no question of its own, e.g. only previous_response_id and the
                    # tool outputs, joins the latest run with that id)
                    run = (_by_key.get((key, prompt)) or _by_key.get((key, ""))) if prompt else _by_key.get((key, None))
                    if run is not None:
                        break
                if run is None and (hist["calls"] or hist["results"]):
                    # tool history but no open run here (another process, a stream not read to the end):
                    # rebuild the run from the request itself
                    run = Run(prompt, _auto=True)
                    run.t0, run.model_calls = t0, hist["turns"]
                    _open[id(run)] = run
            if run is None and prompt and offers_tools(kind, kwargs):
                # a fresh question with the app's tools on offer: a run, even if the model uses none
                run = Run(prompt, _auto=True)
                run.t0 = t0
                _open[id(run)] = run
            if run is None:
                return None
            for cid, name, args in hist["calls"]:
                run._note_call(cid, name, args)
                _register(run, cid)
            for cid, ok, source in hist["results"]:
                run._note_result(cid, ok, source, t0)
            run.model_calls += 1
            run.last = t0
            if not run.question and prompt:
                run.question = prompt
        return run
    except Exception:
        return None


def after_step(run, kind, prompt, t0, calls, response_id=None):
    """A reply that asks for tools: open (or continue) the run and note the calls."""
    if run is not None and run._external:
        return
    try:
        now = time.monotonic()
        with _lock:
            if run is None:
                run = Run(prompt, _auto=True)
                run.t0, run.model_calls = t0, 1
                _open[id(run)] = run
            for cid, name, args in calls or []:
                run._note_call(cid, name, args, asked=now)
                _register(run, cid)
            if response_id:
                _register(run, f"resp:{response_id}")
            run.last = now
    except Exception:
        pass


def after_answer(run, answer, model=None, status="ok"):
    """A final reply (or a failed call). True when it belongs to a run (then it is sent with the
    run, not as a separate answer)."""
    if run is None:
        return False
    if run._external:
        return True
    try:
        run.model = model or run.model
        if status != "ok":
            run.status = status
            if run.auto:
                run.final = ""
                run.end(status)
            return True
        run.status = None
        run.final = "" if answer is None else str(answer)
        if run.auto:
            run.end()
        return True
    except Exception:
        return False
