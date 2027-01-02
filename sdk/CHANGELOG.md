# Changelog

## Unreleased

- Agent runs: `auto()` records a question that needs tools as one run (question, tool steps,
  final answer) instead of only the final answer; `with shiftlens.run(question)` for exact
  control, with `run.tool()`, `run.step()` and `run.answer()`. Per step only the tool's name,
  ok or failed, time and a keyed hash of its arguments are sent. A run without a final answer is
  not recorded (`stats()["runs_unfinished"]`). Local mode stores runs in a new table; the file is
  backed up before it is upgraded.
- Plain `auto()`: a question asked with the app's own function tools on offer is a run even when
  the model uses none (zero steps). Provider-run tools and `tool_choice="none"` do not count.
- OpenAI Agents SDK: `auto()` records each `Runner.run` / `run_sync` / `run_streamed` as a run,
  with tool steps and handoffs from the SDK's official tracing processor, and does not count the
  same model calls again through the OpenAI adapter.
- LangChain and LangGraph: `auto()` records each top-level chain or graph call as a run through a
  callback handler (tools and retrievers as steps, retrieved document text as context).
- A run's text fields are cut to the server's limits, so a very long answer cannot lose the run.
- `shiftlens init [PATH]`: finds the AI libraries a project uses, prints the lines to add, and
  offers to add them (diff shown, asked per file), to connect alerts and to run the demo.
- `shiftlens runs` and `shiftlens run N`: a local bot's agent runs in the terminal.
- Agent incidents: a tool dropped, a new tool, or the same call repeated 3+ times in more runs
  than usual opens (or joins) the bot's incident, SEV2, once the bot has 200 runs over 12 hours
  (a new prompt, model or tools version is compared from 30 runs). A lasting change opens one
  incident, not one per check. Such an incident has no investigation note (it reads answers).
  `shiftlens runs` shows the learning progress and the last 24 hours as counts per tool.

## 0.4.0

- `auto()` now covers the OpenAI Responses API (`responses.create`, `responses.parse()`,
  `responses.stream()`) and Anthropic messages (`messages.create`, `messages.parse()`,
  `messages.stream()`), sync and async, with the same behaviour as chat completions: the
  question, the answer, the model, `prompt_version` and the release are sent; a reply that asks
  your app to run a tool is a step and is not sent as an answer.
- `auto()` now covers `chat.completions.parse()`.
- Release label: each answer carries the deployed commit or deploy id, read from the host's own
  variable (Render, Vercel, Railway, Heroku, Fly, Cloud Run and others). `SHIFTLENS_RELEASE`
  sets it by hand, `SHIFTLENS_RELEASE=off` sends none. The repository address is sent only when
  `SHIFTLENS_REPO_URL` is set.
- Fixed: a call through `with_raw_response` or `with_streaming_response` was recorded as an
  empty answer with status "ok". It is now not recorded, and one log line says to use `track()`.
- When `auto()` sees a call it cannot read (a raw response, or a reply shape it does not know),
  it logs one line per call type to the `shiftlens` logger instead of recording nothing silently.
