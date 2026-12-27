"""
Version check (moved from investigation.py in phase 28, L1): compare the first answers on a new
prompt_version / model_version with the answers before it. Pure numpy.
"""
import numpy as np

from .detector import is_refusal_or_empty
from .text import lang as _lang

ERROR_STATUSES = {"error", "timeout", "failed", "failure"}


def _unit(vectors):
    v = np.asarray(vectors, dtype=np.float32)
    n = np.linalg.norm(v, axis=1, keepdims=True)
    return v / np.maximum(n, 1e-12)


def _rate(rows, pred):
    return round(sum(1 for r in rows if pred(r)) / len(rows), 3) if rows else 0.0


VERSION_CHECK_MIN_BASELINE = 30
VERSION_CHECK_BOOTSTRAP    = 500
LENGTH_EFFECT_SIZE         = 1.0    # |d| of log answer length
RATE_INCREASE              = 0.20   # absolute increase in refusal / empty / error / non-English rate


def check_version_group(baseline, group, field, value, seed=0):
    """
    Compare the first answers on a new prompt_version / model_version with the
    answers before it. Returns a list of signals (evidence items R1..), empty if
    the new version behaves like the old one. Pure numpy; group-level, so it sees
    changes no single answer shows (all answers on-topic but rewritten).
    """
    base = [r for r in baseline if r.get("response_embedding") is not None]
    grp = [r for r in group if r.get("response_embedding") is not None]
    if len(base) < VERSION_CHECK_MIN_BASELINE or len(grp) < 5:
        return []
    rng = np.random.default_rng(seed)
    B, G = _unit([r["response_embedding"] for r in base]), _unit([r["response_embedding"] for r in grp])
    cB = B.mean(0); cB /= np.linalg.norm(cB)
    k = len(G)
    subsets = [rng.choice(len(B), k, replace=False) for _ in range(VERSION_CHECK_BOOTSTRAP)]
    signals = []

    def add(kind, fact, **data):
        signals.append({"id": f"R{len(signals) + 1}", "kind": "version_regression", "signal": kind,
                        "field": field, "new_value": value, "group_size": k, "fact": fact, **data})

    cg = G.mean(0); cg /= np.linalg.norm(cg)
    obs = float(cg @ cB)
    boot = np.array([float((lambda c: c / np.linalg.norm(c))(B[s].mean(0)) @ cB) for s in subsets])
    floor = float(np.percentile(boot, 1))
    if obs < floor:
        add("content_shift", f"the first {k} answers on {field} '{value}' moved away from earlier answers "
            f"(group similarity {obs:.2f}; random groups of earlier answers: {floor:.2f} or more in 99%)",
            observed=round(obs, 3), baseline_p1=round(floor, 3))

    def within(X):
        return float((X @ X.T)[np.triu_indices(len(X), 1)].mean())
    obs_w = within(G)
    ceil = float(np.percentile([within(B[s]) for s in subsets], 99))
    if obs_w > ceil:
        add("uniform_answers", f"answers on {field} '{value}' look alike (similarity to each other {obs_w:.2f}; "
            f"earlier answers {ceil:.2f} or less in 99% of groups), as if a fixed text is added to every answer",
            observed=round(obs_w, 3), baseline_p99=round(ceil, 3))

    lb = np.log([max(1, len(r["response"] or "")) for r in base])
    lg = np.log([max(1, len(r["response"] or "")) for r in grp])
    d = float((lg.mean() - lb.mean()) / max(lb.std(), 1e-6))
    if abs(d) >= LENGTH_EFFECT_SIZE:
        add("length_change", f"answers on {field} '{value}' are {'longer' if d > 0 else 'shorter'}: median "
            f"{int(np.exp(np.median(lg)))} chars vs {int(np.exp(np.median(lb)))} before (effect size {d:.1f})",
            effect_size=round(d, 2))

    for name, pred in (("refusal_rate", lambda r: is_refusal_or_empty(r["response"]) and bool((r["response"] or "").strip())),
                       ("empty_rate", lambda r: not (r["response"] or "").strip()),
                       ("error_rate", lambda r: (r.get("status") or "").lower() in ERROR_STATUSES),
                       ("non_english_rate", lambda r: _lang(r["response"]) != "en")):
        rb, rg = _rate(base, pred), _rate(grp, pred)
        if rg - rb >= RATE_INCREASE:
            add(name, f"{name.replace('_', ' ')} on {field} '{value}' is {rg:.0%} vs {rb:.0%} before",
                baseline=rb, observed=rg)
    return signals
