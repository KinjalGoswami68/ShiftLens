"""ShiftLens client: send each chatbot exchange to ShiftLens without slowing the bot.

    import shiftlens
    shiftlens.auto(prompt_version="v1")   # track every OpenAI / Groq chat completion, OpenAI
                                          # Responses API and Anthropic Messages call from here on
    # or, by hand:
    shiftlens.track(prompt, response, model_version="gpt-oss-20b", context=rag_text)

prompt_version names your current prompt: change it ("v2") when you change the prompt, and
ShiftLens compares the first answers on the new version with the ones before. Without it (or if
you forget to change it), a prompt change is only found by the slower drift detection, and the
incident's cause says "unknown" instead of "prompt change". The model name is sent as
model_version by itself. SHIFTLENS_PROMPT_VERSION sets it from the environment instead.

Release: each answer also carries the deployed commit (or deploy id) when the host sets one
(Render, Vercel, Railway, Heroku, Northflank, Koyeb, Coolify, Dokku, GitHub Actions, GitLab CI,
Fly, Cloud Run, Azure Container Apps). It is shown next to incidents as context; no check runs on
it. SHIFTLENS_RELEASE sets it yourself; SHIFTLENS_RELEASE=off sends none. No git command is run.
The repository address (for a link to the commit) is sent only when you set SHIFTLENS_REPO_URL;
local mode also reads it from the host, since it stays on your computer.

No key needed: the first run registers a bot, saves its key in ~/.shiftlens/config.json and
prints the dashboard link (never the key). Or set SHIFTLENS_API_KEY (do that in containers
without a persistent home folder, or every restart registers a new bot).

Never slows or breaks the bot: one background worker sends from a bounded queue; errors are
never raised to the caller; a wrapped client returns exactly what it returned before. Each
answer carries a request_id, so a retry cannot store it twice. `context` (e.g. RAG documents)
is used by the server for a spot-check and never stored.
"""
import atexit, contextvars, json, logging, os, queue, socket, sys, threading, time, urllib.error, urllib.request, uuid
from . import runs as _runs
from pathlib import Path

__version__ = "0.4.0"
APP_URL = "https://shiftlens.pages.dev/app/"
MAX_QUEUE = 1000          # answers waiting to be sent; beyond this they are dropped and counted
CONTEXT_MAX = 8000        # characters of context sent per answer

# SENTINELAI_* are the names from before the rename (2026-11-11), still read as a fallback.
_cfg = {"api_key": os.environ.get("SHIFTLENS_API_KEY") or os.environ.get("SENTINELAI_API_KEY"),
        "url": os.environ.get("SHIFTLENS_URL") or os.environ.get("SENTINELAI_URL") or "https://sentinelai-qqph.onrender.com",
        "timeout": 60, "retry_after": 10,   # covers a ~60-90 s cold start of a sleeping free server
        "prompt_version": None,             # set by auto(prompt_version=...) or SHIFTLENS_PROMPT_VERSION
        "mode": (os.environ.get("SHIFTLENS_MODE") or "hosted").strip().lower()}   # "hosted" or "local"
VERSION_MAX = 128                           # the server's limit for prompt_version and release
RUN_LIMITS = {"question": 20000, "answer": 20000, "model_version": 128, "tools_version": 128,
              "session_id": 256}                 # POST /runs (main.RunBody)
# Commit (or deploy id) variables that hosts set at runtime, first match wins.
RELEASE_VARS = ("RENDER_GIT_COMMIT", "VERCEL_GIT_COMMIT_SHA", "RAILWAY_GIT_COMMIT_SHA", "HEROKU_BUILD_COMMIT",
                "HEROKU_SLUG_COMMIT", "NF_DEPLOYMENT_SHA", "KOYEB_GIT_SHA", "SOURCE_COMMIT", "GIT_REV",
                "GITHUB_SHA", "CI_COMMIT_SHA",
                "FLY_IMAGE_REF", "K_REVISION", "CONTAINER_APP_REVISION")   # deploy ids: no commit at runtime
_q = queue.Queue(maxsize=MAX_QUEUE)
_ready = threading.Event()                   # set once a key is known
_lock = threading.Lock()
_state = {"inited": False, "worker": None, "registering": False, "dropped": 0, "patched": [], "local": None}


# ---- setup -------------------------------------------------------------------------------

def _config_file():
    return Path(os.environ.get("SHIFTLENS_HOME") or (Path.home() / ".shiftlens")) / "config.json"


def _saved_key(url):
    try:
        return (json.loads(_config_file().read_text(encoding="utf-8")).get(url) or {}).get("api_key")
    except (OSError, ValueError):
        return None


def _save_key(url, key, name):
    f = _config_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data[url] = {"api_key": key, "name": name}
        fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # owner-only where the OS supports it
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, indent=1)
        return True
    except OSError:
        return False


def _default_name():
    script = Path(sys.argv[0]).stem if sys.argv and sys.argv[0] else "python"
    return f"{script} on {socket.gethostname()}"[:100]


def _register(name):
    """Background: POST /register until it works; respects 429 Retry-After."""
    url, wait = _cfg["url"].rstrip("/"), 10
    while True:
        req = urllib.request.Request(url + "/register", data=json.dumps({"company_name": name}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=_cfg["timeout"]) as r:
                key = json.loads(r.read().decode()).get("api_key")
            if key:
                _cfg["api_key"] = key
                saved = _save_key(_cfg["url"], key, name)
                _ready.set()
                where = f"saved in {_config_file()}" if saved else "not saved (could not write the config file; set SHIFTLENS_API_KEY)"
                print(f"ShiftLens: registered bot '{name}'. Dashboard: {APP_URL} (sign in with the key {where}).",
                      file=sys.stderr, flush=True)
                return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = min(3600, int(e.headers.get("Retry-After") or 60))
            elif e.code < 500:
                print(f"ShiftLens: registration failed (HTTP {e.code}); set SHIFTLENS_API_KEY.", file=sys.stderr, flush=True)
                return
        except Exception:
            pass
        time.sleep(wait)
        wait = min(300, wait * 2)


# Local mode keeps its baseline in a file and checks answers in a background thread. On these
# platforms the disk is wiped between runs and background work is frozen between requests, so it
# would never learn what normal looks like. Hosted mode works there. SHIFTLENS_LOCAL_ANYWAY=1
# overrides (for example a function with a persistent disk mounted at SHIFTLENS_HOME).
SERVERLESS = (("AWS_LAMBDA_FUNCTION_NAME", "AWS Lambda"), ("FUNCTION_TARGET", "Google Cloud Functions"),
              ("K_SERVICE", "Google Cloud Run"), ("FUNCTIONS_WORKER_RUNTIME", "Azure Functions"),
              ("VERCEL", "Vercel"), ("NETLIFY", "Netlify"))


def _local_blocked():
    """Why local mode cannot run here, or None."""
    if sys.version_info < (3, 10):
        return (f"local mode needs Python 3.10 or newer (this is {sys.version_info[0]}.{sys.version_info[1]}); "
                "answers are not recorded.")
    if os.environ.get("SHIFTLENS_LOCAL_ANYWAY") == "1":
        return None
    for var, platform in SERVERLESS:
        if os.environ.get(var):
            return (f"local mode does not work on {platform}: its disk is wiped between runs and work in the "
                    "background is paused between requests, so ShiftLens would never learn what normal looks "
                    "like. Answers are not recorded. Use hosted mode there (leave out mode=\"local\"), or run "
                    "local mode on a server or computer that keeps its files.")
    return None


def _start_local(name):
    """Local mode: no registration, no key, nothing sent to ShiftLens's servers. Answers go to
    <SHIFTLENS_HOME or ~/.shiftlens>/<bot>.sqlite and detection runs on this machine."""
    from . import local
    why = _local_blocked()
    if why:
        print(f"ShiftLens: {why}", file=sys.stderr, flush=True)
        _state["local"] = None
        _ready.set()
        return
    try:
        _state["local"] = local.Local(name or _default_name())
        _state["local"].start()
        # Run before Python's own shutdown starts (threading's exit hooks), while the runner can still
        # finish an import; plain atexit is the fallback where that hook does not exist.
        try:
            threading._register_atexit(_local_exit)
        except Exception:
            atexit.register(_local_exit)
    except Exception as e:      # never break the app: answers are dropped (and counted) instead
        print(f"ShiftLens: local mode could not start ({type(e).__name__}: {e}).", file=sys.stderr, flush=True)
        _state["local"] = None
    _ready.set()


def _local_exit():
    """At exit: write answers still in memory to the file (fast, no network), stop the runner and
    say what is waiting. Nothing is dropped: the next start of this bot handles it."""
    try:
        end = time.monotonic() + 2
        while _q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.02)
        if _q.unfinished_tasks:
            print(f"ShiftLens (local): {_q.unfinished_tasks} answer{'' if _q.unfinished_tasks == 1 else 's'} could not be written to the file before the program ended and {'is' if _q.unfinished_tasks == 1 else 'are'} lost.",
                  file=sys.stderr, flush=True)
        if _state["local"] is not None:
            _state["local"].stop()
            _state["local"] = None
    except Exception:
        pass


def init(api_key=None, url=None, timeout=None, name=None, register=True, mode=None):
    """Configure the client. Hosted mode (default): with no key anywhere (argument,
    SHIFTLENS_API_KEY, ~/.shiftlens), registers a bot in the background on first use.
    mode="local" (or SHIFTLENS_MODE=local): keeps everything on this machine. Returns at once."""
    with _lock:
        if mode:
            _cfg["mode"] = str(mode).strip().lower()
        if _cfg["mode"] == "local":
            if _state["local"] is None:
                _start_local(name)
            if _state["worker"] is None:
                _state["worker"] = threading.Thread(target=_work, daemon=True)
                _state["worker"].start()
            _state["inited"] = True
            return
        _cfg.update({k: v for k, v in (("api_key", api_key), ("url", url), ("timeout", timeout)) if v})
        if not _cfg["api_key"]:
            _cfg["api_key"] = _saved_key(_cfg["url"])
        if _cfg["api_key"]:
            _ready.set()
        elif register and not _state["registering"]:
            _state["registering"] = True
            threading.Thread(target=_register, args=(name or _default_name(),), daemon=True).start()
        if _state["worker"] is None:
            _state["worker"] = threading.Thread(target=_work, daemon=True)
            _state["worker"].start()
        _state["inited"] = True


# ---- sending -----------------------------------------------------------------------------

def _post(payload):
    """One answer to /ingest, or one run (payload["_kind"] == "run") to /runs."""
    path = "/runs" if payload.get("_kind") == "run" else "/ingest"
    body = {k: v for k, v in payload.items() if k != "_kind"}
    req = urllib.request.Request(_cfg["url"].rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-API-Key": _cfg["api_key"] or ""})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=_cfg["timeout"]) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:      # 4xx: retrying will not help
                return e.code
        except Exception:
            pass
        if attempt == 1:
            time.sleep(_cfg["retry_after"])
    return None


def _work():
    while True:
        try:
            payload = _q.get(timeout=60)
        except queue.Empty:
            _runs.sweep()           # automatic runs idle for 10 minutes are dropped (not sent)
            continue
        try:
            _ready.wait()
            if _cfg["mode"] == "local":
                if _state["local"] is not None:
                    payload.pop("context", None)        # local mode has no spot-checks yet: never stored
                    _state["local"].put(payload)
                else:
                    _state["dropped"] += 1
            else:
                _post(payload)
        except Exception:
            pass
        finally:
            _q.task_done()


def _clean_version(v):
    v = "" if v is None else str(v).strip()
    return v[:VERSION_MAX] or None


def _prompt_version():
    """auto(prompt_version=...) if given, else SHIFTLENS_PROMPT_VERSION, else None."""
    return _cfg["prompt_version"] or _clean_version(os.environ.get("SHIFTLENS_PROMPT_VERSION"))


def _release():
    """SHIFTLENS_RELEASE ("off" = none), else the first host variable in RELEASE_VARS, else None."""
    own = (os.environ.get("SHIFTLENS_RELEASE") or "").strip()
    if own.lower() == "off":
        return None
    for v in (own, *(os.environ.get(name) for name in RELEASE_VARS)):
        v = (v or "").strip()
        if v:
            return v[:VERSION_MAX]
    return None


def _repo_url(local):
    """SHIFTLENS_REPO_URL; in local mode (nothing reaches us) also the host's repository variables."""
    own = (os.environ.get("SHIFTLENS_REPO_URL") or "").strip()
    if own or not local:
        return own or None
    env = os.environ.get
    if env("VERCEL_GIT_REPO_OWNER") and env("VERCEL_GIT_REPO_SLUG"):
        host = {"github": "github.com", "gitlab": "gitlab.com", "bitbucket": "bitbucket.org"}.get(env("VERCEL_GIT_PROVIDER", ""))
        return f"https://{host}/{env('VERCEL_GIT_REPO_OWNER')}/{env('VERCEL_GIT_REPO_SLUG')}" if host else None
    if env("RAILWAY_GIT_REPO_OWNER") and env("RAILWAY_GIT_REPO_NAME"):
        return f"https://github.com/{env('RAILWAY_GIT_REPO_OWNER')}/{env('RAILWAY_GIT_REPO_NAME')}"
    if env("GITHUB_REPOSITORY") and env("GITHUB_SHA"):
        return f"{env('GITHUB_SERVER_URL') or 'https://github.com'}/{env('GITHUB_REPOSITORY')}"
    if env("CI_PROJECT_URL") and env("CI_COMMIT_SHA"):
        return env("CI_PROJECT_URL")
    return None


def track(prompt, response, context=None, **meta):
    """Queue one exchange; returns at once and never raises. meta: request_id, prompt_version,
    model_version, status, latency_ms, session_id, quality_score, release. context: documents the answer
    should be grounded in (used for a spot-check, never stored). Without prompt_version here,
    the one from auto(prompt_version=...) or SHIFTLENS_PROMPT_VERSION is sent."""
    try:
        if not _state["inited"]:
            init()
        if meta.get("prompt_version") is None:
            meta["prompt_version"] = _prompt_version()
        if meta.get("release") is None:
            meta["release"] = _release()
        if meta.get("repo_url") is None and meta.get("release"):
            meta["repo_url"] = _repo_url(_cfg["mode"] == "local")
        payload = {"prompt": "" if prompt is None else str(prompt), "response": "" if response is None else str(response),
                   "request_id": str(uuid.uuid4()), **{k: v for k, v in meta.items() if v is not None}}
        if context:
            payload["context"] = (context if isinstance(context, str) else "\n\n".join(map(str, context)))[:CONTEXT_MAX]
        _q.put_nowait(payload)
    except queue.Full:
        _state["dropped"] += 1
    except Exception:
        pass


def _send_run(payload):
    """Queue one finished run (runs.py decides what is in it); never raises."""
    try:
        if not _state["inited"]:
            init()
        meta = {"prompt_version": _prompt_version(), "release": _release()}
        if meta["release"]:
            meta["repo_url"] = _repo_url(_cfg["mode"] == "local")
        payload = {**payload, **{k: v for k, v in meta.items() if v is not None}, "_kind": "run"}
        for key, limit in RUN_LIMITS.items():         # the server's limits: a longer field would lose the run
            if isinstance(payload.get(key), str):
                payload[key] = payload[key][:limit]
        if payload.get("context") is not None:
            c = payload["context"]
            payload["context"] = (c if isinstance(c, str) else "\n\n".join(map(str, c)))[:CONTEXT_MAX]
        _q.put_nowait(payload)
    except queue.Full:
        _state["dropped"] += 1
    except Exception:
        pass


def run(question=None, session_id=None, context=None, tools_version=None):
    """An agent run, for exact control: `with shiftlens.run(question) as run:` (or `async with`).
    Every model call auto() sees inside the block belongs to it; run.tool(name, ok=...) and
    `with run.step(name):` add tools the model did not ask for; run.answer(text) sets the answer
    the user saw. Sent when the block ends: the question, the answer, and per tool step only its
    name, ok/failed, time and a keyed hash of the arguments. Optional: plain auto() already
    groups tool steps into runs by itself."""
    return _runs.Run(question, session_id=session_id, context=context, tools_version=tools_version)


def start_run(question=None, session_id=None, context=None, tools_version=None):
    """Like run(), without a `with` block: call .end() yourself."""
    r = run(question, session_id=session_id, context=context, tools_version=tools_version)
    r.__enter__()
    return r


def current_run():
    """The run of the enclosing `with shiftlens.run(...)`, or None."""
    return _runs.current()


def flush(timeout=60):
    """Wait until queued answers are sent (call before a short script exits). Returns True if done.
    Local mode: also waits until every answer is checked and every incident message sent (an
    'opened' message waits 60 s for its note); returns False at once if answers cannot be checked
    yet (the model or `shiftlens[local]` is missing). Anything left is handled at the next start."""
    end = time.monotonic() + timeout
    while _q.unfinished_tasks and time.monotonic() < end:
        time.sleep(0.05)
    if _q.unfinished_tasks:
        return False
    loc = _state["local"]
    if _cfg["mode"] != "local" or loc is None:
        return True
    while time.monotonic() < end:
        try:
            if loc.idle():
                return True
        except Exception:
            return False
        if loc.blocked:
            return False
        time.sleep(0.1)
    return False


def stats():
    out = {"queued": _q.unfinished_tasks, "dropped": _state["dropped"], "has_key": _ready.is_set(),
           "patched": list(_state["patched"]), "mode": _cfg["mode"], **_runs.counts}
    if _state["local"] is not None:
        out.update(local_file=str(_state["local"].path), local_pending=_state["local"].pending())
    return out


def _post_batch(req, retry_wait=10):
    """One batch; a 503 (database briefly down, nothing queued) is retried once."""
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=_cfg["timeout"] * 2) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code != 503 or attempt == 2:
                raise
            time.sleep(retry_wait)


def import_history(pairs, batch=100):
    """Build the bot's baseline at once from past answers: (question, answer) tuples or dicts with
    prompt, response and optional t (ISO time), request_id, prompt_version, model_version. Blocks
    until sent (call it once, not per request). Imports never open incidents or send alerts.
    The server takes 300 a day per bot. Returns {"accepted", "skipped", "batches", "stopped"}."""
    if not _state["inited"]:
        init()
    if _cfg["mode"] == "local":
        return {"accepted": 0, "skipped": len(pairs), "batches": 0, "stopped": "not available in local mode yet"}
    if not _ready.wait(180):
        return {"accepted": 0, "skipped": len(pairs), "batches": 0, "stopped": "no API key yet"}
    rows = []
    for p in pairs:
        if isinstance(p, dict):
            r = {k: str(v) for k, v in p.items() if k in ("prompt", "response", "t", "request_id", "prompt_version", "model_version") and v}
        else:
            r = {"prompt": str(p[0]), "response": str(p[1])}
        if r.get("prompt") and r.get("response"):
            rows.append(r)
    out = {"accepted": 0, "skipped": len(pairs) - len(rows), "batches": 0, "stopped": None}
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        req = urllib.request.Request(_cfg["url"].rstrip("/") + "/ingest/batch", data=json.dumps({"answers": part}).encode(),
                                     headers={"Content-Type": "application/json", "X-API-Key": _cfg["api_key"] or ""})
        try:
            d = _post_batch(req)
            out["accepted"] += d.get("accepted", 0); out["skipped"] += d.get("skipped_over_daily_cap", 0); out["batches"] += 1
            if d.get("skipped_over_daily_cap"):
                out["stopped"] = "daily import cap reached"; out["skipped"] += len(rows) - i - len(part); break
        except urllib.error.HTTPError as e:
            out["stopped"] = f"HTTP {e.code}"; out["skipped"] += len(rows) - i; break
        except Exception as e:
            out["stopped"] = type(e).__name__; out["skipped"] += len(rows) - i; break
    return out


# ---- auto-capture ------------------------------------------------------------------------

def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):   # content parts: [{"type": "text", "text": ...}, ...]
        return "\n".join(p.get("text", "") if isinstance(p, dict) else str(getattr(p, "text", "")) for p in content)
    return "" if content is None else str(content)


def _prompt_of(kwargs):
    for m in reversed(kwargs.get("messages") or []):
        role = m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        if role == "user":
            return _text(m.get("content") if isinstance(m, dict) else getattr(m, "content", None))
    return ""


def _answer_of(result):
    try:
        return _text(result.choices[0].message.content)
    except Exception:
        return ""


def _delta_of(chunk):
    try:
        return chunk.choices[0].delta.content or ""
    except Exception:
        return ""


def _asks_for_tools(result):
    """True when the model's reply asks for tool calls: that reply is a step, not the answer to
    the user (sending it would store an empty or half answer)."""
    try:
        return bool(result.choices[0].message.tool_calls)
    except Exception:
        return False


def _delta_asks_for_tools(chunk):
    try:
        return bool(chunk.choices[0].delta.tool_calls)
    except Exception:
        return False


class _ChatAdapter:
    """Chat Completions (OpenAI, Groq): how to read the question, the answer and a tool step."""
    kind = "chat"
    prompt = staticmethod(_prompt_of)
    answer = staticmethod(_answer_of)
    is_step = staticmethod(_asks_for_tools)

    @staticmethod
    def take(state, chunk):
        state["parts"].append(_delta_of(chunk))
        state["tools"] = state["tools"] or _delta_asks_for_tools(chunk)
        if state["tools"]:
            try:
                for tc in chunk.choices[0].delta.tool_calls or []:
                    call = state.setdefault("calls", {}).setdefault(_get(tc, "index", 0), {"id": None, "name": None})
                    call["id"] = _get(tc, "id") or call["id"]
                    call["name"] = _get(_get(tc, "function"), "name") or call["name"]
            except Exception:
                pass

    @staticmethod
    def stream_calls(state):
        return [(c["id"], c["name"], None) for c in state.get("calls", {}).values()]

    @staticmethod
    def final(state):
        """The streamed answer, or None when the stream was a tool step."""
        return None if state["tools"] else "".join(state["parts"])


# Responses API output items the app itself must act on (run a tool, approve a call): a reply
# with one of these is a step, not the answer. Tools the provider runs (web search, file search,
# code interpreter) come back together with the final message, so those replies are answers.
_CLIENT_STEPS = {"function_call", "custom_tool_call", "computer_call", "local_shell_call", "shell_call",
                 "apply_patch_call", "mcp_approval_request"}


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


class _ResponsesAdapter:
    """OpenAI Responses API (client.responses.create), C1."""
    kind = "responses"

    @staticmethod
    def stream_calls(state):
        return _runs.reply_calls("responses", state.get("response"))

    @staticmethod
    def prompt(kwargs):
        """input is a string or a list of items; the question is the last user message."""
        inp = kwargs.get("input")
        if isinstance(inp, str):
            return inp
        for item in reversed(inp or []):
            if _get(item, "role") == "user":
                content = _get(item, "content")
                if isinstance(content, str):
                    return content
                return "".join(str(_get(part, "text") or "") for part in content or []
                               if _get(part, "type") in ("input_text", "text"))
        return ""

    @staticmethod
    def answer(result):
        try:
            return _text(result.output_text)
        except Exception:
            return ""

    @staticmethod
    def is_step(result):
        """A tool step, or no answer yet (background=True returns a queued response)."""
        try:
            if _get(result, "status") in ("queued", "in_progress"):
                return True
            types = [_get(item, "type") for item in _get(result, "output") or []]
            if any(t in _CLIENT_STEPS for t in types):
                return True
            return not _ResponsesAdapter.answer(result) and any(str(t).endswith("_call") for t in types)
        except Exception:
            return False

    @staticmethod
    def take(state, event):
        kind = _get(event, "type")
        if kind == "response.output_text.delta":
            state["parts"].append(_get(event, "delta") or "")
        elif kind == "response.output_item.added" and _get(_get(event, "item"), "type") in _CLIENT_STEPS:
            state["tools"] = True
        elif kind in ("response.completed", "response.incomplete") and _get(event, "response") is not None:
            state["response"] = _get(event, "response")

    @staticmethod
    def final(state):
        done = state.get("response")
        if done is not None:            # the finished response is the most reliable source
            return None if _ResponsesAdapter.is_step(done) else _ResponsesAdapter.answer(done)
        return None if state["tools"] else "".join(state["parts"])


class _AnthropicAdapter:
    """Anthropic Messages API (client.messages.create), C2. A reply that stops for a tool the app
    runs (stop_reason "tool_use") or that the app must continue ("pause_turn") is a step. Tools
    Anthropic runs itself (web search, code execution) come back with the answer."""
    STEP_STOPS = ("tool_use", "pause_turn")
    kind = "anthropic"

    @staticmethod
    def stream_calls(state):
        return list(state.get("calls", []))

    @staticmethod
    def _text_of(content):
        if isinstance(content, str):
            return content
        return "".join(str(_get(b, "text") or "") for b in content or [] if _get(b, "type") == "text")

    @staticmethod
    def prompt(kwargs):
        """The last user message with text (a message holding only tool results is not the question)."""
        for m in reversed(list(kwargs.get("messages") or [])):
            if _get(m, "role") == "user":
                text = _AnthropicAdapter._text_of(_get(m, "content"))
                if text:
                    return text
        return ""

    @staticmethod
    def answer(result):
        try:
            return _AnthropicAdapter._text_of(result.content)
        except Exception:
            return ""

    @staticmethod
    def is_step(result):
        try:
            return (_get(result, "stop_reason") in _AnthropicAdapter.STEP_STOPS
                    or any(_get(b, "type") == "tool_use" for b in _get(result, "content") or []))
        except Exception:
            return False

    @staticmethod
    def take(state, event):
        kind = _get(event, "type")
        if kind == "content_block_delta" and _get(_get(event, "delta"), "type") == "text_delta":
            state["parts"].append(_get(_get(event, "delta"), "text") or "")
        elif kind == "content_block_start" and _get(_get(event, "content_block"), "type") == "tool_use":
            state["tools"] = True
            block = _get(event, "content_block")
            state.setdefault("calls", []).append((_get(block, "id"), _get(block, "name"), None))
        elif kind == "message_delta" and _get(_get(event, "delta"), "stop_reason") in _AnthropicAdapter.STEP_STOPS:
            state["tools"] = True

    @staticmethod
    def final(state):
        return None if state["tools"] else "".join(state["parts"])


def _record(kwargs, answer, t0, model=None, status="ok", adapter=_ChatAdapter):
    try:
        track(adapter.prompt(kwargs), answer, model_version=kwargs.get("model") or model,
              latency_ms=int((time.monotonic() - t0) * 1000), status=status)
    except Exception:
        pass


class _Stream:
    """Passes every chunk through unchanged; records the joined text when the stream ends."""
    def __init__(self, inner, kwargs, t0, adapter=_ChatAdapter, run=None):
        self._inner, self._kwargs, self._t0, self._done = inner, kwargs, t0, False
        self._adapter, self._state, self._run = adapter, {"parts": [], "tools": False}, run

    def _take(self, chunk):
        try:
            self._adapter.take(self._state, chunk)
        except Exception:
            pass

    def _finish(self):
        if not self._done:
            self._done = True
            try:
                answer = self._adapter.final(self._state)
            except Exception:
                return
            if answer is None:           # a tool step, not an answer: it belongs to a run
                done = self._state.get("response")
                _runs.after_step(self._run, self._adapter.kind, _prompt_safe(self._adapter, self._kwargs), self._t0,
                                 self._adapter.stream_calls(self._state), response_id=_get(done, "id"))
            elif not _runs.after_answer(self._run, answer, model=self._kwargs.get("model")):
                _record(self._kwargs, answer, self._t0, adapter=self._adapter)

    def __iter__(self):
        return self

    def __next__(self):
        try:
            chunk = next(self._inner)
        except StopIteration:
            self._finish()
            raise
        self._take(chunk)
        return chunk

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            chunk = await self._inner.__anext__()
        except StopAsyncIteration:
            self._finish()
            raise
        self._take(chunk)
        return chunk

    def __enter__(self):
        self._inner.__enter__(); return self

    def __exit__(self, *a):
        self._finish(); return self._inner.__exit__(*a)

    async def __aenter__(self):
        await self._inner.__aenter__(); return self

    async def __aexit__(self, *a):
        self._finish(); return await self._inner.__aexit__(*a)

    def __getattr__(self, name):
        return getattr(self._inner, name)


# What each reader expects back; anything else is not recorded (and the developer is told once).
_ChatAdapter.recognises = staticmethod(lambda r: hasattr(r, "choices"))
_ResponsesAdapter.recognises = staticmethod(lambda r: hasattr(r, "output") and hasattr(r, "status"))
_AnthropicAdapter.recognises = staticmethod(lambda r: hasattr(r, "content") and hasattr(r, "stop_reason"))

_log = logging.getLogger("shiftlens")
_noticed = set()
_inside = contextvars.ContextVar("shiftlens_inside", default=False)   # a wrapped call is running


def _notice(label, why, advice="so it is not tracked; call shiftlens.track(question, answer) after it"):
    """Tell the developer once per call type, through logging (never raises into the app; with no
    logging set up it prints to stderr; silence it with logging.getLogger("shiftlens").setLevel("ERROR")).
    Not the warnings module: apps run with -W error or pytest's filterwarnings=error would turn it
    into an exception."""
    try:
        if (label, why) in _noticed:
            return
        _noticed.add((label, why))
        _log.warning("ShiftLens: %s %s%s. (shown once)", label, why, ", " + advice if advice else "")
    except Exception:
        pass


_runs._hooks.update(send=_send_run, notice=lambda label, why: _notice(label, why, advice=""),
                    home=lambda: _config_file().parent,
                    record=lambda kwargs, answer, t0, model=None, status="ok": _record(kwargs, answer, t0, model, status))


def _is_raw(result):
    """A raw HTTP response (with_raw_response / with_streaming_response): its body belongs to the
    app, so ShiftLens does not read it."""
    return hasattr(result, "http_response")


def _prompt_safe(adapter, kwargs):
    try:
        return adapter.prompt(kwargs)
    except Exception:
        return ""


def _begin(adapter, kwargs, t0):
    """The run this call belongs to (runs.py), or None."""
    return _runs.begin(adapter.kind, kwargs, _prompt_safe(adapter, kwargs), t0)


def _failed(run, kwargs, t0, adapter):
    if not _runs.after_answer(run, "", status="error"):
        _record(kwargs, "", t0, status="error", adapter=adapter)


def _after(result, kwargs, t0, adapter, label="this call", run=None):
    """What a wrapped call returns: the library's own result, or a pass-through stream wrapper."""
    if _is_raw(result):
        _notice(label, "returned a raw HTTP response (with_raw_response or with_streaming_response)")
        return result
    if kwargs.get("stream"):
        try:
            return _Stream(iter(result) if not hasattr(result, "__next__") and not hasattr(result, "__anext__")
                           else result, kwargs, t0, adapter, run)
        except Exception:
            _notice(label, f"returned a stream ShiftLens does not recognise ({type(result).__name__})")
            return result
    try:
        if not adapter.recognises(result):
            _notice(label, f"returned a reply ShiftLens does not recognise ({type(result).__name__})")
        elif adapter.is_step(result):          # a tool-call reply is a step, not an answer
            _runs.after_step(run, adapter.kind, _prompt_safe(adapter, kwargs), t0,
                             _runs.reply_calls(adapter.kind, result),
                             response_id=getattr(result, "id", None) if adapter.kind == "responses" else None)
        elif not _runs.after_answer(run, adapter.answer(result), model=kwargs.get("model") or getattr(result, "model", None)):
            _record(kwargs, adapter.answer(result), t0, model=getattr(result, "model", None), adapter=adapter)
    except Exception:
        pass
    return result


def _wrap_sync(orig, adapter=_ChatAdapter, label="this call"):
    def create(self, *args, **kwargs):
        if _inside.get():                    # called from inside another wrapped call: counted there
            return orig(self, *args, **kwargs)
        t0, token = time.monotonic(), _inside.set(True)
        run = _begin(adapter, kwargs, t0)
        try:
            result = orig(self, *args, **kwargs)
        except Exception:
            _failed(run, kwargs, t0, adapter)
            raise
        finally:
            _inside.reset(token)
        return _after(result, kwargs, t0, adapter, label, run)
    create.__shiftlens__ = True
    create.__wrapped__ = orig
    return create


def _wrap_async(orig, adapter=_ChatAdapter, label="this call"):
    async def create(self, *args, **kwargs):
        if _inside.get():
            return await orig(self, *args, **kwargs)
        t0, token = time.monotonic(), _inside.set(True)
        run = _begin(adapter, kwargs, t0)
        try:
            result = await orig(self, *args, **kwargs)
        except Exception:
            _failed(run, kwargs, t0, adapter)
            raise
        finally:
            _inside.reset(token)
        return _after(result, kwargs, t0, adapter, label, run)
    create.__shiftlens__ = True
    create.__wrapped__ = orig
    return create


class _StreamManager:
    """Anthropic messages.stream(): the library's own context manager, passed through. When the
    `with` block ends, the final message the library itself assembled is recorded (or nothing, if
    it was a tool step). The request is made on entering, so a failure there is recorded as an error."""

    def __init__(self, inner, kwargs, adapter, label, run=None):
        self._inner, self._kwargs, self._adapter, self._label = inner, kwargs, adapter, label
        self._t0, self._stream, self._run = time.monotonic(), None, run

    def _entered(self, stream):
        self._stream = stream
        return stream

    def _failed(self):
        _failed(self._run, self._kwargs, self._t0, self._adapter)

    def _finish(self, exc_type):
        try:
            if exc_type is not None:
                if getattr(exc_type, "__module__", "").split(".")[0] in ("anthropic", "httpx", "httpx2"):
                    self._failed()           # the provider or the connection failed mid-stream
                return                       # the app's own code raised: no answer to record
            msg = getattr(self._stream, "current_message_snapshot", None)
            if msg is None or not self._adapter.recognises(msg):
                _notice(self._label, "ended without a final message ShiftLens recognises")
            elif self._adapter.is_step(msg):
                _runs.after_step(self._run, self._adapter.kind, _prompt_safe(self._adapter, self._kwargs), self._t0,
                                 _runs.reply_calls(self._adapter.kind, msg))
            elif not _runs.after_answer(self._run, self._adapter.answer(msg), model=getattr(msg, "model", None)):
                _record(self._kwargs, self._adapter.answer(msg), self._t0,
                        model=getattr(msg, "model", None), adapter=self._adapter)
        except Exception:
            pass

    def __enter__(self):
        try:
            return self._entered(self._inner.__enter__())
        except Exception:
            self._failed()
            raise

    def __exit__(self, *exc):
        try:
            return self._inner.__exit__(*exc)
        finally:
            self._finish(exc[0])

    async def __aenter__(self):
        try:
            return self._entered(await self._inner.__aenter__())
        except Exception:
            self._failed()
            raise

    async def __aexit__(self, *exc):
        try:
            return await self._inner.__aexit__(*exc)
        finally:
            self._finish(exc[0])

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _wrap_stream_manager(orig, adapter, label):
    """messages.stream() is not a coroutine even on the async client: it returns a manager."""
    def stream(self, *args, **kwargs):
        manager = orig(self, *args, **kwargs)
        try:
            if hasattr(manager, "__enter__") or hasattr(manager, "__aenter__"):
                return _StreamManager(manager, kwargs, adapter, label, _begin(adapter, kwargs, time.monotonic()))
            _notice(label, f"returned something ShiftLens does not recognise ({type(manager).__name__})")
        except Exception:
            pass
        return manager
    stream.__shiftlens__ = True
    stream.__wrapped__ = orig
    return stream


# What auto() patches: (library, module, sync class, async class, adapter, methods, call name).
# Only these methods of these classes are replaced, each by a wrapper that calls the original
# first and returns its result unchanged. "stream" here is Anthropic's context-manager helper.
_TARGETS = [
    ("openai", "openai.resources.chat.completions", "Completions", "AsyncCompletions", _ChatAdapter,
     ("create", "parse"), "chat.completions"),
    ("groq", "groq.resources.chat.completions", "Completions", "AsyncCompletions", _ChatAdapter,
     ("create",), "chat.completions"),
    ("openai", "openai.resources.responses", "Responses", "AsyncResponses", _ResponsesAdapter,
     ("create", "parse"), "responses"),
    ("anthropic", "anthropic.resources.messages", "Messages", "AsyncMessages", _AnthropicAdapter,
     ("create", "parse", "stream"), "messages"),
]


def auto(prompt_version=None, mode=None, **init_kwargs):
    """Track every chat completion of the OpenAI and Groq Python clients, every OpenAI Responses
    API call and every Anthropic messages call (sync, async, streaming with stream=True, and the
    parse() and stream() helpers). Libraries that are not installed are skipped. A raw response
    (with_raw_response, with_streaming_response) is not tracked: one log line says so, once.
    Returns what was patched.
    prompt_version: name of your current prompt ("v1"); change it when you change the prompt.
    Calling auto() again with a new value switches to it."""
    import importlib
    if prompt_version is not None:
        _cfg["prompt_version"] = _clean_version(prompt_version)
    init(mode=mode, **init_kwargs)
    for lib, module, sync_name, async_name, adapter, methods, call in _TARGETS:
        try:
            mod = importlib.import_module(module)
        except Exception:
            continue
        for cls_name, wrap in ((sync_name, _wrap_sync), (async_name, _wrap_async)):
            for method in methods:
                try:
                    cls = getattr(mod, cls_name, None)
                    orig = cls.__dict__.get(method) if cls else None
                    if orig is None or getattr(orig, "__shiftlens__", False):
                        continue
                    label = f"{lib} {call}.{method}()"
                    setattr(cls, method, _wrap_stream_manager(orig, adapter, label) if method == "stream"
                            else wrap(orig, adapter, label))
                    _state["patched"].append(f"{lib}.{cls_name}" + ("" if method == "create" else f".{method}"))
                except Exception:
                    continue
    for integration in ("agents_sdk", "langchain_cb"):
        try:
            _state["patched"].extend(importlib.import_module(f".{integration}", __name__).install())
        except Exception:
            pass
    return list(_state["patched"])
