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


# ---- the second agent: a travel desk (different tools, shares and step counts) -------------------
# Built after the cut-offs were first chosen on Volt; a tuning set since option A (1 Jan 2027).
#   search    40%  search_flights 1-4 times (other dates, other arguments), 30% also get_fare_rules
#   booking   20%  search_flights 1-3 times, check_seat_map, hold_booking, take_payment, send_itinerary
#   change    15%  get_fare_rules, search_flights 0-2 times, 40% hold_booking
#   visa      10%  check_visa, 30% also get_weather
#   general   15%  no tool, 30% get_weather
T_MIX = {"search": 0.40, "booking": 0.20, "change": 0.15, "visa": 0.10, "general": 0.15}
T_FAIL = {"search_flights": 0.05, "get_fare_rules": 0.02, "check_seat_map": 0.02, "hold_booking": 0.03,
          "take_payment": 0.05, "send_itinerary": 0.01, "check_visa": 0.02, "get_weather": 0.01, "rebook_flight": 0.02}
T_MS = {"search_flights": 1500, "get_fare_rules": 200, "check_seat_map": 350, "hold_booking": 800,
        "take_payment": 1200, "send_itinerary": 300, "check_visa": 250, "get_weather": 150, "rebook_flight": 900}
T_NORMAL = {"mix": T_MIX, "fail": T_FAIL, "skip_fares": 0.0, "wrong_fares": 0.0, "loop": 0.0, "extra": 0.0,
            "new_tool": 0.0, "skip_visa": 0.0, "versions": ("v1", "model-a", "tools-1")}


def _t(**kw):
    out = {**T_NORMAL, **kw}
    if "fail" in kw:
        out["fail"] = {**T_FAIL, **kw["fail"]}
    return out


T_CASES = {
    "quiet": ("nothing changes", T_NORMAL, []),
    "quiet_mix": ("the question mix shifts (bookings 20% -> 30%, searches 40% -> 30%)",
                  _t(mix={"search": 0.30, "booking": 0.30, "change": 0.15, "visa": 0.10, "general": 0.15}), []),
    "quiet_version_bump": ("model a -> model c, same behaviour", _t(versions=("v1", "model-c", "tools-1")), []),
    "dropped_tool": ("prompt v2: 90% of the time the agent quotes fares without get_fare_rules",
                     _t(skip_fares=0.9, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "get_fare_rules")]),
    "wrong_tool": ("prompt v2: 70% of the time check_seat_map instead of get_fare_rules",
                   _t(wrong_fares=0.7, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "get_fare_rules")]),
    "loop": ("model b: 25% of runs repeat one search 3 times with the same arguments",
             _t(loop=0.25, versions=("v1", "model-b", "tools-1")), [("loop", None)]),
    "failure_jump": ("no version change: the flight search fails 30% of calls",
                     _t(fail={"search_flights": 0.30}), [("failures_up", "search_flights")]),
    "more_steps": ("model b: 60% of runs search 2-3 more dates",
                   _t(extra=0.6, versions=("v1", "model-b", "tools-1")), [("more_steps", None)]),
    "tool_definition_change": ("tools-2: get_fare_rules' new schema makes 50% of calls fail",
                               _t(fail={"get_fare_rules": 0.50}, versions=("v1", "model-a", "tools-2")),
                               [("failures_up", "get_fare_rules")]),
    "new_tool": ("no version change: 15% of runs call rebook_flight, never used before",
                 _t(new_tool=0.15), [("tool_new", "rebook_flight")]),
    "rare_tool_dropped": ("prompt v2: visa questions (10%) answered without check_visa",
                          _t(skip_visa=1.0, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "check_visa")]),
    "rare_tool_failing": ("no version change: send_itinerary fails 60% of calls (about 20% of runs)",
                          _t(fail={"send_itinerary": 0.6}), [("failures_up", "send_itinerary")]),
}


def plan_travel(rng, b):
    kind = _pick(rng, b["mix"])
    steps = []

    def call(tool, args, retries=2):
        for _ in range(retries + 1):
            ok = rng.random() >= b["fail"].get(tool, 0.0)
            steps.append((tool, args, ok, int(T_MS[tool] * rng.lognormvariate(0, 0.5))))
            if ok:
                return

    def searches(lo, hi):
        route = rng.choice(["DEL-BOM", "BLR-SIN", "BOM-DXB", "MAA-CCU"])
        for d in rng.sample(range(1, 30), rng.randint(lo, hi)):
            call("search_flights", {"route": route, "day": d})
        if rng.random() < b["loop"]:
            for _ in range(2):
                steps.append(("search_flights", {"route": route, "day": 0}, True, T_MS["search_flights"]))
            steps.append(("search_flights", {"route": route, "day": 0}, True, T_MS["search_flights"]))
        if rng.random() < b["extra"]:
            for d in rng.sample(range(31, 60), rng.randint(2, 3)):
                call("search_flights", {"route": route, "day": d}, retries=0)
        return route

    def fares(route):
        if rng.random() < b["skip_fares"]:
            return
        if rng.random() < b["wrong_fares"]:
            call("check_seat_map", {"route": route})
        else:
            call("get_fare_rules", {"route": route})

    if kind == "search":
        q = "Cheapest flight next week?"
        route = searches(1, 4)
        if rng.random() < 0.3:
            fares(route)
    elif kind == "booking":
        q = "Book me on the morning flight."
        route = searches(1, 3)
        call("check_seat_map", {"route": route})
        call("hold_booking", {"route": route})
        call("take_payment", {"route": route}, retries=1)
        call("send_itinerary", {"route": route})
    elif kind == "change":
        q = "Can I change my ticket?"
        fares("current")
        if rng.random() < 0.7:
            searches(1, 2)
        if rng.random() < 0.4:
            call("hold_booking", {"route": "current"})
    elif kind == "visa":
        q = "Do I need a visa for Singapore?"
        if rng.random() >= b["skip_visa"]:
            call("check_visa", {"country": "SG"})
        if rng.random() < 0.3:
            call("get_weather", {"city": "SIN"})
    else:
        q = "What is your baggage allowance?"
        if rng.random() < 0.3:
            call("get_weather", {"city": "DEL"})
    if rng.random() < b["new_tool"]:
        call("rebook_flight", {"kind": kind}, retries=0)
    return q, steps


# ---- the held-out agent: an IT helpdesk (built after the setting was frozen on 1 Jan 2027) -------
#   howto    35%  search_kb 1-2 times, 20% also send_email
#   account  25%  get_user, 60% reset_password, 30% send_email
#   outage   20%  check_status, run_diagnostic 1-3 times, 50% create_ticket
#   ticket   12%  get_user, then create_ticket (60%) or update_ticket, 30% get_logs
#   chat      8%  no tool
# The calls of one run come in shuffled order (parallel tool calls).
O_MIX = {"howto": 0.35, "account": 0.25, "outage": 0.20, "ticket": 0.12, "chat": 0.08}
O_FAIL = {"search_kb": 0.02, "get_user": 0.03, "reset_password": 0.04, "check_status": 0.02, "create_ticket": 0.03,
          "update_ticket": 0.03, "run_diagnostic": 0.08, "send_email": 0.02, "get_logs": 0.05, "escalate_oncall": 0.02}
O_MS = {"search_kb": 250, "get_user": 120, "reset_password": 600, "check_status": 180, "create_ticket": 700,
        "update_ticket": 500, "run_diagnostic": 4000, "send_email": 300, "get_logs": 900, "escalate_oncall": 400}
O_NORMAL = {"mix": O_MIX, "fail": O_FAIL, "skip_kb": 0.0, "wrong_user": 0.0, "loop": 0.0, "extra": 0.0,
            "new_tool": 0.0, "skip_logs": 0.0, "versions": ("v1", "model-a", "tools-1")}


def _o(**kw):
    out = {**O_NORMAL, **kw}
    if "fail" in kw:
        out["fail"] = {**O_FAIL, **kw["fail"]}
    return out


O_CASES = {
    "quiet": ("nothing changes", O_NORMAL, []),
    "quiet_mix": ("the question mix shifts (outages 20% -> 30%, how-to 35% -> 25%)",
                  _o(mix={"howto": 0.25, "account": 0.25, "outage": 0.30, "ticket": 0.12, "chat": 0.08}), []),
    "quiet_version_bump": ("prompt v1 -> v2, same behaviour", _o(versions=("v2", "model-a", "tools-1")), []),
    "dropped_tool": ("prompt v2: 85% of how-to questions answered without search_kb",
                     _o(skip_kb=0.85, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "search_kb")]),
    "wrong_tool": ("model b: 70% of account questions call check_status instead of get_user",
                   _o(wrong_user=0.7, versions=("v1", "model-b", "tools-1")), [("tool_dropped", "get_user")]),
    "loop": ("model b: 25% of runs repeat one knowledge-base search 3 times with the same arguments",
             _o(loop=0.25, versions=("v1", "model-b", "tools-1")), [("loop", None)]),
    "failure_jump": ("no version change: the user directory fails 35% of lookups",
                     _o(fail={"get_user": 0.35}), [("failures_up", "get_user")]),
    "more_steps": ("model b: 60% of runs add 2-3 extra searches or diagnostics",
                   _o(extra=0.6, versions=("v1", "model-b", "tools-1")), [("more_steps", None)]),
    "tool_definition_change": ("tools-2: create_ticket's new schema makes 50% of calls fail",
                               _o(fail={"create_ticket": 0.50}, versions=("v1", "model-a", "tools-2")),
                               [("failures_up", "create_ticket")]),
    "new_tool": ("no version change: 15% of runs call escalate_oncall, never used before",
                 _o(new_tool=0.15), [("tool_new", "escalate_oncall")]),
    "rare_tool_dropped": ("prompt v2: get_logs (about 4% of runs) no longer called",
                          _o(skip_logs=1.0, versions=("v2", "model-a", "tools-1")), [("tool_dropped", "get_logs")]),
    "rare_tool_failing": ("no version change: update_ticket fails 60% of calls (about 5% of runs)",
                          _o(fail={"update_ticket": 0.6}), [("failures_up", "update_ticket")]),
}


def plan_ops(rng, b):
    kind = _pick(rng, b["mix"])
    steps = []
    user = f"u{rng.randint(100, 999)}"

    def call(tool, args, retries=1):
        for _ in range(retries + 1):
            ok = rng.random() >= b["fail"].get(tool, 0.0)
            steps.append((tool, args, ok, int(O_MS[tool] * rng.lognormvariate(0, 0.6))))
            if ok:
                return

    if kind == "howto":
        q = "How do I set up the VPN?"
        if rng.random() >= b["skip_kb"]:
            topic = rng.choice(["vpn", "printer", "mfa", "wifi"])
            for k in range(rng.randint(1, 2)):
                call("search_kb", {"q": topic, "page": k})
            if rng.random() < b["loop"]:
                for _ in range(3):
                    steps.append(("search_kb", {"q": topic, "page": 9}, True, O_MS["search_kb"]))
        if rng.random() < 0.2:
            call("send_email", {"to": user})
    elif kind == "account":
        q = "I am locked out of my account."
        call("check_status" if rng.random() < b["wrong_user"] else "get_user", {"user": user})
        if rng.random() < 0.6:
            call("reset_password", {"user": user})
        if rng.random() < 0.3:
            call("send_email", {"to": user})
    elif kind == "outage":
        q = "Email is down for our team."
        call("check_status", {"service": "email"})
        for k in range(rng.randint(1, 3)):
            call("run_diagnostic", {"service": "email", "probe": k}, retries=0)
        if rng.random() < 0.5:
            call("create_ticket", {"service": "email"})
    elif kind == "ticket":
        q = "Any update on my ticket?"
        call("get_user", {"user": user})
        call("create_ticket" if rng.random() < 0.6 else "update_ticket", {"user": user})
        if rng.random() < 0.3 and rng.random() >= b["skip_logs"]:
            call("get_logs", {"user": user})
    else:
        q = "Thanks, that worked!"
    if rng.random() < b["loop"] and kind != "howto":
        for _ in range(3):
            steps.append(("search_kb", {"q": "loop", "page": 0}, True, O_MS["search_kb"]))
    if steps and rng.random() < b["extra"]:
        for k in range(rng.randint(2, 3)):
            call(rng.choice(["search_kb", "run_diagnostic"]), {"extra": k, "n": rng.random()}, retries=0)
    if rng.random() < b["new_tool"]:
        call("escalate_oncall", {"kind": kind}, retries=0)
    rng.shuffle(steps)
    return q, steps


AGENTS = {"volt": (plan, NORMAL, CASES), "travel": (plan_travel, T_NORMAL, T_CASES),
          "helpdesk": (plan_ops, O_NORMAL, O_CASES)}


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


def stream(case, seed, before=300, after=100, rec=None, agent="volt"):
    """`before` normal runs, then `after` runs of the case: the payloads the SDK would send, with
    id (position in the stream), the versions, and duration_ms from the scripted step times.
    agent: "volt" or "travel" (the tuning set: the cut-offs were chosen on them) or "helpdesk" (built
    after the setting was frozen)."""
    plan_fn, normal, cases = AGENTS[agent]
    rng = random.Random(f"{case}:{seed}" if agent == "volt" else f"{agent}:{case}:{seed}")
    own = rec is None
    rec = rec or Recorder()
    try:
        runs, metas = [], []
        for i in range(before + after):
            b = normal if i < before else cases[case][1]
            q, steps = plan_fn(rng, b)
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
    ap.add_argument("--agent", default="volt", choices=sorted(AGENTS))
    ap.add_argument("--case", default="loop", choices=sorted(CASES))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--show", type=int, default=3)
    a = ap.parse_args()
    runs = stream(a.case, a.seed, before=40, after=20, agent=a.agent)
    print(f"{a.agent} {a.case}: {AGENTS[a.agent][2][a.case][0]}")
    for r in runs[-a.show:]:
        print(json.dumps({k: r[k] for k in ("id", "question", "steps", "prompt_version", "model_version",
                                            "tools_version", "duration_ms")}, indent=1)[:1500])


if __name__ == "__main__":
    main()
