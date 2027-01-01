"""
Agent simulator (phase 53, agent D): a scripted Volt support agent with no AI calls, so runs are
free and repeatable. Each run goes through the real SDK run recorder (`shiftlens.run()`, the keyed
argument hash, the payload it would send to /runs); the payload is caught before it leaves.

The agent: five kinds of question and four tools.
  order      45%  search_orders(order id); 20% of users give a wrong id first (a second search,
                  other arguments); on a failure the agent retries with the same arguments, twice at most
  refund     25%  get_refund_policy(topic); half of them also search_orders
  complaint  12%  search_orders, then create_ticket
  warranty    8%  search_orders, then check_warranty (the rarely used tool)
  general    10%  no tool (still a run: the agent framework or shiftlens.run() records every question)
Tool failure rates: search_orders 3%, get_refund_policy 1%, create_ticket 2%, check_warranty 3%.

CASES: each is `before` runs of normal behaviour, then `after` runs with the change. Quiet cases
change nothing that matters (no incident should open); problem cases say which signal should fire.

    python scripts/agent_sim.py --case loop --seed 1      # prints a few runs of the case
"""
import argparse
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

MIX = {"order": 0.45, "refund": 0.25, "complaint": 0.12, "warranty": 0.08, "general": 0.10}
FAIL = {"search_orders": 0.03, "get_refund_policy": 0.01, "create_ticket": 0.02, "check_warranty": 0.03}
MS = {"search_orders": 420, "get_refund_policy": 150, "create_ticket": 900, "check_warranty": 300,
      "escalate_to_human": 600}
NORMAL = {"mix": MIX, "fail": FAIL, "skip_lookup": 0.0, "wrong_tool": 0.0, "loop": 0.0, "extra": 0.0,
          "new_tool": 0.0, "skip_warranty": 0.0, "versions": ("v1", "model-a", "tools-1")}


def _with(**kw):
    out = {**NORMAL, **kw}
    if "fail" in kw:
        out["fail"] = {**FAIL, **kw["fail"]}
    if "mix" in kw:
        out["mix"] = kw["mix"]
    return out


# name: (what changes, the behaviour after the change point, expected signals [(kind, tool or None)])
CASES = {
    "quiet": ("nothing changes", NORMAL, []),
    "quiet_mix": ("the question mix shifts (refunds 25% -> 35%, orders 45% -> 35%)",
                  _with(mix={"order": 0.35, "refund": 0.35, "complaint": 0.12, "warranty": 0.08, "general": 0.10}), []),
    "quiet_version_bump": ("prompt v1 -> v2, same behaviour", _with(versions=("v2", "model-a", "tools-1")), []),
    "dropped_tool": ("prompt v2: 70% of order questions are answered without search_orders",
                     _with(skip_lookup=0.7, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "search_orders")]),
    "wrong_tool": ("prompt v2: 60% of order questions call get_refund_policy instead of search_orders",
                   _with(wrong_tool=0.6, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "search_orders")]),
    "loop": ("model b: 30% of searches repeat 3-4 times with the same arguments",
             _with(loop=0.3, versions=("v1", "model-b", "tools-1")), [("loop", None)]),
    "failure_jump": ("no version change: the order system fails 35% of searches",
                     _with(fail={"search_orders": 0.35}), [("failures_up", "search_orders")]),
    "more_steps": ("model b: 60% of runs add two extra lookups (other arguments)",
                   _with(extra=0.6, versions=("v1", "model-b", "tools-1")), [("more_steps", None)]),
    "tool_definition_change": ("tools-2: search_orders' new argument schema makes 40% of calls fail",
                               _with(fail={"search_orders": 0.40}, versions=("v1", "model-a", "tools-2")),
                               [("failures_up", "search_orders")]),
    "new_tool": ("no version change: 20% of runs call escalate_to_human, never used before",
                 _with(new_tool=0.2), [("tool_new", "escalate_to_human")]),
    # known hard cases, shown so the misses are visible
    "rare_tool_dropped": ("prompt v2: warranty questions (8%) answered without check_warranty",
                          _with(skip_warranty=1.0, versions=("v2", "model-a", "tools-1")),
                          [("tool_dropped", "check_warranty")]),
    "rare_tool_failing": ("no version change: the ticket system fails 60% of create_ticket calls (12% of runs)",
                          _with(fail={"create_ticket": 0.6}), [("failures_up", "create_ticket")]),
}
QUIET = [k for k, v in CASES.items() if not v[2]]


def _pick(rng, mix):
    x, acc = rng.random(), 0.0
    for k, p in mix.items():
        acc += p
        if x < acc:
            return k
    return k


def plan(rng, b):
    """One run as (question, [(tool, args, ok, ms)]) under behaviour b."""
    kind = _pick(rng, b["mix"])
    order = f"A{rng.randint(1000, 9999)}"
    steps = []

    def call(tool, args, retries=2):
        for attempt in range(retries + 1):
            ok = rng.random() >= b["fail"].get(tool, 0.0)
            steps.append((tool, args, ok, int(MS[tool] * rng.lognormvariate(0, 0.35))))
            if ok:
                return

    def lookup():
        if rng.random() < b["wrong_tool"]:
            call("get_refund_policy", {"topic": "orders"})
            return
        if rng.random() < 0.2:
            call("search_orders", {"order": f"A{rng.randint(1000, 9999)}"})
        call("search_orders", {"order": order})
        if rng.random() < b["loop"]:
            for _ in range(rng.randint(2, 3)):
                steps.append(("search_orders", {"order": order}, True, int(MS["search_orders"] * rng.lognormvariate(0, 0.35))))

    if kind == "order":
        q = f"Where is my order {order}?"
        if rng.random() >= b["skip_lookup"]:
            lookup()
    elif kind == "refund":
        q = f"Can I get a refund for order {order}?"
        call("get_refund_policy", {"topic": "refunds"})
        if rng.random() < 0.5:
            lookup()
    elif kind == "complaint":
        q = f"My order {order} arrived broken."
        lookup()
        call("create_ticket", {"order": order, "reason": "damaged"})
    elif kind == "warranty":
        q = f"Is my order {order} still under warranty?"
        lookup()
        if rng.random() >= b["skip_warranty"]:
            call("check_warranty", {"order": order})
    else:
        q = "What are your opening hours?"
    if steps and rng.random() < b["extra"]:
        call("search_orders", {"order": f"A{rng.randint(1000, 9999)}"}, retries=0)
        call("get_refund_policy", {"topic": "general"}, retries=0)
    if rng.random() < b["new_tool"]:
        call("escalate_to_human", {"reason": kind}, retries=0)
    return q, steps


class Recorder:
    """The real SDK in hosted mode with a fake key; payloads are caught instead of posted."""

    def __init__(self):
        self.home = tempfile.mkdtemp(prefix="agent-sim-")
        self._env = {k: os.environ.get(k) for k in ("SHIFTLENS_HOME", "SHIFTLENS_RELEASE", "SHIFTLENS_API_KEY")}
        os.environ.update({"SHIFTLENS_HOME": self.home, "SHIFTLENS_RELEASE": "off"})
        os.environ.pop("SHIFTLENS_API_KEY", None)
        import shiftlens
        self.sl = shiftlens
        self.sent = []
        shiftlens._post = lambda payload: self.sent.append(payload) or 200
        shiftlens.init(api_key="sk-simulator")

    def record(self, question, steps, versions):
        start = len(self.sent)
        with self.sl.run(question, tools_version=versions[2]) as run:
            for tool, args, ok, ms in steps:
                run.tool(tool, ok=ok, ms=ms, args=args)
            run.answer("(scripted answer)")
        return start

    def collect(self, n):
        self.sl.flush(timeout=30)
        out, self.sent = self.sent[:n], self.sent[n:]
        return out

    def close(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.home, ignore_errors=True)


def stream(case, seed, before=300, after=100, rec=None):
    """`before` normal runs, then `after` runs of the case: the payloads the SDK would send, with
    id (position in the stream), the versions, and duration_ms from the scripted step times."""
    rng = random.Random(f"{case}:{seed}")
    own = rec is None
    rec = rec or Recorder()
    try:
        runs, metas = [], []
        for i in range(before + after):
            b = NORMAL if i < before else CASES[case][1]
            q, steps = plan(rng, b)
            rec.record(q, steps, b["versions"])
            metas.append((b["versions"], sum(s[3] for s in steps) + 800))
            if len(metas) % 200 == 0 or i == before + after - 1:
                runs += rec.collect(len(metas) - len(runs))
        if len(runs) != len(metas):
            raise RuntimeError(f"{len(metas)} runs recorded, {len(runs)} caught")
        for i, (r, (v, ms)) in enumerate(zip(runs, metas)):
            r.update({"id": i, "prompt_version": v[0], "model_version": v[1], "duration_ms": ms})
        return runs
    finally:
        if own:
            rec.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", default="loop", choices=sorted(CASES))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--show", type=int, default=3)
    a = ap.parse_args()
    runs = stream(a.case, a.seed, before=40, after=20)
    print(f"{a.case}: {CASES[a.case][0]}")
    for r in runs[-a.show:]:
        print(json.dumps({k: r[k] for k in ("id", "question", "steps", "prompt_version", "model_version",
                                            "tools_version", "duration_ms")}, indent=1)[:1500])


if __name__ == "__main__":
    main()
