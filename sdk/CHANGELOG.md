# Changelog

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
