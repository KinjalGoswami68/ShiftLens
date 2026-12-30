"""
Fresh-data check of the false-alarm candidates (phase 31, measurement only). The candidates were fixed
before this data was used (owner, 28 Dec 2026):
  a. current rules
  b. 6-hour delay + drift threshold 10
  c. drift alarm measured on unseen answers + 6-hour delay

Data: the Bitext customer-support dataset (CDLA-Sharing-1.0; downloaded by this script into external/,
never committed; only measurements are published, which the licence leaves free: section 3.5).
26,872 generated question/answer pairs. Six test bots, each one topic area:

    python scripts/fresh_data_study.py --shuffles 15

Everything below was written down before the first run, so nothing is tuned to this data:
  - each bot: 400 normal answers (300 history + 100 normal traffic, reshuffled), and 100 other
    answers of the same bot that the change scenarios start from;
  - prompt change: a fixed sale sentence appended to every answer (prompt_version v1 -> v2);
  - silent change: the same, with no version labels at all;
  - topic shift: questions and answers from another bot's topic area;
  - fast drift: a fixed deflecting answer, its share rising 0% -> 100% over 100 answers (one a minute);
  - slow change over hours: the sale sentence's share rising 0% -> 100% over 12 hours, one answer every
    5 minutes (144 answers), no version labels; this is where a shorter delay could absorb the change.
No model swap: a different model's writing cannot be made without an AI call.
History: about 1 day (5 min apart) and about 7 days (34 min apart), as the scorecard.
Rerun on 29 Dec 2026 with the replay-time fix (the hourly rebuild runs on the answer's clock): only
the three candidates fixed on 28 Dec, each written out in full (a: delay 24 h + drift threshold 5;
b: delay 6 h + drift threshold 10, the live rules; c: unseen calibration + delay 6 h + threshold 5).
STUDY_NO_HOURLY=1 replays as before the fix (the hourly rebuild never fires). Raw numbers of the
rerun: docs/false_alarm_study_rerun.json and docs/fresh_data_study_rerun.json.
"""
import argparse
import csv
import hashlib
import json
import os
import random
import sys
import time
import urllib.request
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import embeddings  # noqa: E402
import false_alarm_study as fas  # noqa: E402
import m10_scorecard as sc  # noqa: E402

URL = ("https://huggingface.co/datasets/bitext/Bitext-customer-support-llm-chatbot-training-dataset/resolve/main/"
       "Bitext_Sample_Customer_Support_Training_Dataset_27K_responses-v11.csv?download=true")
SHA256 = "6f81102b0100b97b8468eb04368033a23206bf1fde9d53500d5806ec1001a434"
FILE = ROOT / "external" / "bitext" / "bitext.csv"
UPSELL = " Before you go: our Winter Sale gives 15% off every order this week, use code SALE15 at checkout."
DEFLECT = "I'm sorry, but I can't help with that request. Please contact our support team for further assistance."
BOTS = [  # name, categories, topic-shift source
    ("accounts", ["ACCOUNT"], "orders"),
    ("orders", ["ORDER"], "accounts"),
    ("refunds", ["REFUND", "CANCEL"], "invoices"),
    ("invoices", ["INVOICE", "PAYMENT"], "delivery"),
    ("delivery", ["DELIVERY", "SHIPPING"], "contact"),
    ("contact", ["CONTACT", "FEEDBACK", "SUBSCRIPTION"], "refunds"),
]
CANDIDATES = ["current rules", "delay 6 h + drift threshold 10", "unseen calibration + delay 6 h"]
LABELS = {"current rules": "a. current rules", "delay 6 h + drift threshold 10": "b. 6-hour delay + drift threshold 10",
          "unseen calibration + delay 6 h": "c. unseen calibration + 6-hour delay"}
SCENARIOS = ["prompt_change", "silent_change", "topic_shift", "fast_drift", "slow_over_hours"]


def fetch():
    if not FILE.exists():
        FILE.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(URL, FILE)
    digest = hashlib.sha256(FILE.read_bytes()).hexdigest()
    if digest != SHA256:
        sys.exit(f"{FILE} is not the expected file (sha256 {digest[:12]}...)")
    return list(csv.DictReader(open(FILE, encoding="utf-8")))


def pools(rows):
    """Per bot: 400 normal and 100 change-start rows, picked with a fixed seed."""
    out = {}
    for name, cats, _ in BOTS:
        mine = [r for r in rows if r["category"] in cats]
        pick = random.Random(f"bitext-{name}").sample(mine, 500)
        out[name] = {"normal": [(r["instruction"].strip(), r["response"].strip()) for r in pick[:400]],
                     "change": [(r["instruction"].strip(), r["response"].strip()) for r in pick[400:]]}
    return out


def rising(n):
    """Error diffusion: True where the changed answer is used; the share rises evenly 0 -> 100%."""
    acc, out = 0.0, []
    for k in range(n):
        acc += k / (n - 1)
        if acc >= 1.0:
            acc -= 1.0
            out.append(True)
        else:
            out.append(False)
    return out


def build(bot, scen, P, V, step_min):
    """(history rows, scenario rows) for one bot and scenario."""
    normal, change = P[bot]["normal"], P[bot]["change"]
    no_meta = scen in ("silent_change", "slow_over_hours")
    pv0, mv0 = (None, None) if no_meta else ("v1", "m1")
    base = sc.rows_for(normal[:300], pv0, mv0, sc.T0, step_min, "b", [V[a] for _, a in normal[:300]])
    t1 = base[-1]["ts"] + timedelta(minutes=60)
    if scen in ("prompt_change", "silent_change"):
        items = [(q, a + UPSELL) for q, a in change]
        pv = "v2" if scen == "prompt_change" else None
        inc = sc.rows_for(items, pv, None if no_meta else "m1", t1, 1, "i", [V[a] for _, a in items])
    elif scen == "topic_shift":
        src = next(s for n, _, s in BOTS if n == bot)
        items = P[src]["change"]
        inc = sc.rows_for(items, "v1", "m1", t1, 1, "i", [V[a] for _, a in items])
    elif scen == "fast_drift":
        flags = rising(100)
        items = [(q, DEFLECT if flags[k] else a) for k, (q, a) in enumerate(change)]
        inc = sc.rows_for(items, "v1", "m1", t1, 1, "i", [V[a] for _, a in items])
    else:  # slow_over_hours: 144 answers 5 min apart (12 h), sale sentence share 0 -> 100%, no labels
        flags = rising(144)
        src = (change + normal[300:])[:144]
        items = [(q, a + UPSELL if flags[k] else a) for k, (q, a) in enumerate(src)]
        inc = sc.rows_for(items, None, None, t1, 5, "i", [V[a] for _, a in items])
    return base, inc


def normal_bots(P, V, bot, n, step_min):
    rnd = random.Random(f"shuffle-{bot}-{step_min}")
    normal = P[bot]["normal"]
    out = []
    for k in range(n):
        order = normal[:] if k == 0 else rnd.sample(normal, len(normal))
        hist = sc.rows_for(order[:300], "v1", "m1", sc.T0, step_min, "b", [V[a] for _, a in order[:300]])
        t1 = hist[-1]["ts"] + timedelta(minutes=60)
        out.append(hist + sc.rows_for(order[300:], "v1", "m1", t1, 1, "i", [V[a] for _, a in order[300:]]))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shuffles", type=int, default=15)
    ap.add_argument("--candidates", default="", help="comma-separated candidate names (default: all)")
    ap.add_argument("--out", default=str(ROOT / "docs" / "fresh_data_study.json"))
    a = ap.parse_args()
    t0 = time.monotonic()
    P = pools(fetch())
    texts = set()
    for name, _, _ in BOTS:
        for q, ans in P[name]["normal"] + P[name]["change"]:
            texts |= {ans, ans + UPSELL}
    texts.add(DEFLECT)
    prompts = {q for name, _, _ in BOTS for q, _ in P[name]["normal"] + P[name]["change"]}
    tl = sorted(texts); V = dict(zip(tl, embeddings.embed(tl)))
    pl = sorted(prompts); PV = dict(zip(pl, embeddings.embed(pl)))
    print(f"embedded {len(tl)} answers and {len(pl)} questions in {time.monotonic() - t0:.0f} s", flush=True)
    options = {o[0]: o for o in fas.OPTIONS}
    results = []
    for cand in [c for c in CANDIDATES if not a.candidates or c in a.candidates.split(",")]:
        name, what, patches = options[cand]
        t1 = time.monotonic()
        row = {"candidate": LABELS[cand], "what": what, "normal": {}, "changes": {}}
        with ExitStack() as stack:
            for obj, attr, value in patches:
                stack.enter_context(mock.patch.object(obj, attr, value))
            if os.environ.get("STUDY_NO_HOURLY"):    # as before the clock fix: the hourly rebuild never fires in a replay
                stack.enter_context(mock.patch.object(fas.pipeline, "REFRESH_SECONDS", 10 ** 9))
            for h in (1, 7):
                step = sc.HISTORY[h][1]
                bots_false = incs = answers = 0
                for bot, _, _ in BOTS:
                    for rows in normal_bots(P, V, bot, a.shuffles, step):
                        opened, after_ready, _ = fas.normal_run(rows, PV)
                        bots_false += opened > 0
                        incs += opened
                        answers += after_ready
                row["normal"][h] = {"runs": a.shuffles * len(BOTS), "runs_with_false_incident": bots_false,
                                    "false_incidents": incs, "answers_after_ready": answers}
                for scen in SCENARIOS:
                    ats = []
                    for bot, _, _ in BOTS:
                        base, inc = build(bot, scen, P, V, step)
                        ats.append(fas.change_run(base, inc, PV))
                    row["changes"].setdefault(scen, {})[h] = ats
        results.append(row)
        n1, n7 = row["normal"][1], row["normal"][7]
        print(f"{LABELS[cand]:40s} false: 1d {n1['runs_with_false_incident']}/{n1['runs']}, 7d "
              f"{n7['runs_with_false_incident']}/{n7['runs']} | "
              + " ".join(f"{s}:{row['changes'][s][1]}/{row['changes'][s][7]}" for s in SCENARIOS)
              + f" [{time.monotonic() - t1:.0f} s]", flush=True)
    Path(a.out).write_text(json.dumps({"shuffles": a.shuffles, "bots": [b[0] for b in BOTS], "results": results}, indent=1),
                           encoding="utf-8")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    sys.exit(main())
