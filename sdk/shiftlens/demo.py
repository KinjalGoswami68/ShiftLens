"""
`shiftlens local demo`: see local mode work in about a minute, on a throwaway bot.

What it does, all on this computer:
  1. creates the bot "ShiftLens demo (throwaway)" in its own file;
  2. sends it 40 made-up normal support answers (prompt_version "v1") and then 20 in a very different,
     salesy style (prompt_version "v2"), through the same code a real bot uses;
  3. sends the incident message, with its note, to the destination set with `shiftlens local alerts`
     (or prints it here), marked as a demo;
  4. deletes the throwaway bot's file, also after an error or Ctrl+C.

The learning wait: a real bot alerts only after it has seen answers in at least 2 different clock
hours (shiftlens.engine.learning), so 60 answers sent in one minute would only teach it. The demo
does not change that rule. It gives its made-up answers times spread over the last two hours (a
simulated clock that ends now), so the rule is already met, and it moves that clock past the 60 s
an 'opened' message waits for its note instead of waiting. Nothing else is simulated.
"""
import itertools
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

NAME = "ShiftLens demo (throwaway)"
DEMO_LINE = ("_Demo from `shiftlens local demo`: a throwaway bot with made-up answers. Nothing to do; "
             "the bot is deleted right after this message._")

ITEMS = ["kettle", "toaster", "desk lamp", "air purifier", "blender", "space heater", "rice cooker",
         "electric fan", "coffee grinder", "hand mixer"]
NORMAL = [  # (question, answer); {item} is filled in
    ("How long is the warranty on the {item}?",
     "The {item} has a 2-year warranty from the delivery date. Keep your order number; we need it for a claim."),
    ("My {item} stopped working. What should I do?",
     "Sorry about that. Unplug the {item} for a minute and try another socket. If it still does not start, "
     "reply with your order number and we will arrange a repair or a replacement."),
    ("Can I return the {item} if I don't like it?",
     "Yes. You can return the {item} within 30 days if it is unused and in its box. Start the return from "
     "Orders in your account and we will email a free return label."),
    ("When will my {item} arrive?",
     "Most orders arrive in 3 to 5 working days. You can follow your {item} with the tracking link in your "
     "shipping email."),
]
CHANGED = [  # v2: the same questions, a very different style
    "GREAT question!!! Our {item} is one of our BEST SELLERS this season and customers LOVE it! "
    "Use code NIMBUS20 today for 20% off your next order, and why not add our Premium Care Plan "
    "for just $9.99 a month? It covers everything! Upgrade now before the sale ends at midnight!!!",
    "Amazing news!!! Instead of worrying about your {item}, check out our brand-new 2027 model with "
    "smart features, voice control and FREE gift wrapping! Order in the next 24 hours with code "
    "NIMBUS20 and save BIG. Thousands of happy customers can't be wrong!!!",
]
N_NORMAL, N_CHANGED = 40, 20
NORMAL_EVERY = timedelta(minutes=3)      # 40 answers over 2 hours: at least 2 different clock hours
CHANGED_EVERY = timedelta(seconds=30)    # then 20 changed answers over 10 minutes


class Refused(Exception):
    """The demo cannot run; str(e) says what to do."""


def answers():
    """[(prompt, response, prompt_version)]: 40 normal, then 20 changed."""
    pairs = [(q.format(item=i), a.format(item=i)) for i in ITEMS for q, a in NORMAL]
    out = [(q, a, "v1") for q, a in itertools.islice(itertools.cycle(pairs), N_NORMAL)]
    for n, (q, _) in enumerate(itertools.islice(itertools.cycle(pairs), N_CHANGED)):
        out.append((q, CHANGED[n % len(CHANGED)].format(item=ITEMS[n % len(ITEMS)]), "v2"))
    return out


def timeline(end):
    """The simulated time of each answer, ending shortly before `end` (now)."""
    last_changed = end - timedelta(minutes=2)
    first_changed = last_changed - CHANGED_EVERY * (N_CHANGED - 1)
    first_normal = first_changed - timedelta(minutes=3) - NORMAL_EVERY * (N_NORMAL - 1)
    return ([first_normal + NORMAL_EVERY * i for i in range(N_NORMAL)]
            + [first_changed + CHANGED_EVERY * i for i in range(N_CHANGED)])


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _file_bot_name(path):
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = c.execute("SELECT name FROM bots ORDER BY id LIMIT 1").fetchone()
        finally:
            c.close()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def delete_files(path):
    """The bot's file and SQLite's side files. True when they are all gone."""
    names = [str(path) + s for s in ("", "-wal", "-shm", "-journal")]
    for _ in range(20):                     # Windows can hold a just-closed file for a moment
        left = []
        for n in names:
            try:
                os.remove(n)
            except FileNotFoundError:
                pass
            except OSError:
                left.append(n)
        if not left:
            return True
        time.sleep(0.25)
    return False


def run(out=print, embed=None, print_only=False, now=None):
    """Run the demo. Returns 0, or 1 when the alert could not be sent (it is printed instead).
    `embed`: texts -> vectors (default: the offline model). Raises Refused when it cannot start."""
    from . import cli, local as _local, local_alerts
    path = _local.db_path(NAME)
    if path.exists():
        found = _file_bot_name(path)
        if found not in (NAME, None):
            raise Refused(f'{path} belongs to your bot "{found}", so the demo will not use or delete it. '
                          "Rename that bot, or move its file, to run the demo.")
        delete_files(path)                  # left by a demo that was stopped hard; nothing of yours
    dest = None if print_only else local_alerts.destination(_local.slug(NAME))
    where = (f"{local_alerts.NAMES[dest['destination']].replace('The webhook', 'your webhook')} "
             f"(address ending ...{dest['url'][-4:]})") if dest else "this window"

    if embed is None:
        from .engine import embed_local
        embed = embed_local.Embedder()
        out("Loading the model...")
        embed._load()                       # ModelMissing -> the caller says: run shiftlens local setup

    sent_log = []

    def send(text, event):
        text = DEMO_LINE + "\n" + text
        if dest is None:
            out()
            for line in cli.local_times(cli.plain(text), clock()).splitlines():
                out(f"  | {line}")
            out()
            sent_log.append(("printed", "ok"))
            return True, "ok", "stderr"
        ok, reason = local_alerts.send(dest, text, dict(event or {}, demo=True))
        sent_log.append((dest["destination"], reason))
        return ok, reason, dest["destination"]

    items = answers()
    times = timeline(now or datetime.now(timezone.utc))
    clock = Clock(times[0])
    L = None
    try:
        L = _local.Local(NAME, embed=embed, clock=clock, log=lambda *a: None, send=send)
        L.try_lock()
        out(f'Sending {N_NORMAL} normal answers (prompt_version "v1"), with times spread over the last two hours...')
        incident, ready = None, False
        for i, ((prompt, response, version), t) in enumerate(zip(items, times)):
            if i == N_NORMAL:
                out(f'Sending {N_CHANGED} answers in a very different, salesy style (prompt_version "v2")...')
            clock.t = t
            L.put({"prompt": prompt, "response": response, "prompt_version": version,
                   "request_id": f"demo-{version}-{i}"})
            L.process_pending()
            if not ready and L.store.get_learning(L.bot_id)["state"] == "ready":
                ready = True        # learning is checked every few answers, so this can come a little later
                out(f"  ShiftLens now knows what normal looks like for this bot (checked at answer {i + 1}).")
            if incident is None:
                opened = L.store.open_incidents(L.bot_id)
                if opened:
                    incident = opened[0]
                    after = (f"after {i - N_NORMAL + 1} of them" if i >= N_NORMAL
                             else "during the normal answers")
                    out(f"  Incident #{incident['id']} opened {after}: {(incident['reasons'] or ['-'])[0]}")
        if incident is None:
            raise Refused("The demo did not open an incident, which it should. Please report this; "
                          "your own bots are not affected.")
        clock.t = times[-1] + timedelta(seconds=_local.INVESTIGATION_SETTLE_S + 1)
        out(f"Writing the investigation note and sending the alert to {where}...")
        L.deliver()
        L.release()
    finally:
        if L is not None:
            for conn in (L.store.conn, L.writer):
                try:
                    conn.close()
                except Exception:
                    pass
            try:
                from .engine import pipeline
                pipeline.forget(L.bot_id, L.store)
            except Exception:
                pass
        gone = delete_files(path)
        out("Deleted the throwaway bot and its file." if gone else
            f"Could not delete {path}; delete it yourself (it holds only the demo's made-up answers).")

    if not sent_log:
        out("The alert was not sent. Please report this; your own bots are not affected.")
        return 1
    where_to, reason = sent_log[-1]
    if where_to != "printed" and reason != "ok":
        out(f"The alert could not be sent to {where} ({reason}). Check it with: shiftlens local alerts --all-bots")
        return 1
    if where_to != "printed":
        out(f"Sent: look in {where.split(' (')[0]} for the message that starts with \"Demo from shiftlens local demo\".")
    return 0
