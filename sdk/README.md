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

Have logs from before? Build the baseline from them at once instead of waiting for traffic:

```python
shiftlens.import_history([(question, answer), ...])   # or dicts with prompt, response, t (ISO time)
```

Up to 300 answers per bot per day. Imported answers teach the bot what normal looks like (and
are checked in its baseline review) but never open incidents or post to Slack. It blocks until
the batches are sent and returns `{"accepted", "skipped", "batches", "stopped"}`.

