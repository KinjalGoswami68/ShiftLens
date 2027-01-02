"""
The `shiftlens` command (local mode). Plain words, times in this computer's time zone, and every
problem ends with what to do next.

  shiftlens init [PATH]                      find the AI libraries a project uses and set it up
  shiftlens local setup                      download the model once
  shiftlens local status [BOT]               what ShiftLens knows about a bot
  shiftlens local alerts [BOT] [slack|discord|webhook [URL] | off]
  shiftlens local run [BOT]                  check waiting answers and send waiting messages now
  shiftlens local demo [--print]             see an alert in about a minute, on a throwaway bot
  shiftlens incidents [BOT]                  list incidents
  shiftlens incident N [BOT]                 one incident in full
  shiftlens runs [BOT]                       list agent runs (a question, its tool steps, the answer)
  shiftlens run N [BOT]                      one run in full

BOT is the name your app uses (shiftlens.auto(mode="local", name=...)); it can be left out when
there is only one bot on this computer.
"""
import argparse
import getpass
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from . import local as _local

SEVERITY = {1: "high", 2: "medium", 3: "low"}
SENT_TO = {"slack": "Slack", "discord": "Discord", "webhook": "your webhook", "stderr": "your app's error output"}
ACTION = {"open": "opened", "escalate": "escalated", "resolve": "resolved"}   # the words the messages use


class Stop(Exception):
    """Print the message and exit with code 1."""


def out(text=""):
    print(text, flush=True)


# ---- small helpers ----------------------------------------------------------------------------
def when(dt, now=None):
    """A time in this computer's time zone: 'today 14:05', 'yesterday 09:12', 'Mon 28 Dec 14:05'."""
    if dt is None:
        return "-"
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    t = dt.astimezone()
    now = (now or datetime.now(timezone.utc)).astimezone()
    if t.date() == now.date():
        return f"today {t:%H:%M}"
    if t.date() == (now - timedelta(days=1)).date():
        return f"yesterday {t:%H:%M}"
    if t.year == now.year:
        return f"{t:%a} {t.day} {t:%b %H:%M}"
    return f"{t.day} {t:%b %Y %H:%M}"


def plain(text):
    """Slack formatting -> plain terminal text (no *bold*, _italic_, `code` or evidence ids)."""
    text = re.sub(r" _\([^)]*\)_", "", text or "")
    text = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", text)
    text = re.sub(r"(?<![\w_])_([^_\n]+)_(?![\w_])", r"\1", text)
    return text.replace("`", "")


def local_times(text, ref):
    """The note's UTC times ('07:48 UTC', '2026-12-27 09:12 UTC') in this computer's time zone.
    `ref`: when the note was written; a time without a date is the last such time before it."""
    ref = ref.astimezone(timezone.utc)

    def full(m):
        t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return when(t, ref)

    def short(m):
        t = ref.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if t > ref:
            t -= timedelta(days=1)
        return when(t, ref)
    text = re.sub(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC", full, text)
    return re.sub(r"\b(\d{2}):(\d{2}) UTC", short, text)


def n_of(n, word):
    """'1 answer', '3 answers'."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def bots():
    """{display name: file} for every local bot on this computer."""
    found = {}
    home = _local.home()
    if not home.exists():
        return found
    import sqlite3
    for f in sorted(home.glob("*.sqlite")):
        try:
            c = sqlite3.connect(f"file:{f}?mode=ro", uri=True, timeout=5)
            row = c.execute("SELECT name FROM bots ORDER BY id LIMIT 1").fetchone()
            c.close()
        except sqlite3.Error:
            continue
        if row:
            found[row[0]] = f
    return found


def pick(name):
    """The bot's name, from the argument or the only bot on this computer."""
    all_bots = bots()
    if name:
        if name in all_bots or _local.db_path(name).exists():
            return name
        hint = ("Bots on this computer: " + ", ".join(f'"{b}"' for b in all_bots) + ".") if all_bots else \
            NO_BOTS
        raise Stop(f'There is no local bot called "{name}". {hint}')
    if not all_bots:
        raise Stop(NO_BOTS)
    if len(all_bots) > 1:
        raise Stop("There is more than one bot on this computer: " + ", ".join(f'"{b}"' for b in all_bots)
                   + ". Add the name, for example: shiftlens incidents \"" + next(iter(all_bots)) + "\"")
    return next(iter(all_bots))


NO_BOTS = ("There are no local bots on this computer yet. Add shiftlens.auto(mode=\"local\") to your app "
           "and let it answer one question; the bot appears here after that.")


def open_bot(name):
    return _local.Local(name, embed=lambda texts: (_ for _ in ()).throw(RuntimeError("not used")),
                        log=lambda *a: None)


def model_ready():
    from .engine import embed_local
    d = embed_local.model_dir()
    return d.exists() and any(d.iterdir())


def needs_extras():
    """None if local mode's packages are installed, else what to do."""
    if sys.version_info < (3, 10):
        return (f"Local mode needs Python 3.10 or newer; this is Python {sys.version_info[0]}.{sys.version_info[1]}. "
                "Install a newer Python, then run: pip install \"shiftlens[local]\"")
    from importlib.util import find_spec       # finds the packages without loading them (fast)
    if find_spec("fastembed") is None or find_spec("numpy") is None:
        return "Local mode needs a few more packages. Install them with:\n  pip install \"shiftlens[local]\"\n" \
               "Then run: shiftlens local setup"
    return None


# ---- commands -----------------------------------------------------------------------------------
CERT_HELP = ("this computer could not check Hugging Face's security certificate. That happens when antivirus "
             "software or a company network inspects secure connections. Allow huggingface.co in that software, "
             "or set SSL_CERT_FILE to a file that contains its certificate, then run: shiftlens local setup")


def _reach_hugging_face():
    """None if huggingface.co answers over a checked secure connection, else what to do. Fails in
    seconds instead of the model library's retries (about 40 s) when the connection cannot work."""
    try:
        from huggingface_hub.utils import get_session
        get_session().head("https://huggingface.co/api/models/Qdrant/bge-small-en-v1.5-onnx-Q", timeout=15)
        return None
    except Exception as e:
        chain, err = [], e
        while err is not None and len(chain) < 10:
            chain.append(err)
            err = err.__cause__ or err.__context__
        text = " ".join(f"{type(x).__name__} {x}" for x in chain)
        if "CERTIFICATE_VERIFY_FAILED" in text or "SSLCertVerificationError" in text:
            return "The download cannot start: " + CERT_HELP
        if "ImportError" in text or "ModuleNotFoundError" in text:
            return None                     # the library checks again when it downloads
        return (f"The download cannot start: huggingface.co did not answer ({type(e).__name__}). Check your "
                "internet connection, then run: shiftlens local setup")


def _quiet_model_library():
    """The model libraries log retries in colour, warn about tokens and Windows symlinks, and draw
    progress bars; the command prints one plain line before and one after instead."""
    import os
    import warnings
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    warnings.filterwarnings("ignore", module="huggingface_hub")
    try:
        from loguru import logger
        logger.disable("fastembed")
    except Exception:
        pass
    try:
        from huggingface_hub.utils import logging as hf_logging
        hf_logging.set_verbosity_error()
        from huggingface_hub.utils import disable_progress_bars
        disable_progress_bars()
    except Exception:
        pass


HF_PATH_VARS = ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_XET_CACHE", "HF_ASSETS_CACHE")


def keep_library_files_inside():
    """The model library (huggingface_hub) keeps small files of its own, such as download logs and
    settings, under HF_HOME (by default ~/.cache/huggingface). In this command's process only, they
    go to <ShiftLens folder>/hf, so deleting the ShiftLens folder removes everything local mode
    wrote. Never set in the app's process: there HF_HOME is the app's own setting (and the app does
    not download; it loads the model from local files only)."""
    import os
    os.environ["HF_HOME"] = str(_local.home() / "hf")
    for k in HF_PATH_VARS:                  # these would point parts of it elsewhere again
        os.environ.pop(k, None)


def cmd_setup(args):
    missing = needs_extras()
    if missing:
        raise Stop(missing)
    from .engine import embed_local
    if model_ready():
        try:
            embed_local.Embedder()._load()
            out(f"The model is already on this computer ({embed_local.model_dir()}). Nothing to do.")
            out("Next: add shiftlens.auto(mode=\"local\") to your app.")
            return
        except Exception:
            out("The model files on this computer are incomplete. Downloading them again.")
    _quiet_model_library()                  # before the libraries are imported: they read it once
    problem = _reach_hugging_face()
    if problem:
        raise Stop(problem)
    out("Downloading the model ShiftLens uses to compare answers (about 70 MB, only this once). "
        "This can take a minute or two...")
    try:
        embed_local.setup(log=lambda *a: None)
    except Exception as e:
        raise Stop(f"The download did not finish ({type(e).__name__}). Check your internet connection, "
                   "then run: shiftlens local setup")
    out(f"Done. The model is saved in {embed_local.model_dir()} and works without internet from now on.")
    out("Next: add shiftlens.auto(mode=\"local\") to your app.")


def _learning_line(L):
    lr = L.store.get_learning(L.bot_id)
    c = L.store.conn
    n = c.execute("SELECT count(*) FROM outputs WHERE bot_id = ? AND source = 'live'", (L.bot_id,)).fetchone()[0]
    if lr["state"] == "ready":
        return f"knows what normal looks like (since {when(lr.get('ready_at'))}); {n_of(n, 'answer')} checked"
    return f"is still learning what normal looks like: {n_of(n, 'answer')} so far"   # the rule: _ready_line


def _hour(t):
    return t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def earliest_ready(stamps, min_rows, min_hours, now):
    """(time or None, answers still needed) for a bot that is not ready: the earliest moment its
    answers can meet the learning rule's count and clock-hour parts (shiftlens.engine.learning), if
    answers keep arriving. Clock hours are counted in UTC, as the rule counts them. time None: the
    hours part is already met. The rule's third part, a settled threshold, cannot be known ahead."""
    seen = {_hour(t) for t in stamps}
    need_rows = max(0, min_rows - len(stamps))
    need_hours = max(0, min_hours - len(seen))
    if not need_hours:
        return None, need_rows
    t, found = _hour(now), 0
    while True:
        if t not in seen:
            found += 1
            if found == need_hours:
                return max(t, now), need_rows
        t += timedelta(hours=1)


def _ready_line(L, now=None):
    """'Ready at the earliest: ...' for a bot that is not ready yet; None when it is ready or the
    numbers are not available (installed without [local])."""
    lr = L.store.get_learning(L.bot_id)
    if lr["state"] == "ready":
        return None
    try:
        from .engine import learning
        from .engine.sqlite_store import NOT_FAILED
    except ImportError:
        return None
    now = now or datetime.now(timezone.utc)
    stamps = [datetime.fromisoformat(r[0]) for r in L.store.conn.execute(
        f"""SELECT ts FROM outputs WHERE bot_id = ? AND is_anomaly = 0 AND response_embedding IS NOT NULL
            AND {NOT_FAILED} ORDER BY ts DESC LIMIT 500""", (L.bot_id,)).fetchall()]
    at, need_rows = earliest_ready(stamps, learning.MIN_ROWS, learning.MIN_HOURS, now)
    rule = (f"It needs at least {learning.MIN_ROWS} answers spread over at least {learning.MIN_HOURS} different "
            "clock hours (UTC), then a settled threshold, which can take more answers.")
    more = f"{need_rows} more {'answer' if need_rows == 1 else 'answers'}"
    if at is not None:
        start = "with its next answer" if at <= now else f"{when(at, now)}, if answers keep arriving until then"
        return f"Ready at the earliest: {start}" + (f", and after {more}" if need_rows else "") + f". {rule}"
    if need_rows:
        return f"Ready at the earliest: after {more}. {rule}"
    lo, hi = lr.get("threshold_low"), lr.get("threshold_high")
    width = f" (it still varies by {hi - lo:.3f}; it must vary by less than {learning.MAX_WIDTH})" \
        if lo is not None and hi is not None else ""
    return (f"Ready: when its threshold settles{width}. It has enough answers and clock hours; "
            "more answers usually settle it.")


def _alerts_line(name):
    from . import local_alerts
    try:
        d = local_alerts.destination(_local.slug(name))
    except local_alerts.Refused as e:
        return f"unknown ({e})"
    if not d:
        return "printed in your app's error output (no destination set)"
    return f"{local_alerts.NAMES[d['destination']].replace('The webhook', 'your webhook')} (address ending ...{d['url'][-4:]})"


def cmd_status(args):
    name = pick(args.bot)
    L = open_bot(name)
    answers, messages = L.waiting()
    open_incs = L.store.open_incidents(L.bot_id)
    out(f"Bot: {name}")
    out(f"File: {L.path}")
    out(f"Model: {'on this computer' if model_ready() else 'not downloaded yet'}")
    out(f"ShiftLens {_learning_line(L)}")
    ready = _ready_line(L)
    if ready:
        out(ready)
    out("Waiting: " + (f"{n_of(answers, 'answer')} to check, {n_of(messages, 'message')} to send"
                       if answers or messages else "nothing"))
    out(f"Alerts go to: {_alerts_line(name)}")
    out(f"Open incidents: {len(open_incs)}")
    nxt = []
    missing = needs_extras()
    if missing:
        nxt.append(missing.replace("\n", "\n  "))
    elif not model_ready():
        nxt.append("Download the model: shiftlens local setup")
    if (answers or messages) and not missing:
        nxt.append(f'Handle the waiting work now: shiftlens local run "{name}" (or just start your app)')
    if open_incs:
        nxt.append(f"See the open incident: shiftlens incident {open_incs[-1]['id']} \"{name}\"")
    if "no destination" in _alerts_line(name):
        nxt.append(f'Send alerts to Slack, Discord or your own webhook: shiftlens local alerts "{name}" slack')
    if nxt:
        out()
        out("Next:")
        for line in nxt:
            out(f"  {line}")
    L.store.close()


def cmd_alerts(args):
    from . import local_alerts
    name = "*" if args.all_bots else pick(args.bot)
    who = "every local bot" if name == "*" else f'"{name}"'
    key = "*" if name == "*" else _local.slug(name)
    if not args.where:
        if name == "*":
            d = (local_alerts._read().get("alerts") or {}).get("*")
            out(f"Default for every local bot: {local_alerts.NAMES[d['destination']] if d else 'none'}")
        else:
            out(f"Alerts for {who} go to: {_alerts_line(name)}")
        out(f'To change it: shiftlens local alerts "{name}" slack   (or discord, webhook, off)')
        return
    if args.where == "off":
        if local_alerts.remove(key):
            out(f"Alerts for {who} are printed in your app's error output again.")
        else:
            out(f"Alerts for {who} had no destination; nothing changed.")
        return
    url = args.url
    if not url:
        hint = {"slack": "Slack incoming webhook URL", "discord": "Discord webhook URL",
                "webhook": "webhook URL (https://..., or http://localhost:PORT/...)"}[args.where]
        url = getpass.getpass(f"Paste the {hint} (it stays hidden): ").strip()
    if not url:
        raise Stop("No URL given; nothing changed.")
    out(f"Sending a test message to {local_alerts.NAMES[args.where].replace('The webhook', 'your webhook')}...")
    try:
        res = local_alerts.configure("every local bot" if name == "*" else name, key, args.where, url)
    except local_alerts.Refused as e:
        raise Stop(f"Not saved: {e}. Fix the URL and run the command again.")
    out(f"Saved. Alerts for {who} will go there (address ending ...{res['ends_with']}).")
    if res.get("signing_secret"):
        out()
        out("Your signing secret (shown only now, save it in your receiver):")
        out(f"  {res['signing_secret']}")
        out("Each message carries X-ShiftLens-Signature; check it with this secret (see docs/LOCAL_MODE.md).")


def cmd_run(args):
    name = pick(args.bot)
    missing = needs_extras()
    if missing:
        raise Stop(missing)
    L = _local.Local(name, log=lambda *a: None)
    try:
        if not L.try_lock():
            out(f'Your app is running ShiftLens for "{name}" right now, so it handles the waiting work. '
                "Nothing to do here.")
            return
        answers, messages = L.waiting()
        if not answers and not messages:
            out(f'Nothing is waiting for "{name}".')
            return
        out(f"Waiting: {n_of(answers, 'answer')} to check, {n_of(messages, 'message')} to send.")
        sent = checked = 0
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            L.try_lock()
            sent += L.deliver()
            L.sweep()
            checked += L.process_pending()
            if L.blocked:
                raise Stop("The model is not on this computer yet. Run: shiftlens local setup")
            a, m = L.waiting()
            if not a and not m:
                break
            due_now = L.store.conn.execute("SELECT count(*) FROM outbox WHERE sent_at IS NULL AND given_up_at IS NULL "
                                           "AND due_at <= ? AND (next_try_at IS NULL OR next_try_at <= ?)",
                                           (_local._iso(L.clock()),) * 2).fetchone()[0]
            if not a and not due_now:
                time.sleep(1)       # an 'opened' message waits 60 s for its note, or a retry waits
        a, m = L.waiting()
        out(f"Done: {n_of(checked, 'answer')} checked, {n_of(sent, 'message')} sent.")
        if a or m:
            out(f"Still waiting: {n_of(a, 'answer')}, {n_of(m, 'message')}. They are handled the next time your app runs, "
                f'or run: shiftlens local run "{name}" --wait 600')
        failed = L.store.conn.execute("SELECT incident_id, last_error FROM outbox WHERE sent_at IS NULL AND "
                                      "given_up_at IS NULL AND last_error IS NOT NULL").fetchall()
        for inc_id, err in failed:
            out(f"Incident #{inc_id}: the last try did not work ({err}). Check: shiftlens local alerts \"{name}\"")
    finally:
        L.release()
        L.store.close()


def cmd_demo(args):
    from . import demo
    missing = needs_extras()
    if missing:
        raise Stop(missing)
    if not model_ready():
        raise Stop("The demo uses the model, which is not on this computer yet. Run: shiftlens local setup")
    out(f'ShiftLens local demo: a throwaway bot called "{demo.NAME}" gets made-up answers, then is deleted.')
    out("Your own bots are not touched. A real bot alerts only after it has seen answers in at least "
        "2 different clock hours; the demo's answers are given times over the last two hours, so it can "
        "show an alert now.")
    out()
    try:
        code = demo.run(out=out, print_only=args.print_only)
    except demo.Refused as e:
        raise Stop(str(e))
    except Exception as e:
        from .engine.embed_local import ModelMissing
        if isinstance(e, ModelMissing):
            raise Stop(f"The model could not be loaded: {e}")
        raise
    out()
    out('Next: add shiftlens.auto(mode="local", name="Your bot") to your app, then run: shiftlens local status')
    return code


def cmd_incidents(args):
    name = pick(args.bot)
    L = open_bot(name)
    c = L.store.conn
    rows = c.execute("""SELECT id, status, severity, opened_at, closed_at, reasons FROM incidents WHERE bot_id = ?
                        ORDER BY id DESC LIMIT ?""", (L.bot_id, args.last)).fetchall()
    if not rows:
        out(f'No incidents for "{name}" yet. ShiftLens {_learning_line(L)}.')
        ready = _ready_line(L)
        if ready:
            out(ready)
        L.store.close()
        return
    total = c.execute("SELECT count(*) FROM incidents WHERE bot_id = ?", (L.bot_id,)).fetchone()[0]
    out(f'Incidents for "{name}" (newest first, times in this computer\'s time zone):')
    out()
    for i, status, sev, opened, closed, reasons in rows:
        first = (json.loads(reasons) or ["-"])[0]
        span = f"opened {when(opened)}" + (f", resolved {when(closed)}" if closed else "")
        state = "OPEN" if status == "open" else "resolved"
        out(f"  #{i:<4} {state:<8}  {SEVERITY.get(sev, sev):<6}  {span}")
        out(f"         {first[:110]}")
    if total > len(rows):
        out(f"\n  ...and {total - len(rows)} older. Show more with --last {total}.")
    out()
    out(f"Details: shiftlens incident {rows[0][0]}" + (f' "{name}"' if len(bots()) > 1 else ""))
    L.store.close()


def short_release(v):
    """A commit id shortened to 7 characters; any other label as it is."""
    return v[:7] if re.fullmatch(r"[0-9a-f]{8,40}", v or "") else v


def store_time(t):
    from .engine.sqlite_store import iso
    return iso(t) if isinstance(t, datetime) else t


def release_line(conn, bot_id, inc):
    """The release (deployed commit or deploy id) answers carried when the incident opened, and any
    later ones during it. Context only: no check runs on it."""
    end = inc["closed_at"] or inc["last_signal_at"] or inc["opened_at"]
    before = conn.execute("SELECT release_label FROM outputs WHERE bot_id = ? AND ts <= ? AND release_label IS NOT NULL "
                          "ORDER BY ts DESC LIMIT 1", (bot_id, store_time(inc["opened_at"]))).fetchone()
    during = [r[0] for r in conn.execute(
        "SELECT release_label FROM outputs WHERE bot_id = ? AND ts > ? AND ts <= ? AND release_label IS NOT NULL "
        "GROUP BY release_label ORDER BY min(ts)", (bot_id, store_time(inc["opened_at"]), store_time(end)))]
    later = [r for r in during if not before or r != before[0]]
    if not before and not later:
        return None
    text = f"Release when it opened: {short_release(before[0])}" if before else "Release when it opened: not known"
    if later:
        text += f"; then {', '.join(short_release(r) for r in later)}"
    return text + " (shown as context; no check runs on it)"


def cmd_incident(args):
    name = pick(args.bot)
    L = open_bot(name)
    inc = L.store._inc(L.store.conn.execute(
        "SELECT id, bot_id, status, severity, opened_at, last_signal_at, closed_at, flapping, reopen_count, "
        "signal_count, reasons, slack_messages FROM incidents WHERE bot_id = ? AND id = ?",
        (L.bot_id, args.number)).fetchone())
    if not inc:
        raise Stop(f'There is no incident #{args.number} for "{name}". See the list: shiftlens incidents')
    out(f"Incident #{inc['id']}: {name}")
    out(f"Status: {'open' if inc['status'] == 'open' else 'resolved'}, severity {SEVERITY.get(inc['severity'])} "
        f"(SEV{inc['severity']})")
    out(f"Opened: {when(inc['opened_at'])}    Last sign of trouble: {when(inc['last_signal_at'])}"
        + (f"    Resolved: {when(inc['closed_at'])}" if inc["closed_at"] else ""))
    if inc["reopen_count"]:
        out(f"It was resolved and opened again {n_of(inc['reopen_count'], 'time')}.")
    rel = release_line(L.store.conn, L.bot_id, inc)
    if rel:
        out(rel)
    out()
    out("What ShiftLens saw:")
    for r in inc["reasons"]:
        out(f"  - {r}")
    note = L.store.conn.execute("SELECT created_at, report FROM investigations WHERE bot_id = ? AND incident_id = ? "
                                "AND status = 'done' ORDER BY id DESC LIMIT 1", (L.bot_id, inc["id"])).fetchone()
    out()
    if note:
        out(f"Note (written by rules on this computer, {when(note[0])}):")
        text = local_times(plain(json.loads(note[1]).get("slack_text", "")), datetime.fromisoformat(note[0]))
        for line in text.splitlines()[1:]:
            out(f"  {line}" if line else "")
    else:
        pending = L.store.conn.execute("SELECT 1 FROM outbox WHERE incident_id = ? AND action = 'open' AND investigate = 1 "
                                       "AND text IS NULL", (inc["id"],)).fetchone()
        out("Note: " + ("not written yet (it is written about a minute after the incident opens, while your app "
                        f'runs; or run: shiftlens local run "{name}")' if pending else "none for this incident."))
    out()
    out("Messages:")
    msgs = L.store.conn.execute("""SELECT action, sent_at, sent_to, given_up_at, last_error, next_try_at, due_at
                                   FROM outbox WHERE incident_id = ? ORDER BY id""", (inc["id"],)).fetchall()
    if not msgs:
        out("  none")
    for action, sent_at, sent_to, given_up, err, next_try, due in msgs:
        label = ACTION.get(action, action)
        if sent_at:
            out(f"  {label}: sent to {SENT_TO.get(sent_to, sent_to)} {when(sent_at)}")
        elif given_up:
            out(f"  {label}: could not be sent ({err}); it was printed in your app's error output {when(given_up)}")
        elif err:
            out(f"  {label}: not sent yet, the last try did not work ({err}); next try {when(next_try)} "
                "while your app runs")
        else:
            out(f"  {label}: waiting, due {when(due)}; it goes out while your app runs, or run: "
                f'shiftlens local run "{name}"')
    if inc["status"] != "open" and not any(m[0] == "resolve" for m in msgs):
        from .engine import incidents
        if inc["slack_messages"] >= incidents.MAX_SLACK:
            # a worse reopen can use the last of the 3 messages (owner's decision, 28 Dec 2026)
            out(f"  resolved: not sent, because an incident sends at most {incidents.MAX_SLACK} messages and this one "
                f"had used them all. It was resolved {when(inc['closed_at'])}.")
    L.store.close()


def seconds(ms):
    if ms is None:
        return "-"
    return f"{ms} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def _run_mark(run):
    """What stands out in a run, in a few words."""
    marks = []
    if run["status"] != "ok":
        marks.append(run["status"].upper())
    if run["failed_steps"]:
        marks.append(f"{run['failed_steps']} failed")
    if run["max_repeat"] >= 3:
        marks.append(f"same call x{run['max_repeat']}")
    if run.get("flagged"):
        marks.append("answer flagged")
    return ", ".join(marks)


def cmd_runs(args):
    name = pick(args.bot)
    L = open_bot(name)
    try:
        runs = L.store.list_runs(L.bot_id, limit=args.last, failed_only=args.failed)
        if not runs:
            out(f'No {"failed " if args.failed else ""}agent runs for "{name}" yet. A run is recorded when your app\'s '
                "model asks for a tool (or inside shiftlens.run(...)); plain answers are listed by shiftlens local status.")
            return
        total = L.store.count_runs(L.bot_id)
        try:                                  # the agent checks' status and the counts (phase 53)
            from .engine import runwatch
            status = runwatch.status_text(runwatch.status(L.store, L.bot_id))
            counts = runwatch.observation_lines(runwatch.observations(L.store, L.bot_id))
        except ImportError:                   # without shiftlens[local]: the list alone
            status, counts = None, []
        out(f'Agent runs for "{name}" (newest first, times in this computer\'s time zone):')
        if status:
            out(status)
        out()
        for r in runs:
            mark = _run_mark(r)
            tools = ", ".join(r["tools"][:4]) + (", ..." if len(r["tools"]) > 4 else "")
            out(f"  #{r['id']:<5} {when(r['created_at']):<16} {n_of(r['steps_count'], 'step'):<9} "
                f"{n_of(r['model_calls'], 'model call'):<14} {seconds(r['duration_ms']):<8} {mark or 'ok'}")
            out(f"         {(r.get('question') or '-')[:90]}" + (f"   [{tools}]" if tools else ""))
        if not args.failed and total > len(runs):
            out(f"\n  ...and {total - len(runs)} older. Show more with --last {total}.")
        if counts and not args.failed:
            out()
            out("What the tools did:")
            for line in counts:
                out(f"  {line}")
        out()
        out(f"Details: shiftlens run {runs[0]['id']}" + (f' "{name}"' if len(bots()) > 1 else ""))
    finally:
        L.store.close()


def cmd_run_detail(args):
    name = pick(args.bot)
    L = open_bot(name)
    try:
        r = L.store.get_run(L.bot_id, args.number)
        if not r:
            raise Stop(f'There is no run #{args.number} for "{name}". See them with: shiftlens runs')
        out(f'Run #{r["id"]} for "{name}", {when(r["created_at"])}')
        out()
        out(f"Question: {r.get('question') or '-'}")
        answer = r.get("answer") or ""
        out(f"Answer:   {answer[:600] if answer else '(none)'}" + (" ..." if len(answer) > 600 else ""))
        out()
        facts = [f"status {r['status']}", n_of(r["model_calls"], "model call"), seconds(r["duration_ms"])]
        for label, key in (("prompt", "prompt_version"), ("model", "model_version"), ("tools", "tools_version")):
            if r.get(key):
                facts.append(f"{label} {r[key]}")
        out("  " + ", ".join(facts))
        checks = []
        if r.get("flagged"):
            checks.append("the answer was flagged as unusual"
                          + (f" (distance {r['distance']})" if r.get("distance") is not None else ""))
        if r.get("quality_flags"):
            checks.append("quality: " + ", ".join(r["quality_flags"]))
        out("  Answer check: " + ("; ".join(checks) if checks else "not flagged"))
        out()
        if not r["steps"]:
            out("Steps: none")
        else:
            out("Steps:")
            seen = {}
            for i, st in enumerate(r["steps"], 1):
                ok = {True: "ok", False: "FAILED", None: "unknown"}[st["ok"]]
                again = ""
                key = (st["tool"], st.get("args_hash"))
                if st.get("args_hash") and key in seen:
                    again = f"same call as step {seen[key]}"
                seen.setdefault(key, i)
                out(f"  {i:>3}. {st['tool'][:40]:<40} {ok:<8} {seconds(st['ms']):>8}  {st['status_source']:<8} {again}".rstrip())
            out()
            out("  exact: your code or the framework said so; guessed: worked out from the tool's result.")
            out("  Tool arguments and results are never recorded; \"same call\" compares a keyed hash of the arguments.")
    finally:
        L.store.close()


def cmd_init(args):
    from . import init_cmd
    try:
        return init_cmd.run(args, out=out)
    except init_cmd.Refused as e:
        raise Stop(f"{e}.")


# ---- entry point ------------------------------------------------------------------------------
def parser():
    p = argparse.ArgumentParser(prog="shiftlens", description="ShiftLens local mode: see incidents and set up "
                                "alerts for bots that run with shiftlens.auto(mode=\"local\").")
    sub = p.add_subparsers(dest="cmd")
    ini = sub.add_parser("init", help="find the AI libraries a project uses, show the lines to add, and offer to "
                         "add them (never without showing the diff and asking)")
    ini.add_argument("path", nargs="?", help="the project folder (default: this one)")
    ini.add_argument("--name", help="the bot's name (default: the folder's name)")
    ini.add_argument("--file", help="the file where the app starts, if not the one init picks")
    kind = ini.add_mutually_exclusive_group()
    kind.add_argument("--local", action="store_true", help="local mode: everything stays on this computer")
    kind.add_argument("--hosted", action="store_true", help="hosted mode (the default)")
    ini.add_argument("--print", dest="print_only", action="store_true", help="only print; ask nothing, change nothing")
    loc = sub.add_parser("local", help="set up and run local mode")
    ls = loc.add_subparsers(dest="local_cmd")
    ls.add_parser("setup", help="download the model once")
    s = ls.add_parser("status", help="what ShiftLens knows about a bot")
    s.add_argument("bot", nargs="?")
    a = ls.add_parser("alerts", help="where a bot's alerts go: slack, discord, webhook or off")
    a.add_argument("bot", nargs="?", help="the bot's name (can be left out when there is only one)")
    a.add_argument("where", nargs="?", choices=["slack", "discord", "webhook", "off"])
    a.add_argument("url", nargs="?", help="leave out to paste it hidden")
    a.add_argument("--all-bots", action="store_true", help="set the default for every local bot")
    r = ls.add_parser("run", help="check waiting answers and send waiting messages now")
    r.add_argument("bot", nargs="?")
    r.add_argument("--wait", type=int, default=90, help="seconds to wait at most (default 90)")
    d = ls.add_parser("demo", help="see an alert in about a minute, on a throwaway bot that is deleted afterwards")
    d.add_argument("--print", dest="print_only", action="store_true",
                   help="print the alert here instead of sending it to your destination")
    i = sub.add_parser("incidents", help="list a bot's incidents")
    i.add_argument("bot", nargs="?")
    i.add_argument("--last", type=int, default=20)
    one = sub.add_parser("incident", help="one incident in full")
    one.add_argument("number", type=int)
    one.add_argument("bot", nargs="?")
    rs = sub.add_parser("runs", help="list a bot's agent runs")
    rs.add_argument("bot", nargs="?")
    rs.add_argument("--last", type=int, default=20)
    rs.add_argument("--failed", action="store_true", help="only runs with a failed step or an error")
    rn = sub.add_parser("run", help="one agent run in full")
    rn.add_argument("number", type=int)
    rn.add_argument("bot", nargs="?")
    return p


def _fix_alerts_args(argv):
    """`shiftlens local alerts slack URL` (no bot name): the first word is a destination."""
    if len(argv) >= 3 and argv[:2] == ["local", "alerts"] and argv[2] in ("slack", "discord", "webhook", "off"):
        return argv[:2] + [""] + argv[2:]
    if len(argv) >= 3 and argv[:2] == ["local", "alerts"] and argv[2] == "--all-bots":
        return argv[:2] + [""] + argv[3:] + ["--all-bots"]
    return argv


def main(argv=None):
    argv = _fix_alerts_args(list(sys.argv[1:] if argv is None else argv))
    p = parser()
    args = p.parse_args(argv)
    if getattr(args, "bot", None) == "":
        args.bot = None
    commands = {("local", "setup"): cmd_setup, ("local", "status"): cmd_status, ("local", "alerts"): cmd_alerts,
                ("local", "run"): cmd_run, ("local", "demo"): cmd_demo, ("incidents", None): cmd_incidents,
                ("incident", None): cmd_incident, ("init", None): cmd_init,
                ("runs", None): cmd_runs, ("run", None): cmd_run_detail}
    fn = commands.get((args.cmd, getattr(args, "local_cmd", None)))
    if fn is None:
        p.print_help()
        return 0 if args.cmd is None else 2
    keep_library_files_inside()             # this command's process only, before the libraries load
    try:
        return fn(args) or 0
    except Stop as e:
        print(str(e), file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
