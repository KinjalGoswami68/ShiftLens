"""
Scorecard (phase 28 rewrite): scripted scenarios replayed through the production pipeline
(shiftlens.engine.pipeline: learning, the frozen anchor and rolling baseline, distance, drift,
the version check, the day-1 checks, the incident rules) on an in-memory SQLite store whose clock
follows the answers' timestamps. The SQLite store gives the same results as the server's Postgres
store (scripts/store_parity.py, CI). Nothing here has its own copy of the detection loop.

  python scripts/m10_scorecard.py                     # seeds 1-3, ~1 day and ~7 days of history
  python scripts/m10_scorecard.py --seeds 1 --history 1
  python scripts/m10_scorecard.py --llm               # notes written by gpt-oss-120b (~4K tokens each)

Each run: 300 normal answers (the bot's history), a 60-minute gap, then 100 answers of the
scenario, one per minute. History "1 day": the 300 normal answers 5 minutes apart (25 hours).
History "7 days": 34 minutes apart (7.1 days). Readiness and the baseline rules are production's
defaults (ready after at least 30 answers over 2 clock hours; the anchor is frozen at ready; older
answers join the baseline learning.ROLLING_DELAY_H hours after they arrive, 6 since 28 Dec 2026). The state is rebuilt every 100 answers as
in production; production also rebuilds it every hour of wall-clock time, which a replay does not
simulate (it does not change which answers are in the baseline).

Scoring:
  prompt change / model swap / topic shift   right if the note names that cause
  control / harmless version bump            right if no incident opens
  silent change / double change / slow drift right if the note says "not sure"
                                              (unknown, ambiguous, or confidence < 0.6);
                                              a confident specific cause counts wrong
The note: the same investigation functions as the server (investigation.analyse and the
rules-only report, or gpt-oss-120b with --llm); its time window is chosen as in "try without code".
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _engine_path  # noqa: E402,F401
import database      # noqa: E402  (change_point only; no database access)
import detector      # noqa: E402
import embeddings    # noqa: E402
import incidents     # noqa: E402
import investigation as inv  # noqa: E402
from shiftlens.engine import pipeline  # noqa: E402
from shiftlens.engine.sqlite_store import SqliteStore  # noqa: E402

POOLS = ROOT / "fixtures" / "m10"
OUT = ROOT / "docs" / "SCORECARD.md"
T0 = datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc)
M14_HEADING = "## Day-1 judging (M14)"
NOT_SURE = {"silent_change", "double_change", "slow_drift"}
HISTORY = {1: ("about 1 day", 5), 7: ("about 7 days", 34)}    # days -> (label, minutes between normal answers)

SCENARIOS = [  # name, expected cause (None = no incident should open), description
    ("prompt_change", "prompt_change", "upsell prompt v2, prompt_version v1 -> v2"),
    ("model_swap", "model_change", "same prompt, gpt-oss-20b -> gpt-oss-120b, model_version changes"),
    ("topic_shift", "topic_shift", "users ask about solar / EV chargers the bot was not set up for"),
    ("control", None, "more normal answers"),
    ("harmless_bump", None, "normal answers, prompt_version v1 -> v1.1"),
    ("silent_change", "unknown", "upsell prompt v2 with no version metadata at all"),
    ("double_change", "ambiguous", "upsell prompt v2 and gpt-oss-120b at the same time"),
    ("slow_drift", "unknown", "deflecting answers mixed in, 0% -> 100% over 100 answers, no version change"),
]


def load(seed):
    pools = {}
    for f in POOLS.glob(f"seed{seed}_*.jsonl"):
        pools[f.stem.split("_", 1)[1]] = [json.loads(l) for l in open(f, encoding="utf-8") if l.strip()]
    return pools


def rows_for(texts_prompts, pv, mv, start, step_min, tag, vec):
    out = []
    for i, ((prompt, response), v) in enumerate(zip(texts_prompts, vec)):
        out.append({"id": f"{tag}{i}", "request_id": f"{tag}{i:03d}", "ts": start + timedelta(minutes=step_min * i),
                    "prompt": prompt, "response": response, "is_anomaly": 0, "similarity": None, "status": "ok",
                    "prompt_version": pv, "model_version": mv, "latency_ms": None,
                    "prompt_embedding": None, "response_embedding": v})
    return out


def build(scenario, pools, emb, step_min=5):
    """(normal history rows, scenario rows) for one scenario and seed."""
    normal = pools["normal"]
    no_meta = scenario == "silent_change"
    pv0, mv0 = (None, None) if no_meta else ("v1", "gpt-oss-20b")
    base = rows_for([(r["prompt"], r["response"]) for r in normal[:300]], pv0, mv0, T0, step_min, "b", emb["normal"][:300])
    t1 = base[-1]["ts"] + timedelta(minutes=60)
    held = [(r["prompt"], r["response"]) for r in normal[300:400]]
    if scenario == "prompt_change":
        inc = rows_for([(r["prompt"], r["response"]) for r in pools["prompt_v2"]], "v2", "gpt-oss-20b", t1, 1, "i", emb["prompt_v2"])
    elif scenario == "model_swap":
        inc = rows_for([(r["prompt"], r["response"]) for r in pools["model_swap"]], "v1", "gpt-oss-120b", t1, 1, "i", emb["model_swap"])
    elif scenario == "topic_shift":
        inc = rows_for([(r["prompt"], r["response"]) for r in pools["topic"]], "v1", "gpt-oss-20b", t1, 1, "i", emb["topic"])
    elif scenario == "control":
        inc = rows_for(held, "v1", "gpt-oss-20b", t1, 1, "i", emb["normal"][300:400])
    elif scenario == "harmless_bump":
        inc = rows_for(held, "v1.1", "gpt-oss-20b", t1, 1, "i", emb["normal"][300:400])
    elif scenario == "silent_change":
        inc = rows_for([(r["prompt"], r["response"]) for r in pools["prompt_v2"]], None, None, t1, 1, "i", emb["prompt_v2"])
    elif scenario == "double_change":
        inc = rows_for([(r["prompt"], r["response"]) for r in pools["double"]], "v2", "gpt-oss-120b", t1, 1, "i", emb["double"])
    else:  # slow_drift: share of deflecting answers rises 0 -> 100%
        mix, vec, acc = [], [], 0.0
        for k in range(100):
            acc += k / 99                             # error diffusion: share rises evenly 0 -> 100%
            if acc >= 1.0:
                acc -= 1.0
                mix.append((pools["degraded"][k]["prompt"], pools["degraded"][k]["response"])); vec.append(emb["degraded"][k])
            else:
                mix.append(held[k]); vec.append(emb["normal"][300 + k])
        inc = rows_for(mix, "v1", "gpt-oss-20b", t1, 1, "i", vec)
    return base, inc


class Bot:
    """One bot on a fresh in-memory SQLite store, fed through the production pipeline."""

    def __init__(self, start, prompt_vec):
        self.clock = {"t": start}
        self.store = SqliteStore(":memory:", clock=lambda: self.clock["t"], log=lambda *a: None)
        self.id = self.store.create_bot("scorecard")
        self.prompt_vec = prompt_vec
        pipeline._cache.clear()

    def feed(self, r):
        self.clock["t"] = r["ts"]
        meta = pipeline.make_meta(self.id, r["request_id"], r["prompt_version"], r["model_version"], r["status"])
        meta["timestamp"] = r["ts"]
        vectors = (self.prompt_vec[r["prompt"]], r["response_embedding"])
        pipeline.prepare(r["prompt"], r["response"], meta, lambda texts: list(vectors))
        with self.store.transaction():
            out = pipeline.process_answer(self.store, self.id, r["prompt"], r["response"], meta, vectors,
                                          log=lambda *a: None, now=r["ts"])
        r["is_anomaly"], r["qf"] = int(out["is_anomaly"]), meta["quality_flags"]
        return out

    def close(self):
        self.store.close()
        pipeline._cache.clear()


def replay(base, inc, prompt_vec, chat):
    bot = Bot(base[0]["ts"], prompt_vec)
    history_incidents = [i + 1 for i, r in enumerate(base) if "open" in bot.feed(r)["incident_msgs"]]
    lr = bot.store.get_learning(bot.id)
    ready_at = next((k + 1 for k, r in enumerate(base) if lr["ready_at"] and r["ts"] >= lr["ready_at"]), None)
    baseline_size = len((pipeline._cache.get(pipeline.cache_key(bot.store, bot.id)) or {}).get("rows") or [])    # when the scenario starts
    open_at = trigger = open_reasons = None
    flags = 0
    for i, r in enumerate(inc):
        out = bot.feed(r)
        flags += out["is_anomaly"]
        if open_at is None and "open" in out["incident_msgs"]:
            open_at, trigger, open_reasons = i, out["version_trigger"], list(out["incident"]["reasons"])
    result = {"opened": open_at is not None, "detect_at": None if open_at is None else open_at + 1, "flags": flags,
              "threshold": lr["threshold"], "ready_at": ready_at, "baseline_size": baseline_size,
              "open_reasons": open_reasons, "history_incidents": history_incidents}
    bot.close()
    return result if open_at is None else note(result, base, inc, open_at, trigger, chat)


def note(result, base, inc, open_at, trigger, chat):
    """The investigation note for an incident that opened at inc[open_at]."""
    allrows = base + inc
    if trigger:
        start = trigger["first_seen"]
    else:
        opened_ts = inc[open_at]["ts"]
        since = opened_ts - timedelta(minutes=incidents.WINDOW_MINUTES)
        start = database.change_point([(x["ts"], bool(x["is_anomaly"]) or detector.is_refusal_or_empty(x["response"])
                                        or bool(x.get("qf"))) for x in allrows if x["ts"] >= since])
        start = start or opened_ts                    # as tryit.py
    baseline_rows = [x for x in allrows if x["ts"] < start][-300:]
    window_rows = [x for x in allrows if x["ts"] >= start]
    pack = inv.analyse("Volt (scorecard)", start, baseline_rows, window_rows, past=[], trigger=trigger)
    if chat:   # Groq free: 8K tokens/min and one note is ~4K, so one investigation per 65 s (the service: 1 per 30 min)
        time.sleep(65)
        report, by, fb = inv.write_report(pack, chat=chat, sleep=time.sleep)
    else:
        report, by, fb = inv.rules_only_report(pack), "rules", "rules mode"
    changed_ids = {x["request_id"] for x in inc}
    result.update(cause=report["cause"], confidence=report["confidence"], written_by=by, fallback=fb,
                  examples=report["example_ids"], examples_ok=sum(e in changed_ids for e in report["example_ids"]),
                  dropped=(report.get("dropped") or {}), trigger="version regression" if trigger else "incident")
    return result


def learning_change(pools, emb, prompt_vec, meta, chat, change_at=20, step_min=5):
    """The prompt changes while the bot is still learning: 20 normal answers, then 100 on prompt v2,
    5 minutes apart, through the production pipeline."""
    pv1, pv2, mv = ("v1", "v2", "gpt-oss-20b") if meta else (None, None, None)
    normal, v2 = pools["normal"], pools["prompt_v2"]
    stream = rows_for([(r["prompt"], r["response"]) for r in normal[:change_at]], pv1, mv, T0, step_min, "n",
                      emb["normal"][:change_at])
    stream += rows_for([(r["prompt"], r["response"]) for r in v2], pv2, mv,
                       T0 + timedelta(minutes=step_min * change_at), step_min, "i", emb["prompt_v2"])
    bot = Bot(T0, prompt_vec)
    ready_at = opened_at = trigger = None
    prov_flags = 0
    for i, r in enumerate(stream):
        out = bot.feed(r)
        if out["level"] == "provisional" and out["is_anomaly"] and r["id"].startswith("i"):
            prov_flags += 1
        if ready_at is None and out["level"] == "ready":
            ready_at = i + 1
        if opened_at is None and "open" in out["incident_msgs"]:
            opened_at, trigger = i, out["version_trigger"]
    lr = bot.store.get_learning(bot.id)
    anchor = lr["anchor_ids"] or []
    by_id = dict(bot.store.conn.execute("SELECT id, request_id FROM outputs"))
    bot.close()
    result = {"meta": meta, "ready_at": ready_at, "anchor": len(anchor),
              "anchor_changed": sum(by_id.get(a, "").startswith("i") for a in anchor), "prov_flags": prov_flags,
              "changed": len(v2), "stream": len(stream), "opened": opened_at is not None,
              "detect_at": None if opened_at is None else opened_at + 1}
    if opened_at is None:
        return result
    return note(result, stream[:change_at], stream[change_at:], opened_at - change_at, trigger, chat) \
        if opened_at >= change_at else result


def correct(scenario, expected, r):
    if expected is None:
        return not r["opened"]
    if not r["opened"]:
        return False
    if scenario in NOT_SURE:
        return r["cause"] in ("unknown", "ambiguous") or r["confidence"] < 0.6
    return r["cause"] == expected


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--seeds", default="1,2,3")
    ap.add_argument("--history", default="1,7", help="days of history before the scenario: 1 and/or 7")
    a = ap.parse_args()
    chat = None
    if a.llm:
        import dev_truststore
        dev_truststore.maybe_enable()
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        chat = inv.groq_chat
    seeds = [int(s) for s in a.seeds.split(",")]
    histories = [int(h) for h in a.history.split(",")]
    results = {h: {} for h in histories}
    learning_runs = {}
    for seed in seeds:
        pools = load(seed)
        need = {"normal": 400, "prompt_v2": 100, "degraded": 100, "topic": 100, "model_swap": 100, "double": 100}
        missing = [p for p, n in need.items() if len(pools.get(p, [])) < n]
        if missing:
            print(f"seed {seed}: pools not complete yet ({', '.join(missing)}); skipped")
            continue
        emb = {p: embeddings.embed([r["response"] for r in rows]) for p, rows in pools.items()}
        prompts = sorted({r["prompt"] for rows in pools.values() for r in rows})
        prompt_vec = dict(zip(prompts, embeddings.embed(prompts)))
        for h in histories:
            results[h][seed] = {}
            for name, expected, _ in SCENARIOS:
                base, inc = build(name, pools, emb, HISTORY[h][1])
                r = replay(base, inc, prompt_vec, chat)
                r["correct"] = correct(name, expected, r)
                results[h][seed][name] = r
                print(f"history {h}d seed {seed} {name:14s} opened={r['opened']} at={r['detect_at']} cause={r.get('cause')} "
                      f"correct={r['correct']} ready@{r['ready_at']} baseline {r['baseline_size']} thr {r['threshold']}", flush=True)
        learning_runs[seed] = [learning_change(pools, emb, prompt_vec, meta, chat) for meta in (True, False)]
        for r in learning_runs[seed]:
            print(f"seed {seed} change during learning meta={r['meta']}: ready at answer {r['ready_at']}, "
                  f"anchor {r['anchor_changed']}/{r['anchor']} from the changed answers, opened={r['opened']} "
                  f"at={r['detect_at']} cause={r.get('cause')}", flush=True)
    if not learning_runs:
        return 1
    write(results, learning_runs, a.llm)
    return 0


def table(res, seeds):
    n = len(seeds)
    lines = ["| scenario | what changed | incident opened | cause right | answers until detected (per seed) | "
             "cited examples from the changed answers | notes said |", "|---|---|---|---|---|---|---|"]
    tot_ok = tot = 0
    for name, expected, desc in SCENARIOS:
        rs = [res[s][name] for s in seeds]
        opened = sum(r["opened"] for r in rs)
        ok = sum(r["correct"] for r in rs)
        tot_ok, tot = tot_ok + ok, tot + n
        det = ", ".join(str(r["detect_at"]) if r["opened"] else "not found" for r in rs)
        ex_ok = sum(r.get("examples_ok", 0) for r in rs)
        ex_n = sum(len(r.get("examples", [])) for r in rs)
        said = ", ".join(f"{r['cause']} {r['confidence']:.2f} ({'LLM' if r['written_by'] != 'rules' else 'rules'})"
                         for r in rs if r["opened"]) or "-"
        exp = "no incident" if expected is None else ("not sure" if name in NOT_SURE else expected)
        lines.append(f"| {name.replace('_', ' ')} | {desc} | {opened}/{n} | {ok}/{n} (want: {exp}) | {det} | "
                     f"{ex_ok}/{ex_n} | {said} |")
    false_inc = sum(res[s][x]["opened"] for s in seeds for x in ("control", "harmless_bump"))
    hist_inc = sum(len(res[s][x]["history_incidents"]) for s in seeds for x, _, _ in SCENARIOS)
    base = [res[s][SCENARIOS[0][0]] for s in seeds]
    lines += ["", f"**Cause right: {tot_ok} of {tot}.** False incidents on control + harmless bump: "
              f"**{false_inc} of {2 * n}**. Incidents during the 300 normal answers (all scenarios): **{hist_inc}**.", "",
              "Baseline when the scenario starts (per seed): ready at answer "
              + ", ".join(str(r["ready_at"]) for r in base) + "; baseline answers "
              + ", ".join(str(r["baseline_size"]) for r in base) + "; threshold "
              + ", ".join(f"{r['threshold']:.4f}" for r in base) + "."]
    return lines


def write(results, learning_runs, llm):
    seeds = sorted(learning_runs)
    n = len(seeds)
    lines = ["# Scorecard", "",
             f"Generated by `python scripts/m10_scorecard.py{' --llm' if llm else ''}` on "
             f"{datetime.now(timezone.utc):%Y-%m-%d} from `fixtures/m10/` (seed{'s' if n > 1 else ''} {', '.join(map(str, seeds))}). "
             "Counts, not percentages.", "",
             "**Every answer goes through the same pipeline the server runs** (`shiftlens.engine.pipeline`: "
             "learning, the frozen anchor and rolling baseline, distance, drift, the version check, the day-1 "
             "checks, the incident rules), on a SQLite store with a simulated clock. The SQLite store gives the "
             "same results as the server's Postgres store on the same answers (`scripts/store_parity.py`, checked "
             "in CI). Readiness and the baseline rules are production's defaults: the bot becomes ready after at "
             "least 30 answers over 2 clock hours, the answers it has then become its frozen anchor, and newer "
             f"answers join the baseline once they are {pipeline.ROLLING_DELAY_H} hours old, and the drift alarm fires at "
             f"{pipeline.DistanceCUSUM(0, 1).h:g}. So **how much history the bot has changes "
             "the result**; both cases are below.", "",
             "Each run: 300 normal answers (the bot's history), then 100 answers of the scenario, one per "
             "minute. One run per seed, so read the counts as single examples, not rates. Notes written by "
             + ("gpt-oss-120b (rules-only when it was unavailable)." if llm else "the rules-only report (no LLM)")
             + " with the server's investigation functions; the note's time window is chosen as in \"try without "
             "code\". The server also rebuilds a bot's state every hour of wall-clock time; a replay does not "
             "simulate that (it does not change which answers are in the baseline)."]
    for h in sorted(results):
        label, step = HISTORY[h]
        lines += ["", f"## {label[0].upper() + label[1:]} of history", "",
                  f"The 300 normal answers arrive {step} minutes apart ({300 * step / 60 / 24:.1f} days)."]
        lines += [""] + table(results[h], seeds)
    lines += ["", "## Change during learning", "",
              "The upsell prompt v2 replaces v1 after 20 normal answers, while the bot is still learning "
              "(one answer every 5 min). Not part of the cause counts above: this is the known limitation in "
              "`docs/M6_learning.md`.", "",
              "| seed | version metadata | ready at answer | anchor answers from the changed prompt | provisional "
              "(dashboard-only) flags on changed answers | incident | at answer | note said |",
              "|---|---|---|---|---|---|---|---|"]
    for s in seeds:
        for r in learning_runs[s]:
            lines.append(f"| {s} | {'yes (v1 -> v2)' if r['meta'] else 'none'} | "
                         f"{r['ready_at'] if r['ready_at'] is not None else 'not within %d answers' % r['stream']} | "
                         f"{r['anchor_changed']} of {r['anchor']} | {r['prov_flags']} of {r['changed']} | "
                         f"{'yes' if r['opened'] else 'no'} | {r['detect_at'] or '-'} | "
                         f"{(r.get('cause') or '-')}{(' %.2f' % r['confidence']) if r.get('confidence') is not None else ''} |")
    lines += ["", "## Earlier numbers (withdrawn)", "",
              "Until 27 Dec 2026 this page showed numbers from a replay loop of its own that learned from all 300 "
              "normal answers at once, as if the bot had several days of history (cause right 7 of 8; a prompt "
              "change without a version label found after 24 answers; slow drift after 15; topic shift after 4). "
              "Run through the production pipeline, a bot with about a day of history did not find the unlabelled "
              "change at all, so those numbers were withdrawn. The tables above replace them.", "",
              "Per-answer false positives on ordinary Volt answers, before and after M6/M7: "
              "`docs/detection_scorecard.md` (measured with the M7 evaluation loop, not the pipeline).", ""]
    old = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
    tail = old[old.index(M14_HEADING):] if M14_HEADING in old else ""   # written by scripts/m14_scorecard.py
    if tail and "not yet re-run through the pipeline" not in tail:
        tail = tail.replace(M14_HEADING, M14_HEADING + "\n\n_Measured with `scripts/m14_scorecard.py`, which has its own "
                            "replay loop; not yet re-run through the pipeline._", 1)
    OUT.write_text("\n".join(lines) + "\n" + ("\n" + tail if tail else ""), encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    sys.exit(main())
