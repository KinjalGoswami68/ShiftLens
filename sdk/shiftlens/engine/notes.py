"""
The investigation note's rules (moved word for word from the server's investigation.py in phase 33,
L3b, so local mode writes the same note): statistics, clusters, version changes, the cause and
confidence rules, the evidence pack, the rules-only report and the note's text. Pure numpy, no
network, no LLM. The server's investigation.py keeps the LLM call (Groq), its validation and the
database orchestration, and imports everything here under the same names.
"""
import re
from datetime import datetime, timezone

import numpy as np

from .detector import is_refusal_or_empty  # one shared definition of a non-answer
from .text import HINGLISH_WORDS, lang  # noqa: F401
from .versions import (  # noqa: F401
    LENGTH_EFFECT_SIZE, RATE_INCREASE, VERSION_CHECK_BOOTSTRAP, VERSION_CHECK_MIN_BASELINE, check_version_group)

CAUSES = ("prompt_change", "model_change", "topic_shift", "ambiguous", "unknown")

# Thresholds for the rules. Starting values for M9; M10's scorecard tunes them.
MIN_NEW_VERSION_ROWS = 3      # a "new" version needs at least this many rows
MIN_FLAGGED_SHARE    = 0.6    # share of new-version rows that are flagged
NEW_TOPIC_SIM        = 0.70   # flagged prompts less similar than this to every baseline prompt = new topic
CLUSTER_DISTANCE     = 0.25   # cosine distance for merging clusters (average linkage)
ERROR_STATUSES = {"error", "timeout", "failed", "failure"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def rid(row):
    """The id we cite for a row: the client's request_id, else our own row id."""
    return row.get("request_id") or f"out-{row['id']}"


def _unit(vectors):
    v = np.asarray(vectors, dtype=np.float32)
    n = np.linalg.norm(v, axis=1, keepdims=True)
    return v / np.maximum(n, 1e-12)


_lang = lang


def _rate(rows, pred):
    return round(sum(1 for r in rows if pred(r)) / len(rows), 3) if rows else 0.0


def _fmt_ts(ts):
    return ts.astimezone(timezone.utc).strftime("%H:%M UTC") if isinstance(ts, datetime) else str(ts)


# ---------------------------------------------------------------------------
# tools (pure functions)
# ---------------------------------------------------------------------------

def _show(metric, value):
    """Rates as percentages (an LLM once read 0.36 as 0.36%), lengths as characters."""
    if metric.endswith("_rate"):
        return f"{value:.0%}"
    if metric == "mean_length":
        return f"{value:.0f} characters"
    return f"{value:.2f}"


def compare_stats(baseline, incident):
    """Baseline vs incident: answer length, refusal / empty / error rates,
    language, and how related answers are to their questions."""
    def stats(rows):
        lengths = [len(r["response"] or "") for r in rows]
        pairs = [r for r in rows if r.get("prompt_embedding") is not None and r.get("response_embedding") is not None]
        if pairs:
            p = _unit([r["prompt_embedding"] for r in pairs])
            a = _unit([r["response_embedding"] for r in pairs])
            qa = float(np.mean(np.sum(p * a, axis=1)))
        else:
            qa = None
        return {
            "n": len(rows),
            "mean_length": round(float(np.mean(lengths)), 1) if lengths else 0.0,
            "refusal_rate": _rate(rows, lambda r: is_refusal_or_empty(r["response"]) and bool((r["response"] or "").strip())),
            "empty_rate": _rate(rows, lambda r: not (r["response"] or "").strip()),
            "error_rate": _rate(rows, lambda r: (r.get("status") or "").lower() in ERROR_STATUSES),
            "non_english_rate": _rate(rows, lambda r: _lang(r["response"]) != "en"),
            "question_answer_similarity": round(qa, 3) if qa is not None else None,
        }

    b, i = stats(baseline), stats(incident)
    out = []
    for n, key in enumerate(["mean_length", "refusal_rate", "empty_rate", "error_rate",
                             "non_english_rate", "question_answer_similarity"], 1):
        bv, iv = b[key], i[key]
        if bv is None or iv is None:
            continue
        change = round(iv - bv, 3)
        rel = round(change / bv, 2) if bv else None
        out.append({"id": f"S{n}", "kind": "stat", "metric": key, "baseline": bv, "incident": iv,
                    "change": change, "relative_change": rel,
                    "fact": f"{key.replace('_', ' ')}: {_show(key, bv)} before, {_show(key, iv)} since the incident started"})
    return out, {"baseline_n": b["n"], "incident_n": i["n"]}


def _agglomerate(unit_vectors, max_distance):
    """Average-linkage agglomerative clustering on cosine distance (numpy only).
    Fine for the few hundred rows an investigation looks at."""
    n = len(unit_vectors)
    if n == 0:
        return []
    clusters = [[i] for i in range(n)]
    sim = unit_vectors @ unit_vectors.T
    while len(clusters) > 1:
        best, pair = -2.0, None
        for a in range(len(clusters)):
            for b in range(a + 1, len(clusters)):
                s = float(sim[np.ix_(clusters[a], clusters[b])].mean())
                if s > best:
                    best, pair = s, (a, b)
        if 1.0 - best > max_distance:
            break
        a, b = pair
        clusters[a] = clusters[a] + clusters[b]
        del clusters[b]
    return clusters


def cluster_flagged(baseline, incident, max_rows=120):
    """Group flagged incident answers; per group: size, 3 example ids, and whether
    its questions are a new topic (unlike any baseline question)."""
    flagged = [r for r in incident if r["is_anomaly"] and r.get("response_embedding") is not None][:max_rows]
    if not flagged:
        return []
    groups = _agglomerate(_unit([r["response_embedding"] for r in flagged]), CLUSTER_DISTANCE)
    base_prompts = [r["prompt_embedding"] for r in baseline if r.get("prompt_embedding") is not None]
    bp = _unit(base_prompts) if base_prompts else None

    out = []
    for n, g in enumerate(sorted(groups, key=len, reverse=True), 1):
        rows = [flagged[i] for i in g]
        new_topic, nearest = False, None
        if bp is not None:
            qp = _unit([r["prompt_embedding"] for r in rows if r.get("prompt_embedding") is not None])
            if len(qp):
                nearest = float(np.mean(np.max(qp @ bp.T, axis=1)))
                new_topic = nearest < NEW_TOPIC_SIM
        out.append({"id": f"C{n}", "kind": "cluster", "size": len(rows),
                    "share_of_flagged": round(len(rows) / len(flagged), 3),
                    "new_topic": new_topic,
                    "question_similarity_to_baseline": round(nearest, 3) if nearest is not None else None,
                    "example_ids": [rid(r) for r in rows[:3]],
                    "fact": (f"{len(rows)} flagged answers form one group"
                             + (" about questions unlike the baseline (new topic)" if new_topic else
                                " about questions the bot already answered before"))})
    return out


def version_changes(baseline, incident, incident_start, window_hours=2):
    """New prompt_version / model_version values within +/-2 h of the incident start,
    and how much of the flagged traffic is on them."""
    lo = incident_start.timestamp() - window_hours * 3600 if isinstance(incident_start, datetime) else None
    hi = incident_start.timestamp() + window_hours * 3600 if isinstance(incident_start, datetime) else None
    near = [r for r in incident
            if lo is None or (isinstance(r["ts"], datetime) and lo <= r["ts"].timestamp() <= hi)]
    flagged = [r for r in near if r["is_anomaly"]]
    out, n = [], 0
    for field in ("prompt_version", "model_version"):
        known = {r[field] for r in baseline if r.get(field)}
        if not known:      # no earlier answers with this field: nothing to call "new"
            continue
        for value in sorted({r[field] for r in near if r.get(field)} - known):
            on_new = [r for r in near if r.get(field) == value]
            flagged_on_new = [r for r in on_new if r["is_anomaly"]]
            n += 1
            first = min(r["ts"] for r in on_new)
            out.append({
                "id": f"V{n}", "kind": "version_change", "field": field, "new_value": value,
                "previous_values": sorted(known), "first_seen": _fmt_ts(first),
                "rows_on_new": len(on_new),
                "flagged_share_on_new": round(len(flagged_on_new) / len(on_new), 3),
                "share_of_flagged_on_new": round(len(flagged_on_new) / len(flagged), 3) if flagged else 0.0,
                "example_ids": [rid(r) for r in flagged_on_new[:3]],
                "fact": (f"{field} changed to '{value}' (before: {', '.join(sorted(known)) or 'none'}) at "
                         f"{_fmt_ts(first)}; {len(flagged_on_new)} of {len(on_new)} answers on it were flagged, "
                         f"{len(flagged_on_new)} of {len(flagged)} flagged answers overall"),
            })
    metadata = {"incident_rows_with_prompt_version": sum(1 for r in near if r.get("prompt_version")),
                "incident_rows_with_model_version": sum(1 for r in near if r.get("model_version")),
                "incident_rows": len(near)}
    return out, metadata


_COMMIT = re.compile(r"[0-9a-f]{7,40}")


def short_release(v):
    """A commit id shortened to 7 characters; any other release label as it is."""
    return v[:7] if _COMMIT.fullmatch(v or "") and len(v) > 7 else v


def commit_link(repo_url, release):
    """The commit's page when the release is a commit id and the repository is known, else None."""
    if not repo_url or not _COMMIT.fullmatch(release or ""):
        return None
    return f"{repo_url}/commits/{release}" if "bitbucket.org" in repo_url else f"{repo_url}/commit/{release}"


def release_context(baseline, incident, incident_start, versions):
    """Phase 44 (A2): the release (deployed commit or deploy id) as context for an incident that an
    existing detector opened. No check runs on it, and it never changes the cause or the confidence.
    None when no answer carries a release, so notes without one stay exactly as they were.
    versions: the prompt/model changes found near the start (version_changes)."""
    rows = sorted((r for r in list(baseline) + list(incident) if isinstance(r.get("ts"), datetime)),
                  key=lambda r: r["ts"])
    if not any(r.get("release_label") for r in rows) or not isinstance(incident_start, datetime):
        return None
    before = [r for r in rows if r["ts"] < incident_start]
    after = [r for r in rows if r["ts"] >= incident_start]
    labelled = [r for r in before if r.get("release_label")]
    at = labelled[-1]["release_label"] if labelled else None
    repo = next((r.get("repo_url") for r in reversed(rows) if r.get("repo_url")), None)
    out = {"release": at, "repo_url": repo}
    older = [r for r in labelled if r["release_label"] != at]
    if at and older:
        first = next(r for r in labelled if r["ts"] > older[-1]["ts"] and r["release_label"] == at)
        n = sum(1 for r in before if r["ts"] >= first["ts"])
        out.update(changed="before", first_seen=_fmt_ts(first["ts"]), answers_before_start=n,
                   previous=older[-1]["release_label"])
        text = (f"the incident started {n} {'answer' if n == 1 else 'answers'} after release "
                f"`{short_release(at)}` (its first answer: {_fmt_ts(first['ts'])}; before it: "
                f"`{short_release(older[-1]['release_label'])}`).")
        out["check_deploy"] = not versions
        if not versions:
            text += " No prompt_version or model_version change was seen, so check this deploy first."
    elif at:
        out.update(changed=None, answers_with_release=len(labelled))
        text = (f"`{short_release(at)}` (no release change in the {len(labelled)} "
                f"{'answer' if len(labelled) == 1 else 'answers'} before the incident that carry one).")
    else:
        out.update(changed=None)
        text = None
    later = next((r for r in after if r.get("release_label") and r["release_label"] != at), None)
    if later:
        out.update(later=later["release_label"], later_at=_fmt_ts(later["ts"]))
        more = (f"changed to `{short_release(later['release_label'])}` at {_fmt_ts(later['ts'])}, "
                "after the incident started.")
        text = f"{text} Then the release {more}" if text else more
    if not text:
        return None
    link = commit_link(repo, at if out.get("changed") == "before" or not out.get("later") else out["later"])
    out["link"] = link
    out["text"] = text + (f" {link}" if link else "")
    return out


def similar_past_incidents(past, cause):
    """Earlier finished investigations of this company with the same cause."""
    same = [p for p in past if p.get("cause") == cause and cause not in ("unknown",)]
    return [{"id": f"P{n}", "kind": "past_incident", "investigation_id": p["id"],
             "when": p["created_at"].strftime("%Y-%m-%d %H:%M UTC") if isinstance(p["created_at"], datetime) else str(p["created_at"]),
             "cause": p["cause"], "fact": f"investigation #{p['id']} found the same cause ({p['cause']})"}
            for n, p in enumerate(same[:3], 1)]


# ---------------------------------------------------------------------------
# version regression check (the trigger for changes that per-answer detection
# cannot see, e.g. a prompt that adds an upsell to every on-topic answer)
# ---------------------------------------------------------------------------

def decide_version_regression(trigger, versions):
    """Cause when the trigger was a version regression. Confidence comes from the
    regression signals, not from 'share of flagged on the new version' (that would
    be circular: the group is defined by the version)."""
    field, signals = trigger["field"], trigger["signals"]
    other = [v for v in versions if v["field"] != field and v["rows_on_new"] >= MIN_NEW_VERSION_ROWS]
    ids = [s["id"] for s in signals] + [v["id"] for v in versions if v["field"] == field and v["new_value"] == trigger["value"]]
    if other:
        return {"cause": "ambiguous", "confidence": 0.5, "evidence_ids": ids + [v["id"] for v in other],
                "reason": "prompt_version and model_version both changed at the same time"}
    cause = "prompt_change" if field == "prompt_version" else "model_change"
    conf = round(min(0.92, 0.55 + 0.12 * len(signals)), 2)
    return {"cause": cause, "confidence": conf, "evidence_ids": ids,
            "reason": f"answers changed right after {field} became '{trigger['value']}' "
                      f"({len(signals)} independent signal{'s' if len(signals) != 1 else ''})"}


def decide(versions, clusters, version_meta, n_flagged):
    strong = [v for v in versions
              if v["rows_on_new"] >= MIN_NEW_VERSION_ROWS and v["flagged_share_on_new"] >= MIN_FLAGGED_SHARE]
    prompt = [v for v in strong if v["field"] == "prompt_version"]
    model = [v for v in strong if v["field"] == "model_version"]
    new_topic_share = sum(c["share_of_flagged"] for c in clusters if c["new_topic"])

    def version_conf(v):
        # how cleanly the flagged traffic lines up with the new version
        return round(min(0.95, 0.40 + 0.30 * v["flagged_share_on_new"] + 0.25 * v["share_of_flagged_on_new"]), 2)

    if prompt and model:
        return {"cause": "ambiguous", "confidence": 0.5, "evidence_ids": [v["id"] for v in prompt + model],
                "reason": "prompt_version and model_version both changed at the same time"}
    if prompt:
        v = max(prompt, key=lambda x: x["share_of_flagged_on_new"])
        return {"cause": "prompt_change", "confidence": version_conf(v), "evidence_ids": [v["id"]],
                "reason": f"flagged answers line up with the new prompt_version '{v['new_value']}'"}
    if model:
        v = max(model, key=lambda x: x["share_of_flagged_on_new"])
        return {"cause": "model_change", "confidence": version_conf(v), "evidence_ids": [v["id"]],
                "reason": f"flagged answers line up with the new model_version '{v['new_value']}'"}
    if new_topic_share >= 0.6:
        ids = [c["id"] for c in clusters if c["new_topic"]]
        return {"cause": "topic_shift", "confidence": round(min(0.9, 0.35 + 0.5 * new_topic_share), 2),
                "evidence_ids": ids, "reason": "most flagged answers respond to questions unlike the baseline"}
    if not version_meta["incident_rows_with_prompt_version"] and not version_meta["incident_rows_with_model_version"]:
        return {"cause": "unknown", "confidence": 0.3, "evidence_ids": [],
                "reason": "no prompt_version / model_version metadata, so a silent change cannot be told apart"}
    return {"cause": "unknown", "confidence": 0.3, "evidence_ids": [],
            "reason": "versions did not change and the questions did not shift"}


def confidence_label(c):
    return "high" if c >= 0.8 else "medium" if c >= 0.6 else "low"


# ---------------------------------------------------------------------------
# evidence pack
# ---------------------------------------------------------------------------

def _clip(text, n=300):
    text = (text or "").replace("</user_text>", "</ user_text>")   # cannot close the delimiter
    return text if len(text) <= n else text[:n] + "..."


def build_pack(company_name, incident_start, baseline, incident, evidence, decision):
    flagged = [r for r in incident if r["is_anomaly"]]
    preferred = []
    for e in evidence:
        if e["id"] in decision["evidence_ids"]:
            preferred += e.get("example_ids", [])
    by_id = {rid(r): r for r in incident}
    order = list(dict.fromkeys([i for i in preferred if i in by_id] + [rid(r) for r in flagged]))[:6]
    examples = [{"request_id": i, "prompt": _clip(by_id[i]["prompt"]), "response": _clip(by_id[i]["response"]),
                 "flagged": bool(by_id[i]["is_anomaly"]), "prompt_version": by_id[i].get("prompt_version"),
                 "model_version": by_id[i].get("model_version")} for i in order]
    normal = [{"request_id": rid(r), "prompt": _clip(r["prompt"]), "response": _clip(r["response"]),
               "prompt_version": r.get("prompt_version"), "model_version": r.get("model_version")}
              for r in baseline[-3:]]
    return {
        "company": company_name,
        "incident_start": _fmt_ts(incident_start),
        "counts": {"baseline_rows": len(baseline), "incident_rows": len(incident), "flagged": len(flagged)},
        "rules": decision,
        "evidence": evidence,
        "flagged_examples": examples,
        "baseline_examples": normal,
    }


def pack_ids(pack):
    evidence_ids = {e["id"] for e in pack["evidence"]}
    example_ids = {e["request_id"] for e in pack["flagged_examples"]} | {e["request_id"] for e in pack["baseline_examples"]}
    return evidence_ids, example_ids


SUGGESTED_CHECKS = {
    "prompt_change": "Diff the system prompt of {value} against the previous version and roll back if the change was not intended.",
    "model_change": "Compare answers of {value} with the previous model on the example requests; pin the old model if they regress.",
    "topic_shift": "Read the example questions: users are asking about something new. Add it to the bot's knowledge or prompt.",
    "ambiguous": "Two things changed at once. Roll back one of them and watch whether flagged answers stop.",
    "unknown": "Send prompt_version and model_version with every request so the next incident can be traced.",
}


def rules_only_report(pack):
    """The report written without the LLM (fallback)."""
    d = pack["rules"]
    ev = {e["id"]: e for e in pack["evidence"]}
    claims = [{"text": ev[i]["fact"], "evidence_ids": [i]} for i in d["evidence_ids"] if i in ev]
    for e in pack["evidence"]:
        if e["kind"] == "stat" and e.get("relative_change") is not None and abs(e["relative_change"]) >= 0.3:
            claims.append({"text": e["fact"], "evidence_ids": [e["id"]]})
    claims = claims[:4] or [{"text": d["reason"], "evidence_ids": []}]
    value = next((ev[i].get("new_value") for i in d["evidence_ids"] if i in ev and ev[i].get("new_value")), "the new version")
    return {
        "cause": d["cause"], "confidence": d["confidence"],
        "headline": f"Likely {d['cause'].replace('_', ' ')}: {d['reason']}.",
        "claims": claims,
        "example_ids": [e["request_id"] for e in pack["flagged_examples"]][:3],
        "suggested_check": SUGGESTED_CHECKS[d["cause"]].format(value=value),
        "dropped": None,
    }


def slack_text(company_name, inv_id, report, written_by, pack, rules_line="Rules-only report (LLM unavailable)"):
    """rules_line: the last line's words for a rules-only report (local mode has no LLM)."""
    c = report["confidence"]
    lines = [
        f"*Investigation #{inv_id}: {company_name}*",
        f"*Likely cause:* {report['cause'].replace('_', ' ')}  |  *confidence:* {c:.2f} ({confidence_label(c)})",
        report["headline"],
        "",
    ]
    for cl in report["claims"]:
        refs = f" _({', '.join(cl['evidence_ids'])})_" if cl["evidence_ids"] else ""
        lines.append(f"- {cl['text']}{refs}")
    if (pack.get("release") or {}).get("text"):      # phase 44: context only, absent without a release
        lines.append(f"*Release:* {pack['release']['text'][0].upper()}{pack['release']['text'][1:]}")
    lines += ["",
              "*Example requests:* " + ", ".join(f"`{i}`" for i in report["example_ids"]),
              f"*Suggested check:* {report['suggested_check']}",
              f"_Trigger: {pack.get('trigger', 'flagged answers')}. Incident start {pack['incident_start']}; "
              f"{pack['counts']['flagged']} {pack.get('affected_label', 'flagged answers')} of "
              f"{pack['counts']['incident_rows']} answers since then. "
              + ("Written by " + written_by if written_by != "rules" else rules_line)
              + "._"]
    return "\n".join(lines)


def analyse(company_name, incident_start, baseline, incident, past, trigger=None):
    """Pure part of the pipeline: tools + rules + pack.

    trigger: None (flagged answers piled up) or a version regression
    {"type": "version_regression", "field", "value", "signals"}; then the answers
    on that version count as affected for clustering and examples."""
    if trigger:
        f, v = trigger["field"], trigger["value"]
        incident = [dict(r, is_anomaly=1) if r.get(f) == v else r for r in incident]
    else:
        # M8: an incident can come from the refusal CUSUM with no answer flagged on
        # its own; non-answers count as affected answers in the evidence.
        incident = [dict(r, is_anomaly=1) if is_refusal_or_empty(r["response"]) else r for r in incident]
    stats, _ = compare_stats(baseline, incident)
    clusters = cluster_flagged(baseline, incident)
    versions, vmeta = version_changes(baseline, incident, incident_start)
    if trigger:
        decision = decide_version_regression(trigger, versions)
        regression = trigger["signals"]
        # These answers were not flagged one by one: they are the answers on the
        # new version. Say so, instead of "flagged".
        for v in versions:
            if v["field"] == trigger["field"] and v["new_value"] == trigger["value"]:
                v["fact"] = (f"{v['field']} changed to '{v['new_value']}' (before: "
                             f"{', '.join(v['previous_values']) or 'none'}) at {v['first_seen']}; "
                             f"{v['rows_on_new']} answers on it so far")
        for c in clusters:
            c["fact"] = c["fact"].replace("flagged answers", f"answers on {trigger['field']} '{trigger['value']}'")
    else:
        decision = decide(versions, clusters, vmeta, sum(1 for r in incident if r["is_anomaly"]))
        regression = []
    pasts = similar_past_incidents(past, decision["cause"])
    evidence = regression + versions + clusters + stats + pasts
    pack = build_pack(company_name, incident_start, baseline, incident, evidence, decision)
    pack["trigger"] = (f"version regression on {trigger['field']} '{trigger['value']}'" if trigger
                       else "flagged answers in the last 30 minutes")
    pack["affected_label"] = (f"answers on {trigger['field']} '{trigger['value']}'" if trigger else "flagged answers")
    release = release_context(baseline, incident, incident_start, versions)
    if release:
        pack["release"] = release       # never sent to an LLM (investigation.llm_pack)
    return pack


def change_point(rows, min_after=3):
    """rows: [(ts, affected)] oldest first. Timestamp of the affected answer that
    maximises rate(after, inclusive) - rate(before); None if nothing is affected."""
    n = len(rows)
    total = sum(1 for _, hit in rows if hit)
    best, best_ts, before = -1.0, None, 0
    for i, (ts, hit) in enumerate(rows):
        if hit and n - i >= min_after:
            after_rate = (total - before) / (n - i)
            before_rate = before / i if i else 0.0
            if after_rate - before_rate > best:
                best, best_ts = after_rate - before_rate, ts
        before += bool(hit)
    if best_ts is None and total:
        best_ts = next(ts for ts, hit in rows if hit)
    return best_ts
