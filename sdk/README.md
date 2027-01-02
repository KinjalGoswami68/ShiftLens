# shiftlens (Python client)

Sends each chatbot exchange to ShiftLens in a background thread. No dependencies.

```bash
pip install shiftlens
```

```python
import shiftlens
shiftlens.auto(prompt_version="v1")   # every OpenAI / Groq / Anthropic call is tracked from here on
```

**`prompt_version`** names your current prompt. Change it (`"v2"`) in the same commit that
changes the prompt. Once the bot is ready, ShiftLens compares the first 10 answers on the new version with the
answers before it (again after 30), and if they differ the incident says the likely cause is a
prompt change. If you don't set it, or forget to change it with the prompt, a prompt change is
only found by the slower drift detection (in our tests: after 5 to 39 answers instead of within 10) and the
cause says "unknown". The model name is sent as `model_version` by itself, so model changes are
checked the same way without extra code. `SHIFTLENS_PROMPT_VERSION` in the environment does the
same as the argument (the argument wins).

That's all. The first run registers a bot, saves its key in `~/.shiftlens/config.json` and
prints the dashboard link (never the key). In containers without a persistent home folder, set
`SHIFTLENS_API_KEY` instead, or every restart registers a new bot.

**Local mode** (Python 3.10 or newer) keeps answers, baselines and incidents in a file on your
computer instead, and nothing reaches our systems. It needs extra packages and a one-time model download:

```bash
pip install "shiftlens[local]"
shiftlens local setup
shiftlens local demo      # optional: an alert in about a minute, on a throwaway bot
```

```python
shiftlens.auto(mode="local", prompt_version="v1")
```

A real bot alerts once it has learned what normal looks like (at least 30 answers over at least
2 different clock hours); `shiftlens local status` says when that can be at the earliest.
Then `shiftlens incidents` lists incidents in the terminal, and `shiftlens local alerts slack`
sends alerts straight from your computer to your own Slack, Discord or webhook. Full details,
including exactly what leaves your computer, are in
[docs/LOCAL_MODE.md](https://github.com/KinjalGoswami68/ShiftLens/blob/main/docs/LOCAL_MODE.md).

Not sure what to add? `shiftlens init` in your project folder finds the AI libraries it uses
(Python imports and dependency files), prints the exact lines and where they go, and offers to
add them, to connect alerts and to run the demo. It shows the diff and asks before changing any
file; `shiftlens init --print` (or running it without a terminal) only prints. It reads your
project's files and sends nothing anywhere.

By hand, for any other client:

```python
shiftlens.track(question, answer, model_version="gpt-oss-20b", prompt_version="v3",
                context=retrieved_docs)   # context: used for a spot-check, never stored
```

- Never slows or breaks the bot: one background worker sends from a bounded queue (1,000
  answers; beyond that they are dropped and counted, see `shiftlens.stats()`), errors are never
  raised, and a wrapped client returns exactly what it returned before. A failed provider call
  is recorded with `status="error"` and the exception is re-raised unchanged.
- `auto()` covers sync, async and streaming (`stream=True`) calls of `openai` (chat completions
  and the Responses API, including their `parse()` and `stream()` helpers), `groq` (chat
  completions) and `anthropic` (`messages.create`, `messages.parse()` and `messages.stream()`);
  libraries that are not installed are skipped. A reply that asks your app to run a tool is a
  step, not an answer, and is not sent.
- Not covered: `with_raw_response` and `with_streaming_response` (the body is yours to read).
  When `auto()` sees one of these, or a reply it does not recognise, it records nothing and logs
  one line, once per call type, to the `shiftlens` logger: "... is not tracked; call
  shiftlens.track(question, answer) after it". It is a log line, never an exception. To hide it:
  `logging.getLogger("shiftlens").setLevel(logging.ERROR)`.
- Each answer carries a `request_id`, so a retry cannot store it twice.
- Short script? Call `shiftlens.flush()` before it exits.

Agents with tools: `auto()` records each question that needs tools as one **run**: the
question, every tool step and the final answer, checked like any other answer. Nothing to add:
the tool call ids in your requests join the steps together, even when many users ask at once.

```python
with shiftlens.run(question) as run:          # optional, exact control
    with run.step("render_invoice", args=order):   # a step the model did not ask for
        pdf = render(order)
    run.answer("Here is your invoice.")       # when your app, not the model, gives the answer
```

- Sent per step: the tool's name, ok or failed, how long it took, whether that came from your
  code ("exact") or was guessed from the tool's result ("guessed", e.g. a result starting with
  "error" or a JSON object with `"ok": false`), and a keyed hash of the arguments (to spot the
  same call repeated). Never sent: tool arguments, tool results, system prompts, or the model's
  text between steps. The hash key is random, made on your computer and kept in
  `~/.shiftlens/run_key`.
- A question asked with your app's own function tools on offer is a run even when the model
  answers without using one (a run with zero steps), so a tool the model stops using shows up as
  a falling share of runs. Tools the provider runs itself (web search, file search, code
  execution, MCP) do not count as offered, and neither does `tool_choice="none"`; a call with no
  tools (a title, a summary, a classifier) stays a plain answer. Where this still goes wrong: an
  app that passes the same `tools=` to its side calls gets those counted as runs; in a chat-style
  agent, small talk ("thanks") becomes zero-step runs, so a change in how people talk to the bot
  can look like a tool being used less.
- A run that never gets a final answer (your app stops after a tool, or the user leaves) is not
  recorded: an empty answer would count as a bad one. It is counted in `shiftlens.stats()`
  (`runs_unfinished`) and one log line says so. Automatic runs with no model call for 10 minutes
  are closed this way.
- Where automatic grouping can be wrong: a follow-up request sent from another process than the
  first call is rebuilt from the request itself (steps without times); a reply streamed but not
  read to the end leaves its run open; an app that reuses call ids and asks the same question
  twice at the same moment can have both runs joined. `shiftlens.run(...)` is exact in all three.
- Example with a fake model: `examples/fake_agent_run.py`.
- See them: `shiftlens runs` lists a local bot's runs (newest first, with failed steps, repeated
  calls and flagged answers marked) and `shiftlens run N` shows one run step by step.
- What opens an incident: a tool the bot used in 20% or more of its runs being used far less, a
  tool it never used before, and the same call repeated 3 or more times in more runs than usual.
  Each joins the bot's incident as one line that names a few run ids (SEV2). These checks start
  once the bot has 200 runs and its first run is 12 hours old; before that `shiftlens runs` says
  "still learning (83 of 200 runs, 5 of 12 hours)", and a new prompt, model or tools version is
  already compared with the runs before it (from 30 runs over 2 hours; weak this early). Failure
  rates, a tool swapped for another, and more steps per run are not checks: `shiftlens runs`
  shows them as counts for the last 24 hours next to the runs before ("counts, not checks"). What
  is caught and missed, on scripted agents: docs/AGENT_SCORECARD.md in the repository.
- OpenAI Agents SDK (`openai-agents`): `auto()` adds a tracing processor with
  `add_trace_processor` (yours stay as they are), so every `Runner.run`, `run_sync` and
  `run_streamed` is one run: function tools and handoffs are its steps (a tool that raised is
  failed, exactly), and the final output is its answer (structured output as JSON). A run stopped
  by a guardrail is not recorded. With `trace_include_sensitive_data=False` a tool's ok is unknown
  unless it raised, and no argument hash is sent; with tracing off, the answer is still recorded
  without steps. Example with the SDK's own scripted model: `examples/fake_openai_agents.py`.
- LangChain and LangGraph (`langchain-core`): `auto()` adds one callback handler to every
  LangChain call through langchain-core's configure hook (nothing to pass; passing it in
  `callbacks=` as well records once). Each top-level `invoke` / `ainvoke` / `stream` of a chain
  or graph is one run: tools and retrievers are its steps (a tool that raised or returned an
  error `ToolMessage` is failed, exactly), and the text of the documents a retriever returns is
  sent as the run's context (used for a spot-check, never stored). A chat model called on its
  own is recorded like a provider call: one answer, or one run for a tool loop you write by hand.
  A graph waiting at an `interrupt()` has no answer yet and is not recorded. Example with
  LangChain's fake chat model: `examples/fake_langgraph_agent.py`.

Have logs from before? Build the baseline from them at once instead of waiting for traffic:

```python
shiftlens.import_history([(question, answer), ...])   # or dicts with prompt, response, t (ISO time)
```

Up to 300 answers per bot per day. Imported answers teach the bot what normal looks like (and
are checked in its baseline review) but never open incidents or post to Slack. It blocks until
the batches are sent and returns `{"accepted", "skipped", "batches", "stopped"}`.

