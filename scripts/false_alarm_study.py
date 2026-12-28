"""
False-alarm study (phase 31, measurement only: no production rule is changed).

For each option (a variant of one detection rule, applied inside this process only), measure:
  - false incidents on normal traffic: many "test bots" built by reshuffling each seed's 400
    normal answers (first 300 = history, next 100 = normal traffic), at about 1 and about 7 days
    of history; an incident opened at any time after the bot is ready counts as false;
  - detection on the real change scenarios of the scorecard (3 seeds x 2 history lengths):
    the answer at which the incident opened, or "not found" within 100 answers.

    python scripts/false_alarm_study.py --shuffles 20

Every answer goes through shiftlens.engine.pipeline on an in-memory SQLite store with a simulated
clock (as scripts/m10_scorecard.py). Embeddings are computed once per seed; no AI calls.
Limits: the 3 seeds are 3 generated answer sets for one bot persona (Volt); reshuffles of one set
are not independent bots, so the false-incident share is an estimate with a wide margin.
"""
import argparse
import json
import random
import statistics
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import _engine_path  # noqa: E402,F401
import embeddings  # noqa: E402
import m10_scorecard as sc  # noqa: E402
from shiftlens.engine import detector, incidents, learning, pipeline  # noqa: E402

CHANGES = ["prompt_change", "model_swap", "topic_shift", "silent_change", "double_change", "slow_drift"]


def drift_h(h):
    class C(detector.DistanceCUSUM):
        def __init__(self, mean, sd, k=0.5, h_=h):
            super().__init__(mean, sd, k=k, h=h_)
    return [(pipeline, "DistanceCUSUM", C)]


def drift_needs_flags(m):
    orig = incidents.severity_for

    def severity_for(window, alarms):
        if "drift" in alarms and window["flagged"] < m:
            alarms = set(alarms) - {"drift"}
        return orig(window, alarms)
    return [(incidents, "severity_for", severity_for)]


def drift_out_of_sample():
    """The drift alarm's "normal distance" measured on answers it has not seen: every third baseline
    answer against the other two thirds (instead of each answer against all the others, which is
    small when the same questions repeat)."""
    import numpy as np
    orig = detector.baseline_stats

    def baseline_stats(baseline_vectors, baseline_texts, baseline_latencies=None):
        out = orig(baseline_vectors, baseline_texts, baseline_latencies)
        b = detector.unit(baseline_vectors)
        idx = np.arange(len(b))
        held, rest = b[idx % 3 == 0], b[idx % 3 != 0]
        if len(rest) > detector.K and len(held) >= 5:
            d = np.array([detector.knn_distance(rest, v) for v in held])
            out["dist_mean"], out["dist_sd"] = float(d.mean()), float(d.std())
        return out
    return [(pipeline, "baseline_stats", baseline_stats)]


OPTIONS = [  # name, what it changes, patches
    ("current rules", "production today", []),
    ("drift threshold 7", "distance CUSUM decision limit h 5 -> 7", drift_h(7.0)),
    ("drift threshold 10", "distance CUSUM decision limit h 5 -> 10", drift_h(10.0)),
    ("drift needs 3 flagged", "a drift alarm opens an incident only with >= 3 flagged answers in 30 min", drift_needs_flags(3)),
    ("drift needs 5 flagged", "a drift alarm opens an incident only with >= 5 flagged answers in 30 min", drift_needs_flags(5)),
    ("learn 60 answers", "ready needs >= 60 answers (the starting anchor is bigger)", [(learning, "MIN_ROWS", 60)]),
    ("learn 100 answers", "ready needs >= 100 answers (the starting anchor is bigger)", [(learning, "MIN_ROWS", 100)]),
    ("delay 6 h", "newer answers join the baseline after 6 h instead of 24 h", [(pipeline, "ROLLING_DELAY_H", 6)]),
    ("delay 1 h", "newer answers join the baseline after 1 h instead of 24 h", [(pipeline, "ROLLING_DELAY_H", 1)]),
    ("delay 6 h + drift needs 3", "both", [(pipeline, "ROLLING_DELAY_H", 6)] + drift_needs_flags(3)),
    ("delay 6 h + drift threshold 7", "both", [(pipeline, "ROLLING_DELAY_H", 6)] + drift_h(7.0)),
    ("delay 6 h + drift threshold 10", "both", [(pipeline, "ROLLING_DELAY_H", 6)] + drift_h(10.0)),
    ("drift calibrated on unseen answers", "drift's normal distance: every 3rd baseline answer vs the rest", drift_out_of_sample()),
    ("unseen calibration + delay 6 h", "both", [(pipeline, "ROLLING_DELAY_H", 6)] + drift_out_of_sample()),
]


def normal_run(bot_rows, prompt_vec):
    """One test bot: history then normal traffic. Returns (false incidents after ready, normal answers
    after ready, reasons)."""
    bot = sc.Bot(bot_rows[0]["ts"], prompt_vec)
    opened, after_ready, reasons = 0, 0, []
    for r in bot_rows:
        out = bot.feed(r)
        if out["level"] == "ready":
            after_ready += 1
        if "open" in out["incident_msgs"]:
            opened += 1
            reasons.append("; ".join(out["incident"]["reasons"]))
    bot.close()
    return opened, after_ready, reasons


def change_run(base, inc, prompt_vec):
    bot = sc.Bot(base[0]["ts"], prompt_vec)
    for r in base:
        bot.feed(r)
    at = None
    for i, r in enumerate(inc):
        out = bot.feed(r)
        if at is None and "open" in out["incident_msgs"]:
            at = i + 1
    bot.close()
    return at


def shuffled_bots(pools, emb, n, step_min, seed):
    rnd = random.Random(seed)
    normal = [(r["prompt"], r["response"], v) for r, v in zip(pools["normal"], emb["normal"])]
    bots = []
    for k in range(n):
        order = normal[:] if k == 0 else rnd.sample(normal, len(normal))
        hist = sc.rows_for([(p, a) for p, a, _ in order[:300]], "v1", "gpt-oss-20b", sc.T0, step_min, "b", [v for *_, v in order[:300]])
        t1 = hist[-1]["ts"] + sc.timedelta(minutes=60)
        traffic = sc.rows_for([(p, a) for p, a, _ in order[300:]], "v1", "gpt-oss-20b", t1, 1, "i", [v for *_, v in order[300:]])
        bots.append(hist + traffic)
    return bots


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shuffles", type=int, default=20, help="test bots per seed and history length (1 = the scorecard order only)")
    ap.add_argument("--seeds", default="1,2,3")
    ap.add_argument("--options", default="", help="comma-separated option names (default: all)")
    ap.add_argument("--out", default=str(ROOT / "docs" / "false_alarm_study.json"))
    a = ap.parse_args()
    seeds = [int(s) for s in a.seeds.split(",")]
    wanted = [o for o in OPTIONS if not a.options or o[0] in a.options.split(",")]
    data = {}
    for seed in seeds:
        pools = sc.load(seed)
        emb = {p: embeddings.embed([r["response"] for r in rows]) for p, rows in pools.items()}
        prompts = sorted({r["prompt"] for rows in pools.values() for r in rows})
        data[seed] = (pools, emb, dict(zip(prompts, embeddings.embed(prompts))))
    results = []
    for name, what, patches in wanted:
        t0 = time.monotonic()
        with ExitStack() as stack:
            for obj, attr, value in patches:
                stack.enter_context(mock.patch.object(obj, attr, value))
            row = {"option": name, "what": what, "normal": {}, "changes": {}}
            for h in (1, 7):
                bots_false, opened_total, answers_total, reasons = 0, 0, 0, {}
                for seed in seeds:
                    pools, emb, pv = data[seed]
                    for bot_rows in shuffled_bots(pools, emb, a.shuffles, sc.HISTORY[h][1], 1000 * seed + h):
                        opened, after_ready, why = normal_run(bot_rows, pv)
                        bots_false += opened > 0
                        opened_total += opened
                        answers_total += after_ready
                        for w in why:
                            reasons[w] = reasons.get(w, 0) + 1
                row["normal"][h] = {"bots": a.shuffles * len(seeds), "bots_with_false_incident": bots_false,
                                    "false_incidents": opened_total, "answers_after_ready": answers_total,
                                    "reasons": reasons}
                for scen in CHANGES:
                    ats = []
                    for seed in seeds:
                        pools, emb, pv = data[seed]
                        base, inc = sc.build(scen, pools, emb, sc.HISTORY[h][1])
                        ats.append(change_run(base, inc, pv))
                    row["changes"].setdefault(scen, {})[h] = ats
        results.append(row)
        n1, n7 = row["normal"][1], row["normal"][7]
        print(f"{name:26s} false: 1d {n1['bots_with_false_incident']}/{n1['bots']} bots ({n1['false_incidents']} incidents), "
              f"7d {n7['bots_with_false_incident']}/{n7['bots']} ({n7['false_incidents']}) | "
              + " ".join(f"{s}:{row['changes'][s][1]}/{row['changes'][s][7]}" for s in CHANGES)
              + f" [{time.monotonic() - t0:.0f} s]", flush=True)
    Path(a.out).write_text(json.dumps({"shuffles": a.shuffles, "seeds": seeds, "results": results}, indent=1), encoding="utf-8")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    sys.exit(main())
