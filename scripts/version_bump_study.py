"""Version-bump study (31 Dec 2026, measurement only: no production rule is changed).
Does a version label that changes while the answers stay the same open false incidents? This is a
harmless prompt_version bump today, and what an automatic per-deploy 'release' label would do.
A release label that changes on every deploy, with answers that do not change, is a harmless bump
repeated. 'release' does not exist yet; it would use the same version check as prompt_version, so
the label is put in prompt_version here. Live rules (engine defaults), production pipeline on
in-memory SQLite with a simulated clock, the test bots of the two false-alarm studies:
  Volt: 3 seeds x N reshuffles (scripts/false_alarm_study.py); Bitext: 6 bots x M reshuffles
  (scripts/fresh_data_study.py), each 300 history + 100 normal-traffic answers, 1 and 7 days of history.
Variants: none | bump (one new label at the start of normal traffic) | every25 | every10 (a new
label every 25 / 10 answers through the whole stream).
    python scripts/version_bump_study.py          # the 31 Dec run: --volt 10 --bitext 5, 120 test bots
Raw numbers of that run: docs/version_bump_study.json. Results: docs/SCORECARD.md, "Harmless version bumps".
The Bitext data is downloaded into external/ (never committed), as in fresh_data_study.py.
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import _engine_path  # noqa: E402,F401
import embeddings  # noqa: E402
import false_alarm_study as fas  # noqa: E402
import fresh_data_study as fds  # noqa: E402
import m10_scorecard as sc  # noqa: E402

VARIANTS = ("none", "bump", "every25", "every10")


def relabel(rows, variant):
    out = []
    for i, r in enumerate(rows):
        r = dict(r)
        if variant == "bump" and r["id"].startswith("i"):
            r["prompt_version"] = "v1.1"
        elif variant == "every25":
            r["prompt_version"] = f"r{i // 25}"
        elif variant == "every10":
            r["prompt_version"] = f"r{i // 10}"
        out.append(r)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--volt", type=int, default=10)
    ap.add_argument("--bitext", type=int, default=5)
    a = ap.parse_args()
    t0 = time.monotonic()
    sets = []                                    # (data set, history days, bot rows, prompt vectors)
    for seed in (1, 2, 3):
        pools = sc.load(seed)
        emb = {"normal": embeddings.embed([r["response"] for r in pools["normal"]])}
        pv = dict(zip(sorted({r["prompt"] for r in pools["normal"]}),
                      embeddings.embed(sorted({r["prompt"] for r in pools["normal"]}))))
        for h in (1, 7):
            for rows in fas.shuffled_bots(pools, emb, a.volt, sc.HISTORY[h][1], 1000 * seed + h):
                sets.append(("volt", h, rows, pv))
    if a.bitext:
        P = fds.pools(fds.fetch())
        texts = sorted({ans for name, _, _ in fds.BOTS for _, ans in P[name]["normal"]})
        V = dict(zip(texts, embeddings.embed(texts)))
        qs = sorted({q for name, _, _ in fds.BOTS for q, _ in P[name]["normal"]})
        PV = dict(zip(qs, embeddings.embed(qs)))
        for name, _, _ in fds.BOTS:
            for h in (1, 7):
                for rows in fds.normal_bots(P, V, name, a.bitext, sc.HISTORY[h][1]):
                    sets.append(("bitext", h, rows, PV))
    print(f"{len(sets)} test bots ready in {time.monotonic() - t0:.0f} s", flush=True)
    res = {}
    for variant in VARIANTS:
        t1 = time.monotonic()
        for ds, h, rows, pv in sets:
            opened, after_ready, why = fas.normal_run(relabel(rows, variant), pv)
            k = res.setdefault(variant, {}).setdefault(f"{ds} {h}d", {"bots": 0, "bots_false": 0, "incidents": 0,
                                                                      "answers_after_ready": 0, "reasons": {}})
            k["bots"] += 1
            k["bots_false"] += opened > 0
            k["incidents"] += opened
            k["answers_after_ready"] += after_ready
            for w in why:
                k["reasons"][w] = k["reasons"].get(w, 0) + 1
        line = "  ".join(f"{g}: {v['bots_false']}/{v['bots']} bots ({v['incidents']} inc)" for g, v in res[variant].items())
        print(f"{variant:8s} {line}  [{time.monotonic() - t1:.0f} s]", flush=True)
    out = ROOT / "docs" / "version_bump_study.json"
    out.write_text(json.dumps({"volt_shuffles": a.volt, "bitext_shuffles": a.bitext, "results": res}, indent=1), encoding="utf-8")
    print("wrote", out)


if __name__ == "__main__":
    main()
