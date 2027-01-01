"""C3: the OpenAI Agents SDK (pip package openai-agents, import name `agents`), feeding the run
recorder (runs.py). auto() sets it up when the package is installed; nothing to add to the app.

- Steps come from the SDK's official tracing: a TracingProcessor added with add_trace_processor
  (next to any processor the app already has; none is replaced). Each function tool span is one
  step: its name, failed if the SDK marked the span with an error (exact) or else guessed from
  the tool's result, the time it took and a keyed hash of its arguments. A handoff is a step
  named "handoff to <agent>". Model calls are counted with on_model_call_start.
- The question and the final answer come from AgentRunner.run / run_sync / run_streamed (what
  Runner.run calls): the trace carries them only for some models and only with sensitive data on.
- Inside an agent run, the OpenAI adapter of auto() stands aside, so a call is not counted twice.
- Not sent, as everywhere: tool arguments, tool results, instructions, the model's text between
  steps. With tracing turned off (OPENAI_AGENTS_DISABLE_TRACING=1 or tracing_disabled=True) the
  question and answer are still recorded, without steps.
"""
import importlib
import json
import time

from . import runs as _runs

_state = {"installed": False, "processor": None, "originals": {}}
LABELS = ["agents.AgentRunner.run", "agents.AgentRunner.run_sync", "agents.AgentRunner.run_streamed",
          "agents.tracing"]


def installed():
    try:
        import importlib.metadata as md
        md.version("openai-agents")          # `agents` is a common name: check it is this package
        return True
    except Exception:
        return False


# ---- question and answer ----------------------------------------------------------------------

def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = [p.get("text") if isinstance(p, dict) else getattr(p, "text", None) for p in content]
        return "\n".join(str(p) for p in parts if p)
    return ""


def question_of(input):
    """The user's question: the input string, or the text of the last user message of an input
    list; for a resumed run (RunState), its original input."""
    try:
        if isinstance(input, str):
            return input.strip() or None
        if not isinstance(input, (list, tuple)):
            orig = getattr(input, "_original_input", None)
            return question_of(orig) if orig is not None and orig is not input else None
        for item in reversed(list(input)):
            get = item.get if isinstance(item, dict) else (lambda k, i=item: getattr(i, k, None))
            if get("role") == "user":
                text = _text(get("content")).strip()
                if text:
                    return text
    except Exception:
        pass
    return None


def answer_of(output):
    """The final output as text: a string as it is, a structured output (output_type) as JSON."""
    if output is None:
        return None
    if isinstance(output, str):
        return output
    try:
        if hasattr(output, "model_dump_json"):
            return output.model_dump_json()
        return json.dumps(output, default=str, ensure_ascii=False)
    except Exception:
        return str(output)


def _owned():
    run = _runs.current()
    return run if run is not None and run._external > 0 else None


def _enter(input):
    """Before a runner call: the run it belongs to (a new one, or the app's shiftlens.run())."""
    run, token = _runs.current(), None
    own = run is None
    if own:
        run = _runs.Run(question_of(input))
        token = _runs._current.set(run)
    elif not run.question:
        run.question = question_of(input)
    run._external += 1
    return run, own, token


class _Cancelled(Exception):
    """A streamed run that was cancelled, or paused for an approval: no answer yet."""


def _not_an_error(exc):
    """A guardrail that stopped the run on purpose, or a run with no answer yet: not sent (no
    answer), and not an error either."""
    return isinstance(exc, _Cancelled) or type(exc).__name__ in (
        "InputGuardrailTripwireTriggered", "OutputGuardrailTripwireTriggered")


def _leave(run, own, result=None, exc=None):
    """After a runner call: the outermost call sets the answer; a run this call opened is sent."""
    try:
        run._external -= 1
        if run._external == 0 and exc is None and result is not None:
            answer = answer_of(getattr(result, "final_output", None))
            if answer is not None:
                run.final = answer
        if own:
            if exc is None:
                run.end()
            elif _not_an_error(exc):
                run.end("incomplete")
            else:
                run.end("error")
    except Exception:
        pass


def _reset(own, token):
    if own and token is not None:
        try:
            _runs._current.reset(token)
        except (ValueError, RuntimeError):
            _runs._current.set(None)


def _wrap_run(orig):
    async def run(self, starting_agent, input, *args, **kwargs):
        try:
            state = _enter(input)
        except Exception:
            return await orig(self, starting_agent, input, *args, **kwargs)
        r, own, token = state
        try:
            result = await orig(self, starting_agent, input, *args, **kwargs)
        except BaseException as e:
            _leave(r, own, exc=e)
            _reset(own, token)
            raise
        _leave(r, own, result=result)
        _reset(own, token)
        return result
    run.__shiftlens__, run.__wrapped__ = True, orig
    return run


def _wrap_run_sync(orig):
    def run_sync(self, starting_agent, input, *args, **kwargs):
        try:
            state = _enter(input)
        except Exception:
            return orig(self, starting_agent, input, *args, **kwargs)
        r, own, token = state
        try:
            result = orig(self, starting_agent, input, *args, **kwargs)
        except BaseException as e:
            _leave(r, own, exc=e)
            _reset(own, token)
            raise
        _leave(r, own, result=result)
        _reset(own, token)
        return result
    run_sync.__shiftlens__, run_sync.__wrapped__ = True, orig
    return run_sync


def _wrap_run_streamed(orig):
    """The run goes on in a background task after run_streamed returns: it is finished when that
    task is done (final_output is set by then)."""
    def run_streamed(self, starting_agent, input, *args, **kwargs):
        try:
            state = _enter(input)
        except Exception:
            return orig(self, starting_agent, input, *args, **kwargs)
        r, own, token = state
        try:
            result = orig(self, starting_agent, input, *args, **kwargs)
        except BaseException as e:
            _leave(r, own, exc=e)
            _reset(own, token)
            raise
        _reset(own, token)                 # the background task keeps its own copy of the context
        try:
            task = getattr(result, "run_loop_task", None)

            def done(t, r=r, own=own, result=result):
                exc = None
                if t.cancelled():
                    exc = _Cancelled()
                else:
                    exc = t.exception()
                if exc is None and getattr(result, "final_output", None) is None:
                    exc = _Cancelled()     # paused for an approval, or stopped: no answer yet
                _leave(r, own, result=result if exc is None else None, exc=exc)
            if task is not None:
                task.add_done_callback(done)
            else:
                _leave(r, own, exc=_Cancelled())
        except Exception:
            pass
        return result
    run_streamed.__shiftlens__, run_streamed.__wrapped__ = True, orig
    return run_streamed


# ---- tracing: tool steps and model calls -----------------------------------------------------------

def _make_processor(base):
    class ShiftLensProcessor(base):
        """Turns function tool and handoff spans into run steps; counts model calls. Never raises."""

        def __init__(self):
            self._open = {}          # span id -> (its step, start time)
            self.model_hook = False

        def on_trace_start(self, trace):
            pass

        def on_trace_end(self, trace):
            pass

        def on_span_start(self, span):
            """A tool or handoff step is added when it starts, so steps keep the order the model
            asked for even when tools run in parallel; it is filled in when it ends."""
            try:
                kind = span.span_data.type
                if kind not in ("function", "handoff"):
                    return
                run = _owned()
                if run is None:
                    return
                step = {"tool": self._name(span.span_data), "ok": None, "ms": None,
                        "status_source": "guessed" if kind == "function" else "exact", "args_hash": None}
                with _runs._lock:
                    if len(run.steps) < _runs.MAX_STEPS:
                        run.steps.append(step)
                        self._open[span.span_id] = (step, time.monotonic())
            except Exception:
                pass

        @staticmethod
        def _name(data):
            if data.type == "handoff":
                return f"handoff to {data.to_agent or '?'}"[:_runs.TOOL_MAX]
            return str(data.name or _runs.UNKNOWN_TOOL)[:_runs.TOOL_MAX]

        def on_model_call_start(self, span):
            try:
                self.model_hook = True
                run = _owned()
                if run is not None:
                    with _runs._lock:
                        run.model_calls += 1
            except Exception:
                pass

        def on_span_end(self, span):
            try:
                data = span.span_data
                kind = data.type
                if kind in ("function", "handoff"):
                    step, t0 = self._open.pop(span.span_id, (None, None))
                    if step is None:
                        return
                    with _runs._lock:
                        step["tool"] = self._name(data)
                        step["ms"] = max(0, int((time.monotonic() - t0) * 1000))
                        if span.error:
                            step["ok"], step["status_source"] = False, "exact"
                        elif kind == "handoff":
                            step["ok"] = True
                        elif data.output is not None:
                            step["ok"] = _runs.guess_ok(str(data.output))
                        # else: results not in the trace (sensitive data off): ok stays unknown
                        if kind == "function":
                            step["args_hash"] = _runs.args_hash(step["tool"], data.input)
                elif kind in ("response", "generation"):
                    run = _owned()
                    if run is None:
                        return
                    model = getattr(data, "model", None) or getattr(getattr(data, "response", None), "model", None)
                    with _runs._lock:
                        if model:
                            run.model = str(model)
                        if not self.model_hook:               # older SDKs without on_model_call_start
                            run.model_calls += 1
            except Exception:
                pass

        def shutdown(self):
            pass

        def force_flush(self):
            pass
    return ShiftLensProcessor


def install():
    """Add the processor and wrap AgentRunner (once). Returns the labels patched, or []."""
    if not installed():
        return []
    if _state["installed"]:
        return []
    try:
        agents = importlib.import_module("agents")
        tracing = importlib.import_module("agents.tracing")
        runner_mod = importlib.import_module("agents.run")
        cls = runner_mod.AgentRunner
        processor = _make_processor(tracing.TracingProcessor)()
        for name, wrap in (("run", _wrap_run), ("run_sync", _wrap_run_sync), ("run_streamed", _wrap_run_streamed)):
            orig = cls.__dict__.get(name)
            if orig is not None and not getattr(orig, "__shiftlens__", False):
                _state["originals"][name] = orig
                setattr(cls, name, wrap(orig))
        agents.add_trace_processor(processor)
        _state.update(installed=True, processor=processor)
        return list(LABELS)
    except Exception:
        return []


def uninstall():
    """Undo install() (tests): the runner methods; the processor is removed from the provider."""
    try:
        cls = importlib.import_module("agents.run").AgentRunner
        for name, orig in _state["originals"].items():
            setattr(cls, name, orig)
        proc = _state["processor"]
        if proc is not None:
            provider = importlib.import_module("agents.tracing").get_trace_provider()
            multi = getattr(provider, "_multi_processor", None)
            procs = getattr(multi, "_processors", None)
            if procs is not None and proc in procs:
                multi.set_processors([p for p in procs if p is not proc])
    except Exception:
        pass
    _state.update(installed=False, processor=None, originals={})
