"""C4: LangChain and LangGraph (langchain-core), feeding the run recorder (runs.py). auto() sets it
up when langchain-core is installed: one callback handler, added to every LangChain call through
langchain-core's own configure hook (register_configure_hook), so the app passes nothing. If the
app also passes the handler in `callbacks=`, LangChain keeps one.

- One top-level invoke (a chain, a LangGraph graph, or a chat model called on its own) is one run:
  the question from its input, the answer from its output (or the model's last text reply).
- Tools are steps (failed exactly when the tool raised or returned an error ToolMessage, else
  guessed from the result); retrievers are steps too, and the documents they return are sent as
  the run's context (used for a spot-check, never stored, as with track(context=...)).
- Chat model calls are counted; inside the run the OpenAI adapter stands aside.
- A graph stopped by an interrupt (waiting for a human) has no answer yet and is not sent.
- Not sent, as everywhere: tool arguments, tool results, prompts and system messages, the
  model's text between steps.
"""
import contextvars
import importlib
import threading
import time

from . import runs as _runs

_state = {"installed": False, "handler": None, "hook": None}
LABELS = ["langchain.callbacks"]
ANSWER_KEYS = ("output", "answer", "result", "response", "text", "generation", "final_answer")
QUESTION_KEYS = ("input", "question", "query", "message", "text", "prompt", "user_input")
CONTEXT_DOCS_MAX = 20


def installed():
    try:
        import importlib.metadata as md
        md.version("langchain-core")
        return True
    except Exception:
        return False


# ---- reading questions and answers --------------------------------------------------------------

def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        out = []
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif _get(part, "type") in (None, "text", "output_text"):
                out.append(str(_get(part, "text") or ""))
        return "".join(out)
    return str(content)


def _role(msg):
    """'human' / 'ai' / 'tool' / 'system' for LangChain messages, tuples and OpenAI-style dicts."""
    if isinstance(msg, (list, tuple)) and len(msg) == 2 and isinstance(msg[0], str):
        r = msg[0]
    else:
        r = _get(msg, "type") or _get(msg, "role")
    return {"user": "human", "assistant": "ai"}.get(r, r)


def _content(msg):
    if isinstance(msg, (list, tuple)) and len(msg) == 2 and isinstance(msg[0], str):
        return _text(msg[1])
    return _text(_get(msg, "content"))


def _last(messages, role):
    for m in reversed(list(messages or [])):
        if _role(m) == role:
            if role == "ai" and (_get(m, "tool_calls") or []):
                continue                       # a tool request, not an answer
            text = _content(m).strip()
            if text:
                return text
    return None


def question_of(inputs):
    try:
        if isinstance(inputs, str):
            return inputs.strip() or None
        if isinstance(inputs, (list, tuple)):
            return _last(inputs, "human")
        if isinstance(inputs, dict):
            if isinstance(inputs.get("messages"), (list, tuple)):
                return _last(inputs["messages"], "human")
            for key in QUESTION_KEYS:
                if isinstance(inputs.get(key), str) and inputs[key].strip():
                    return inputs[key].strip()
            strings = [v for v in inputs.values() if isinstance(v, str) and v.strip()]
            return strings[0].strip() if len(strings) == 1 else None
        if _role(inputs) == "human":
            return _content(inputs).strip() or None
    except Exception:
        pass
    return None


def answer_of(outputs):
    """The answer a top-level call returned, or None (then the model's last text reply is used)."""
    try:
        if isinstance(outputs, str):
            return outputs
        if isinstance(outputs, dict):
            if "__interrupt__" in outputs:
                return None
            if isinstance(outputs.get("messages"), (list, tuple)):
                return _last(outputs["messages"], "ai")
            for key in ANSWER_KEYS:
                v = outputs.get(key)
                if isinstance(v, str):
                    return v
                if v is not None and _role(v) == "ai":
                    return _content(v)
            return None
        if _role(outputs) == "ai" and not (_get(outputs, "tool_calls") or []):
            return _content(outputs)
    except Exception:
        pass
    return None


def to_chat(messages):
    """LangChain messages as chat-completions messages, for runs.history()."""
    out = []
    for m in messages or []:
        role = {"human": "user", "ai": "assistant"}.get(_role(m), _role(m))
        item = {"role": role, "content": _content(m)}
        if role == "assistant":
            calls = _get(m, "tool_calls") or []
            if calls:
                item["tool_calls"] = [{"id": _get(tc, "id"), "type": "function",
                                       "function": {"name": _get(tc, "name"), "arguments": _get(tc, "args")}}
                                      for tc in calls]
        elif role == "tool":
            item["tool_call_id"] = _get(m, "tool_call_id")
            if _get(m, "status") == "error":
                item["content"] = "error: " + item["content"]
        out.append(item)
    return out


_STAND_ASIDE = _runs.Run()          # current() while LangChain calls a model: the provider adapter stands aside
_STAND_ASIDE._external = 1


def _interrupted(outputs):
    return isinstance(outputs, dict) and "__interrupt__" in outputs


def _model_name(serialized, kwargs):
    meta = kwargs.get("metadata") or {}
    name = meta.get("ls_model_name")
    if not name and isinstance(serialized, dict):
        kw = serialized.get("kwargs") or {}
        name = kw.get("model") or kw.get("model_name") or kw.get("model_id")
    return str(name)[:200] if name else None


# ---- the handler ---------------------------------------------------------------------------------------

class _Rec:
    """One top-level LangChain call."""
    def __init__(self, run, own, nested, token):
        self.run, self.own, self.nested, self.token = run, own, nested, token
        self.ids, self.last_text, self.docs = set(), None, []
        self.asked = {}            # tool call id -> the step the model asked for


def _make_handler(base):
    class ShiftLensCallbackHandler(base):
        """Records LangChain and LangGraph calls as ShiftLens runs. Never raises into the app."""
        run_inline = True          # called in the caller's context, so the run is visible to it
        raise_error = False

        def __init__(self):
            super().__init__()
            self._lock = threading.RLock()
            self._root = {}        # any run id -> its top-level run id
            self._recs = {}        # top-level run id -> _Rec
            self._steps = {}       # tool / retriever run id -> (step, start time)
            self._bare = {}        # a chat model called on its own: run id -> what runs.py needs

        # -- bookkeeping --
        def _rec_for(self, run_id, parent_run_id):
            """The top-level call this one belongs to. A call with no parent belongs to the LangChain
            run active in this context: on Python 3.10, LangChain cannot hand its callbacks to an
            async child that was not given `config`, so the child arrives without a parent."""
            with self._lock:
                if parent_run_id is not None:
                    root = self._root.get(parent_run_id)
                else:
                    current = _runs.current()
                    root = next((r for r, rec in self._recs.items() if rec.run is current), None) \
                        if current is not None and getattr(current, "_lc", False) else None
                rec = self._recs.get(root) if root is not None else None
                if rec is not None:
                    self._root[run_id] = root
                    rec.ids.add(run_id)
                return rec

        def _open(self, run_id, question):
            current = _runs.current()
            if current is _STAND_ASIDE:
                current = None
            if current is not None:                       # the app's shiftlens.run(), or an outer call
                run, own, nested, token = current, False, current._external > 0 and getattr(current, "_lc", False), None
                if not run.question and question:
                    run.question = question
            else:
                run, own, nested = _runs.Run(question), True, False
                run._lc = True
                token = _runs._current.set(run)
            run._external += 1
            rec = _Rec(run, own, nested, token)
            with self._lock:
                self._recs[run_id] = rec
                self._root[run_id] = run_id
                rec.ids.add(run_id)
            return rec

        def _close(self, run_id, answer=None, status=None):
            with self._lock:
                rec = self._recs.pop(run_id, None)
                if rec is None:
                    return
                for i in rec.ids:
                    self._root.pop(i, None)
                    self._steps.pop(i, None)
            run = rec.run
            run._external -= 1
            if rec.docs and run.context is None:
                run.context = rec.docs[:CONTEXT_DOCS_MAX]
            if status is None and not rec.nested:
                text = answer if answer is not None else rec.last_text
                if text is not None:
                    run.final = text
            if rec.token is not None:
                try:
                    _runs._current.reset(rec.token)
                except (ValueError, RuntimeError):
                    pass
            if rec.own:
                run.end(status)

        def _step(self, run_id, parent_run_id, name, args=None, source="guessed", call_id=None):
            rec = self._rec_for(run_id, parent_run_id)
            if rec is None:
                return
            name = str(name or _runs.UNKNOWN_TOOL)[:_runs.TOOL_MAX]
            with _runs._lock:
                step = rec.asked.pop(call_id, None) if call_id else None
                if step is not None:                  # the step the model asked for
                    step["tool"] = name
                    step["args_hash"] = _runs.args_hash(name, args) or step["args_hash"]
                    self._steps[run_id] = (step, time.monotonic())
                    return
                step = {"tool": name, "ok": None, "ms": None, "status_source": source,
                        "args_hash": _runs.args_hash(name, args)}
                if len(rec.run.steps) < _runs.MAX_STEPS:
                    rec.run.steps.append(step)
                    self._steps[run_id] = (step, time.monotonic())

        def _step_end(self, run_id, ok, source):
            with self._lock:
                step, t0 = self._steps.pop(run_id, (None, None))
            if step is not None:
                with _runs._lock:
                    step["ok"], step["status_source"] = ok, source
                    step["ms"] = max(0, int((time.monotonic() - t0) * 1000))

        def _guard(self, fn, *args, **kwargs):
            try:
                fn(*args, **kwargs)
            except Exception:
                pass

        # -- chains and graphs --
        def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._chain_start, inputs, run_id, parent_run_id)

        def _chain_start(self, inputs, run_id, parent_run_id):
            if parent_run_id is None:
                self._open(run_id, question_of(inputs))
            else:
                self._rec_for(run_id, parent_run_id)

        def on_chain_end(self, outputs, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._chain_end, outputs, run_id)

        def _chain_end(self, outputs, run_id):
            if run_id in self._recs:
                if _interrupted(outputs):
                    self._close(run_id, status="incomplete")      # waiting for a human: no answer yet
                else:
                    self._close(run_id, answer=answer_of(outputs))

        def on_chain_error(self, error, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._chain_error, error, run_id)

        def _chain_error(self, error, run_id):
            if run_id in self._recs:
                stopped = type(error).__name__ in ("GraphInterrupt", "NodeInterrupt", "Interrupt")
                self._close(run_id, status="incomplete" if stopped else "error")

        # -- models --
        def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._model_start, serialized, run_id, parent_run_id, kwargs, (messages or [[]])[0])

        def on_llm_start(self, serialized, prompts, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._model_start, serialized, run_id, parent_run_id, kwargs,
                        [("human", (prompts or [""])[-1])])

        def _model_start(self, serialized, run_id, parent_run_id, kwargs, messages):
            model = _model_name(serialized, kwargs)
            rec = self._rec_for(run_id, parent_run_id)
            if rec is None and parent_run_id is None:
                # a chat model called on its own: the same path as a provider call (runs.py groups
                # a tool loop into one run by its tool call ids), and the provider adapter stands aside
                chat = {"messages": to_chat(messages)}
                if model:
                    chat["model"] = model
                prompt = _last(messages, "human")
                t0 = time.monotonic()
                run = _runs.begin("chat", chat, prompt, t0)
                token = _runs._current.set(_STAND_ASIDE)
                with self._lock:
                    self._bare[run_id] = (run, chat, prompt, t0, token, model)
                return
            if rec is None:
                return
            with _runs._lock:
                rec.run.model_calls += 1
                rec.run.model = model or rec.run.model

        def on_llm_end(self, response, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._llm_end, response, run_id)

        def _llm_end(self, response, run_id):
            gen = response.generations[-1][-1] if response.generations and response.generations[-1] else None
            msg = getattr(gen, "message", None)
            calls = [(_get(tc, "id"), _get(tc, "name"), _get(tc, "args")) for tc in (_get(msg, "tool_calls") or [])] \
                if msg is not None else []
            text = (_content(msg) if msg is not None else str(getattr(gen, "text", "") or "")).strip()
            with self._lock:
                bare = self._bare.pop(run_id, None)
                rec = self._recs.get(self._root.get(run_id))
            if bare is not None:
                run, chat, prompt, t0, token, model = bare
                self._reset(token)
                if calls:
                    _runs.after_step(run, "chat", prompt, t0, calls)
                elif not _runs.after_answer(run, text, model=model) and _runs._hooks.get("record"):
                    _runs._hooks["record"](chat, text, t0, model=model)
                return
            if rec is None:
                return
            if text and not calls:
                rec.last_text = text
            # the steps the model asked for, in its order (tools may then run in parallel); each is
            # filled in when its tool runs (on_tool_start carries the tool call id)
            with _runs._lock:
                for cid, name, args in calls:
                    if cid and cid not in rec.asked and len(rec.run.steps) < _runs.MAX_STEPS:
                        step = {"tool": str(name or _runs.UNKNOWN_TOOL)[:_runs.TOOL_MAX], "ok": None, "ms": None,
                                "status_source": "guessed", "args_hash": _runs.args_hash(name, args)}
                        rec.run.steps.append(step)
                        rec.asked[cid] = step

        def on_llm_error(self, error, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._llm_error, run_id)

        def _llm_error(self, run_id):
            with self._lock:
                bare = self._bare.pop(run_id, None)
            if bare is not None:
                run, chat, prompt, t0, token, model = bare
                self._reset(token)
                if not _runs.after_answer(run, "", status="error") and _runs._hooks.get("record"):
                    _runs._hooks["record"](chat, "", t0, model=model, status="error")

        @staticmethod
        def _reset(token):
            try:
                _runs._current.reset(token)
            except (ValueError, RuntimeError):
                pass

        # -- tools --
        def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, inputs=None, **kwargs):
            name = (serialized or {}).get("name") or kwargs.get("name")
            self._guard(self._step, run_id, parent_run_id, name, inputs if inputs is not None else input_str,
                        call_id=kwargs.get("tool_call_id"))

        def on_tool_end(self, output, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._tool_end, output, run_id)

        def _tool_end(self, output, run_id):
            if _get(output, "status") == "error":               # an error ToolMessage
                self._step_end(run_id, False, "exact")
            else:
                self._step_end(run_id, _runs.guess_ok(_text(_get(output, "content", output))), "guessed")

        def on_tool_error(self, error, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._step_end, run_id, False, "exact")

        # -- retrievers: a step, and the documents as context --
        def on_retriever_start(self, serialized, query, *, run_id, parent_run_id=None, **kwargs):
            name = kwargs.get("name") or (serialized or {}).get("name") or "retriever"
            self._guard(self._step, run_id, parent_run_id, name, None, "exact")

        def on_retriever_end(self, documents, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._retriever_end, documents, run_id)

        def _retriever_end(self, documents, run_id):
            with self._lock:
                rec = self._recs.get(self._root.get(run_id))
            self._step_end(run_id, True, "exact")
            if rec is not None:
                for d in documents or []:
                    text = str(_get(d, "page_content") or "").strip()
                    if text and len(rec.docs) < CONTEXT_DOCS_MAX:
                        rec.docs.append(text)

        def on_retriever_error(self, error, *, run_id, parent_run_id=None, **kwargs):
            self._guard(self._step_end, run_id, False, "exact")

    return ShiftLensCallbackHandler


def install():
    """Register the handler with langchain-core's configure hook (once). Returns labels, or []."""
    if _state["installed"] or not installed():
        return []
    try:
        base = importlib.import_module("langchain_core.callbacks").BaseCallbackHandler
        context = importlib.import_module("langchain_core.tracers.context")
        handler_cls = _make_handler(base)
        handler = handler_cls()
        var = contextvars.ContextVar("shiftlens_langchain_handler", default=handler)
        context.register_configure_hook(var, True, handler_cls)
        _state.update(installed=True, handler=handler, hook=var)
        return list(LABELS)
    except Exception:
        return []


def handler():
    """The handler auto() registered, e.g. to pass it in `callbacks=` yourself (optional)."""
    return _state["handler"]


def uninstall():
    """Undo install() (tests)."""
    try:
        context = importlib.import_module("langchain_core.tracers.context")
        hooks = context._configure_hooks
        hooks[:] = [h for h in hooks if h[0] is not _state["hook"]]
    except Exception:
        pass
    _state.update(installed=False, handler=None, hook=None)
