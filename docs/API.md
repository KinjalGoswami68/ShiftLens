# ShiftLens API

Base URL: `https://sentinelai-qqph.onrender.com` (Render free: sleeps outside 09:00-21:00 IST,
a cold start takes ~60 s). Times are UTC, ISO 8601. Authenticated endpoints take the header
`X-API-Key: sk-...`; every authenticated read is scoped to that key's company.

CORS (for the static UI on Cloudflare Pages and its GitHub Pages backup): GET requests from the
origins in `CORS_ORIGINS` (default `https://shiftlens.pages.dev,https://kinjalgoswami68.github.io`)
with the `X-API-Key` header, plus `POST /register`,
`POST /try` and the two `.../ask` routes. Every other write is same-origin only.

Errors: `400` validation, `401` missing/invalid key, `404` not found, `413` body too large, `429` +
`Retry-After` (limits, free model quota), `503` + `Retry-After: 5`
when the database is briefly unavailable (retry).

## Write

### POST /register
`{"company_name": "..."}` -> `{"company_id", "api_key", ...}`. The key is shown once; only its
SHA-256 and a 6-character prefix are stored.

Limits (the endpoint is public and callable from the browser):
- **5 per client IP per hour** (`REGISTER_PER_IP_HOUR`). Counted in the service's memory, so a
  restart resets it. The IP comes from `CF-Connecting-IP` / `True-Client-IP` set by Render's
  edge, else the first `X-Forwarded-For` entry. Addresses are never stored or logged.
- **50 per day in total** (`REGISTER_PER_DAY`): companies registered in the last 24 hours,
  counted in the database (survives restarts; a deleted company no longer counts).
- Beyond either: `429`, header `Retry-After: <seconds>`, body `{"detail", "retry_after_s"}`.

Cleanup: a company with **0 stored answers 7 days after registering is deleted**, with
everything it owns, by the daily `keepalive-db` job (`scripts/db_keepalive.py`, ~09:53 IST;
GitHub may run it late). The demo company (Volt) is never deleted. Send one answer to keep a
key.

### POST /ingest  (auth)
One chatbot exchange. Only `prompt` and `response` are required.

| field | type | notes |
|---|---|---|
| prompt | string | required, non-empty |
| response | string | required; may be empty (an empty answer, or a call that failed) |
| request_id | string <= 128 | a repeat is a no-op (`status: duplicate`) |
| prompt_version, model_version | string <= 128 | enables the version-regression check |
| status | string <= 32 | `ok`, `error`, `timeout`, ...; errors count as hard failures |
| latency_ms | int | |
| session_id | string <= 256 | stored only as a hash |
| quality_score | 0-10 | display only |
| context | string <= 20,000 | optional RAG context the answer was based on: used only to spot-check that answer, never stored or logged |
| release | string <= 128 | deployed commit or deploy id; the SDK reads it from the host (`SHIFTLENS_RELEASE` overrides, `off` sends none). Stored and shown as context; no check runs on it |
| repo_url | https URL <= 300 | the repository, to link a release to its commit; the SDK sends it only when `SHIFTLENS_REPO_URL` is set. Addresses with a user, password or query are dropped |

Response: `status` (`learning` / `provisional` / `ready` / `duplicate`), `learning_state`,
`detection_active`, `alerts_to_slack`, `baseline_answers`, `hours_of_traffic`, `threshold`,
`threshold_margin`, `threshold_margin_pct`, `is_anomaly`, `drift_alert`, `distance`,
`similarity`, `incident` (`{id, status, severity}` or null), `id`, `request_id`, `timestamp`.
`quality_flags`: the day-1 checks this answer tripped (`empty`, `refusal`, `error`, `repetition`,
`garbled`, `language`, `too_long`, `too_short`, `low_relevance`), from the first answer on, before
the bot is ready; a high rate over the last 30 minutes (at least 10 answers) opens a SEV3
incident. `qa_relevance`: question/answer cosine similarity (below 0.55 = `low_relevance`).

A failed call (`status` `error`, `timeout`, `failed` or `failure`) or an empty `response` is
stored and counted, flagged `error` or `empty`, and counts toward the incident rules (from the
first answer: 20% errors, or 20% empty answers, among at least 10 answers in 30 minutes open a
SEV3; once the bot is ready, 5 failed calls in 30 minutes open a SEV1). It is never embedded, never compared with the bot's normal answers (`distance` is null),
never part of the baseline, and never spot-checked. The SDK sends a failed OpenAI/Groq call this
way by itself, and never sends a reply that only asks for a tool (that is a step, not an answer).

### POST /runs  (auth)
One agent run: everything the agent did to answer one user question. The final answer is stored
and checked exactly like `POST /ingest` (it is an ordinary answer in the bot's history), and the
run is stored with it in the same transaction.

```json
{"question": "Where is order A1?", "answer": "It ships tomorrow.",
 "steps": [{"tool": "search_orders", "ok": true, "ms": 120, "args_hash": "9f2c41d07a3be611"},
           {"tool": "get_refund_policy", "ok": null, "ms": 80, "status_source": "guessed"}],
 "model_calls": 3, "status": "ok", "duration_ms": 2400, "request_id": "run-123",
 "prompt_version": "v1", "model_version": "openai/gpt-oss-20b", "tools_version": "t-3f2a9c1e"}
```

| field | notes |
|---|---|
| question | required, non-empty |
| answer | the final answer; may be empty (then it is an empty answer, or a failed call with `status` `error`/`timeout`) |
| steps | at most 100, in order: `tool` (name, 1-100 chars), `ok` (true / false / null = unknown), `ms`, `status_source` (`exact` from your code, `guessed` by the SDK from the tool result's text), `args_hash` (a keyed hash of the arguments, letters, digits, `-` and `_`, to spot the same call repeated) |
| model_calls | model calls in the run (default 1) |
| status | `ok`, `error`, `timeout` or `incomplete` (the run never reached a final answer) |
| request_id, prompt_version, model_version, tools_version, session_id, context, release, repo_url | as in `/ingest`; `tools_version` names the tool definitions (the SDK hashes them) |

Tool arguments and tool results are never accepted or stored: unknown fields in a step are
ignored. Answer: the `/ingest` answer plus `"run": {"id", "steps", "failed_steps", "max_repeat"}`
(`max_repeat`: the most calls of one tool with the same arguments). A repeated `request_id` stores
nothing new.

### GET /runs?limit=50  (auth)  ·  GET /runs/{id}  (auth)  ·  GET /me/bots/{id}/runs[/{run_id}]  (signed in)
`{"company", "runs": [{"id", "request_id", "created_at", "status", "prompt_version", "model_version",
"tools_version", "model_calls", "steps_count", "failed_steps", "max_repeat", "duration_ms", "tools"}]}`,
newest first. One run adds `steps` (`tool`, `ok`, `ms`, `status_source`, `args_hash`), `question`,
`answer`, `quality_flags`, `distance` and `flagged` (from its answer). Another bot's run: 404.

### POST /ingest/batch  (auth)
Import past answers to build the baseline at once instead of waiting for live traffic.
`{"answers": [{"prompt", "response", "t"? (ISO time), "request_id"?, "prompt_version"?,
"model_version"?}, ...]}`, 1-100 answers per call, 300 per bot per day. Returns `202`
`{"accepted", "skipped_over_daily_cap", "imported_today", "daily_cap"}`; the answers are embedded
in the background (~90 s per 100 on Render free; live `/ingest` keeps priority). Without `t`
they are spaced 2 minutes apart, ending now. Imported answers count toward learning (and the
baseline review), but never open incidents, are never spot-checked and never post to Slack.
`429` = the daily cap or a full import queue (`Retry-After`); `503` = the database was briefly
unreachable and nothing was queued, so retrying the same batch is safe. Python:
`shiftlens.import_history([(question, answer), ...])`.

### POST /bot/alerts  (auth)  ·  POST /me/bots/{id}/alerts  (signed in)
Where this bot's alerts go: one destination per bot.

```
{"destination": "discord", "url": "https://discord.com/api/webhooks/<id>/<token>"}
{"destination": "slack",   "url": "https://hooks.slack.com/services/..."}
{"destination": "webhook", "url": "https://your-server.example.com/shiftlens"}
{"destination": null}                      removes it: alerts stay on the dashboard
```
A test message is posted first and must succeed; then the URL is stored encrypted and the other
destination's URL is cleared. Returns `{"destination", "ends_with"}` (last 4 characters only):
the URL is never returned or logged. Incidents (at most 3 messages each: opened with the
investigation note, escalated, resolved), the baseline review, the daily digest and the weekly
report go there. Discord messages ping nobody (`allowed_mentions` is empty) and show what Slack
shows: Slack's `*bold*` is sent as Discord's `**bold**`, and any other `_`, `*`, `~` or backtick (in
`prompt_version`, request ids, bot names, answer text) is escaped so Discord does not read it as
formatting; a message over 2,000 characters is cut, with a pointer to the
incident page. Errors: 400 wrong URL for the destination or the test message was refused, 422
unknown destination, 503 the server has no data key.

For `"webhook"` the URL is checked first (see [Plain webhook](#plain-webhook)), then a signed
`connected` message is sent: a 2xx answer, or 401/403 (a receiver that already checks
signatures cannot know the new secret yet), counts as connected. The answer then also has
`"signing_secret": "whsec_..."`, **shown this once**; connecting again makes a new one.

### POST /bot/alerts/test  (auth)  ·  POST /me/bots/{id}/alerts/test  (signed in)
Posts one "Test alert from ShiftLens" message to the saved destination (a plain webhook must
answer 2xx). `{"sent": true, "destination"}`; 409 no destination set, 502 the destination refused
it, 429 after 10 tests per bot per hour.

## Plain webhook

ShiftLens POSTs one JSON body per message to your URL, with these headers:

| Header | Value |
|---|---|
| `Content-Type` | `application/json` (UTF-8) |
| `User-Agent` | `ShiftLens-Webhook/1` |
| `X-ShiftLens-Event` | the message `type` (below) |
| `X-ShiftLens-Delivery` | a random id for this POST |
| `X-ShiftLens-Timestamp` | Unix seconds when it was signed |
| `X-ShiftLens-Signature` | `v1=` + hex HMAC-SHA256 of `"<timestamp>.<raw body>"` with your signing secret |

Body (every type has the first five fields; `incident` and `note` only where shown):

```json
{
  "version": 1,
  "type": "incident.opened",
  "sent_at": "2026-12-19T10:01:00+00:00",
  "bot": {"id": 12, "name": "Volt Electronics support bot"},
  "text": "*Incident #9 opened (SEV2): Volt Electronics support bot*\n- new version answers differently\n\n...",
  "incident": {
    "id": 9, "severity": "SEV2", "status": "open",
    "reasons": ["new version answers differently"],
    "opened_at": "2026-12-19T10:00:00+00:00", "closed_at": null, "flapping": false,
    "url": "https://shiftlens.pages.dev/app/#/incidents/9"
  },
  "note": {
    "investigation_id": 13, "cause": "prompt_change", "confidence": 0.9,
    "headline": "Prompt version v2 adds unwanted promotional content to answers",
    "claims": [{"text": "...", "evidence_ids": ["R1"]}],
    "example_request_ids": ["volt-v2-000", "volt-v2-001"],
    "suggested_check": "...", "written_by": "openai/gpt-oss-120b"
  }
}
```

| `type` | When | Extra fields |
|---|---|---|
| `incident.opened` | an incident opens (with the investigation note when one was written) | `incident`, `note` (may be absent) |
| `incident.escalated` | its severity gets worse | `incident` |
| `incident.resolved` | no new signal for 30 min | `incident` |
| `digest` | the daily digest, 20:30 IST | none |
| `baseline_review` | once, when the bot becomes ready | none |
| `weekly_report` | the weekly report (only if the owner has turned it on) | none |
| `test` | "Send test alert" | none |
| `connected` | when you connect the URL | none |

`text` is the same message Slack gets (Slack's `*bold*` formatting). At most 3 incident messages
per incident (opened, escalated, resolved), as on every destination. One attempt per message, no
retries: a receiver that is down misses that message (the incident stays on the dashboard).

Check the signature before trusting the body (Python):

```python
import hashlib, hmac, time

def verify(secret, headers, raw_body, max_age=300):
    ts = headers["X-ShiftLens-Timestamp"]
    if abs(time.time() - int(ts)) > max_age:        # refuse old messages (replays)
        return False
    want = "v1=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, headers["X-ShiftLens-Signature"])
```

What ShiftLens does to keep the webhook from being used against other systems
(`safe_webhook.py`, tested in `tests/test_safe_webhook.py`):

- https only, port 443 only, no user name or password in the URL, at most 500 characters;
- no `localhost`, `*.local`, `*.internal`, `*.home.arpa`, names without a dot, or numeric
  shorthand like `127.1`;
- the name is resolved by ShiftLens and refused if **any** address is not public (loopback,
  private, link-local including `169.254.169.254`, carrier-grade NAT, multicast, reserved,
  IPv4-mapped and NAT64/6to4 forms); the connection then goes to the address that was checked,
  with the certificate still checked for the host name, so a second DNS answer cannot redirect it;
- redirects are not followed; 3 s to connect, 5 s to read; at most 4 KB of the answer is read;
- the URL and the secret are stored encrypted, never shown again in full, never logged.

### POST /bot/slack  (auth)
Older form, kept working: `{"webhook": "https://hooks.slack.com/services/..."}` is the same as
`POST /bot/alerts` with destination `slack`; `{"webhook": null}` removes Slack (a Discord
destination is left alone). Returns `{"connected", "ends_with"}`.

### DELETE /company  (auth)
Deletes the caller's company and all its answers, alerts, incidents and investigations.

## Agent and try-it (M13, Groq free tier)

Both use `openai/gpt-oss-20b` (investigations keep `gpt-oss-120b`). Caps (`budget.py`): 15
questions and 15 tries a day in total, 20 questions per bot a day, 5 demo questions per visitor
per hour, 3 tries per IP per hour. Groq resets at 00:00 UTC (05:30 IST). Only counts are stored
(`llm_usage`), never questions or answers.

### POST /incidents/{id}/ask  (auth)  ·  POST /demo/volt/incidents/{id}/ask  (no key)
`{"question": "..."}` (1-500 characters) ->
```json
{"claims": [{"text": "...", "ids": ["m7-r105", "S2"]}], "dropped": 0,
 "tools_used": ["compare_stats", "list_answers"], "tokens": 3098, "stopped": null,
 "model": "openai/gpt-oss-20b", "questions_left_today": 14}
```
The agent calls the investigation's tools (`compare_stats`, `cluster_flagged`,
`version_changes`, `similar_past_incidents`, `list_answers`), at most 4 calls and 6K tokens per
question. Every claim cites ids it saw in this incident's data; unknown ids are removed and a
claim left without one is dropped (`dropped`). `claims: []` = the data could not answer it.
`429` = a cap or the free model quota (the message says which); `503` = the model is busy for a
minute.

### POST /try  (no key)
`{"before": [answer, ...], "after": [answer, ...]}`, answer = `{"response", "prompt"?,
"request_id"?, "t"? (ISO), "prompt_version"?, "model_version"?}` or a plain string. Sizes:
`before` 30-75, `after` 10-30, 2,000 characters per field, 400 KB. One try at a time on the
server (`429` "busy" otherwise). Takes ~50 s for 105 answers on Render free (embedding
0.46 s per answer). Runs the production detection and investigation; nothing is stored.
Returns `learning` (state, threshold), `after` (counts), `incident` (or null), `note` (or null;
`quota_used_up` when the rules wrote it), `distance_series`, `timings_s`.

## Read (for the UI)

### GET /bot/health  (auth)
```json
{"company": "...", "learning_state": "ready", "ready_at": "...", "threshold": 0.3878,
 "threshold_margin": 0.0134, "threshold_margin_pct": 3.5, "answers_total": 130,
 "answers_24h": 130, "flagged_24h": 4, "nonanswers_24h": 36, "flagged_rate_24h": 0.0308,
 "last_answer_at": "...", "open_incidents": 0}
```
Display the threshold as `threshold +/- threshold_margin (threshold_margin_pct%)`.
Also `alerts` (`{"destination": "slack" | "discord" | null, "ends_with", "available"}`), `slack`
(`{"connected", "ends_with"}`, older form: connected only when Slack is the destination) and `baseline_review` (null until the bot is ready):
`{"created_at", "answers", "verdict" ("looks fine" | "check these"), "issues": [{"category",
"count", "share", "examples" [request ids], "text"}], "spot_checks": {"checked", "likely_problems",
"partly_supported"}}`. Only `not_supported` (with context), `does_not_answer` and
`self_contradictory` spot-check verdicts count as problems; `partly_supported` is a neutral
note (also `spot_partly` on a digest), never in Slack.
When a bot becomes ready, the answers it learned from are checked once (day-1 checks plus up to 5
spot-checks) so a bad start is not silently learned as normal.
Only when the server has `MUNITO_API_KEY` (M15, optional; otherwise these fields are absent):
`checks` `{"hours": 24, "sampled": {"checked", "likely_problems", "partly_supported"},
"full_coverage": {"on", "checked", "likely_problems", "partly_supported"}}` (the Groq sample and the
Munito full-coverage checks, counted apart) and `weekly` (null, or the newest weekly report
`{"week", "period", "summary", "written_by" (model | "numbers only (...)"), "slack_sent"}`).

### GET /bot/digests?limit=7  (auth)  ·  GET /demo/volt/digests  (no key)
`{"company", "digests": [{"day", "lines" [str], "summary", "slack_sent"}]}`, newest first. One
digest per bot per day at 20:30 IST (built from numbers, no LLM): what normal looks like, what
looked wrong, the change since yesterday. Bots with no live answers in the last 24 h get none.

### GET /incidents?limit=50  (auth)
`{"company", "incidents": [{id, status (open|resolved), severity (1-3), severity_label
("SEV1".."SEV3"), opened_at, closed_at, flapping, reopen_count, reasons [str], cause,
confidence}]}`, newest first. `cause`/`confidence` come from the incident's investigation
(null if none ran).

### GET /incidents/{id}  (auth)
```text
company
incident          {id, status, severity, severity_label, opened_at, last_signal_at, closed_at,
                   flapping, reopen_count, signal_count, reasons, slack_messages}
note              null, or {investigation_id, cause, confidence, written_by (model | "rules"),
                   fallback_reason, report {cause, confidence, headline, claims [{text,
                   evidence_ids}], example_ids, suggested_check}, slack_text}
evidence          {flagged_examples [{request_id, prompt, response, flagged, prompt_version,
                   model_version}], baseline_examples [same, before the incident],
                   items [evidence items: id (R/V/C/S/P..), kind, fact, ...]}
distance_series   {threshold, points [{t, request_id, distance, flagged, nonanswer,
                   prompt_version, model_version, release, repo_url}]}   from 2 h before opening to 30 min after closing
version_timeline  [{field, value, first_seen, last_seen, answers}]   last 30 days; field is
                   prompt_version, model_version or release (context only)
new_topics        [{cluster_id, name}]   only with MUNITO_API_KEY (M15): names of the clusters the
                   investigation marked as a new topic; empty until named
```
Example texts in `evidence` are end-user and bot text: render them as text, never as HTML.

## Owner admin (M15)

### GET /admin/munito  ·  POST /admin/munito/clear-stop  (header `X-Admin-Token`)
Off (404) unless `ADMIN_TOKEN` is set on the server; a wrong token is 401, and 10 wrong tokens
per IP per hour give 429. Returns Munito spend and status: `key_set`, `status` (active | paused
| stopped | off), `status_reason`, `features` [{feature, env, on}], `total_spent_usd`,
`credit_usd`, `credit_left_usd`, `today_usd`, `daily_cap_usd`, `total_cap_usd`, `usage_tier`,
`last_error`, `stopped_reason`, `by_feature_today`, `by_feature_model_total`, `note`. Spend
counts ShiftLens's own calls only. `clear-stop` turns Munito back on after an error stop (402,
bad key, free tier); the total cap still applies. Cross-origin from the site's origins only.

### GET /health  (no auth)
Liveness for Render and the pinger: `status`, `database`, `commit`, `started_at`,
`embedding_model`, `db_ssl`, `rss_mb`, `peak_rss_mb`.

### GET /dashboard  (auth)
Used by the current Streamlit dashboard (replaced in M11).

## Key-free demo (fictional Volt Electronics support bot)
Read-only, no key, same response shapes as the authenticated versions:

| route | same as |
|---|---|
| `GET /demo/volt/health` | `GET /bot/health` |
| `GET /demo/volt/incidents` | `GET /incidents` |
| `GET /demo/volt/incidents/{id}` | `GET /incidents/{id}` |

Hard-wired to `DEMO_COMPANY_ID` (default 12, Volt): they can never return another company's
data or any key. Responses are cached 30 s per route so public traffic cannot exhaust the
database connection budget. Volt's traffic comes from the in-service demo feed (one fixture
answer every 10 min, 09:00-21:00 IST).
