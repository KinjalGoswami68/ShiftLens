"""L4 (phase 33): what local mode contacts on the network after `shiftlens local setup`.

Runs local mode for real (the installed `shiftlens[local]`, the real model loaded offline, the real
detection and the real alert sender) with every network call recorded, and every call that is not
to this run's own alert receiver on 127.0.0.1 blocked:

  1. a webhook receiver on 127.0.0.1 is connected with `local_alerts.configure` (test message);
  2. a bot learns what normal looks like (80 answers on a simulated clock, 3 min apart), then failed
     calls open an incident, and the 'opened' message (with the rules-only note) goes to the receiver;
  3. the SDK path: `shiftlens.init(mode="local")`, `track()` x 5, `flush()`, as an app would;
  4. `shiftlens local demo`, through the command itself, with the receiver as every bot's default:
     the demo's messages reach it, marked as a demo, and the throwaway bot's file is deleted.

Python's audit hooks (PEP 578) see every socket connect, name lookup, sendto and http.client /
urllib request made from Python, by any library. Native code (onnxruntime) does not go through
them: for that, run this under `strace -f -e trace=network` in a network namespace with only
loopback (see .github/workflows/local-network.yml and docs/LOCAL_MODE.md).

`--preimport` imports huggingface_hub and fastembed before shiftlens, as an app that uses them
itself would: their offline switches are read when they are imported.

The model is copied from SHIFTLENS_MODELS (default: <SHIFTLENS_HOME or ~/.shiftlens>/models) into a
temporary home, so the developer's own bots and config.json are not touched.

Exit 0 and "PASS" only if nothing but the receiver was contacted and the incident message arrived.
Writes a JSON report with --report.
"""
import argparse
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

EVENTS = []           # every network attempt seen: dict(event, target, allowed)
ALLOWED = set()       # (host, port) of this run's receiver
LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1"}
OFFLINE_BEFORE = "HF_HUB_OFFLINE" in os.environ   # set by the user before the run: not ours to check


def _target(event, args):
    """(host, port) an audit event is about, or None for events that are not network attempts."""
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        addr = args[1]
        if isinstance(addr, tuple) and len(addr) >= 2:
            return str(addr[0]), addr[1]
        return (str(addr), None) if addr is not None else None
    if event == "socket.getaddrinfo":
        return str(args[0]), args[1]
    if event in ("socket.gethostbyname", "socket.gethostbyname_ex", "socket.gethostbyaddr"):
        return str(args[0]), None
    if event == "http.client.connect":
        return str(args[1]), args[2]
    if event == "urllib.Request":
        return str(args[0]), None
    return None


def _hook(event, args):
    if not (event.startswith("socket.") or event.startswith("http.client.") or event == "urllib.Request"):
        return
    t = _target(event, args)
    if t is None:
        return
    host, port = t
    if event == "urllib.Request":
        allowed = any(host.startswith(f"http://{h}:{p}/") for h, p in ALLOWED)
    elif event == "socket.getaddrinfo":
        allowed = host in LOOPBACK_NAMES and any(port in (p, str(p)) for _, p in ALLOWED)
    else:
        allowed = (host, port) in ALLOWED
    EVENTS.append({"event": event, "target": f"{host}:{port}" if port is not None else host, "allowed": allowed})
    if not allowed:
        raise PermissionError(f"network blocked by the probe: {event} {host}:{port}")


class Receiver:
    def __init__(self):
        got = self.got = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200); self.end_headers()

            def log_message(self, *a):
                pass
        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


NORMAL = [("Where is my order?", "Your order ships within two working days. You will get a tracking link by email."),
          ("Can I return headphones?", "Yes, unused headphones can be returned within 30 days for a full refund."),
          ("Do you ship abroad?", "We ship to most countries in Europe and Asia; delivery takes 5 to 9 days."),
          ("How do I reset my password?", "Use 'Forgot password' on the sign-in page and follow the email link."),
          ("Is the charger included?", "Every phone comes with a USB-C cable; the charger is sold separately.")]


def run(args):
    real_home = Path(os.environ.get("SHIFTLENS_HOME") or (Path.home() / ".shiftlens"))
    models = Path(os.environ.get("SHIFTLENS_MODELS") or (real_home / "models"))
    if not models.is_dir():
        print(f"FAIL: no model in {models}. Run: shiftlens local setup", file=sys.stderr)
        return 2
    home = Path(tempfile.mkdtemp(prefix="shiftlens-probe-"))
    shutil.copytree(models, home / "models", symlinks=True)
    os.environ["SHIFTLENS_HOME"] = str(home)
    report = {"python": sys.version.split()[0], "platform": sys.platform, "preimport": args.preimport}

    if args.preimport:
        import huggingface_hub  # noqa: F401  (an app that uses them itself, imported before shiftlens)
        import fastembed  # noqa: F401
    rx = Receiver()
    ALLOWED.add(("127.0.0.1", rx.port))
    report["receiver_port"] = rx.port
    sys.addaudithook(_hook)                 # from here on, everything else is blocked

    import shiftlens
    from shiftlens import local, local_alerts
    report["shiftlens"] = getattr(shiftlens, "__version__", "?")

    # 1. connect the receiver (sends the 'connected' test message)
    local_alerts.configure("network probe", local.slug("network probe"), "webhook", rx.url)

    # 2. learn, open an incident, deliver the 'opened' message with its note
    t = [datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)]
    L = local.Local("network probe", clock=lambda: t[0], log=lambda *a: None)
    L.try_lock()
    for i in range(80):
        q, a = NORMAL[i % len(NORMAL)]
        L.put({"prompt": q, "response": f"{a} (ticket {1000 + i})", "request_id": f"n{i}"})
        L.process_pending(); t[0] += timedelta(minutes=3)
    report["learning"] = L.store.get_learning(L.bot_id)["state"]
    opened = False
    for i in range(12):
        L.put({"prompt": "Where is my order?", "response": "", "status": "error", "request_id": f"e{i}"})
        L.process_pending(); t[0] += timedelta(seconds=20)
        if L.store.conn.execute("SELECT count(*) FROM outbox WHERE action = 'open'").fetchone()[0]:
            opened = True
            break
    t[0] += timedelta(seconds=61)
    L.deliver()
    L.release()
    L.store.conn.close(); L.writer.close()
    types = [m.get("type") for m in rx.got]
    report["receiver_got"] = types
    report["incident_opened"] = opened
    note = next((m.get("text", "") for m in rx.got if m.get("type") == "incident.opened"), "")
    report["note_in_message"] = "Rules-only report (local mode)" in note

    # 3. the SDK path, as an app uses it (background runner, real clock)
    shiftlens.init(mode="local", name="network probe sdk")
    for q, a in NORMAL:
        shiftlens.track(q, a)
    shiftlens.flush(timeout=120)
    st = shiftlens.stats()
    report["sdk_pending_after_flush"] = st.get("local_pending")
    shiftlens._local_exit()                 # what runs when the app exits, while the hook still records

    # 4. the demo command (it sends to the default destination, so connect the receiver for every bot)
    import contextlib
    import io
    from shiftlens import cli, demo
    local_alerts.configure("every local bot", "*", "webhook", rx.url)
    before = len(rx.got)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        report["demo_exit"] = cli.main(["local", "demo"])
    demo_msgs = rx.got[before:]
    report["demo_receiver_got"] = [m.get("type") for m in demo_msgs]
    report["demo_marked"] = bool(demo_msgs) and all(m.get("demo") is True for m in demo_msgs)
    report["demo_file_deleted"] = not local.db_path(demo.NAME).exists()
    demo_ok = (report["demo_exit"] == 0 and "incident.opened" in report["demo_receiver_got"]
               and report["demo_marked"] and report["demo_file_deleted"])
    if not demo_ok:
        report["demo_output"] = buf.getvalue()[-2000:]

    hub = sys.modules.get("huggingface_hub.constants")
    # the app's own Hugging Face use must not be switched offline by ShiftLens (it was until L4)
    report["app_hf_offline"] = getattr(hub, "HF_HUB_OFFLINE", None)
    report["app_hf_offline_env"] = os.environ.get("HF_HUB_OFFLINE")
    report["hf_hub_telemetry_disabled"] = getattr(hub, "HF_HUB_DISABLE_TELEMETRY", None)
    report["events"] = EVENTS
    blocked = [e for e in EVENTS if not e["allowed"]]
    report["blocked"] = blocked
    app_left_online = OFFLINE_BEFORE or (not report["app_hf_offline"] and report["app_hf_offline_env"] is None)
    ok = (not blocked and opened and "connected" in types and "incident.opened" in types
          and report["note_in_message"] and report["sdk_pending_after_flush"] == 0 and app_left_online and demo_ok)
    report["result"] = "PASS" if ok else "FAIL"

    seen = sorted({e["target"] for e in EVENTS})
    print(f"Python {report['python']} on {report['platform']}, shiftlens {report['shiftlens']}"
          f"{', huggingface_hub and fastembed imported first' if args.preimport else ''}")
    print(f"learning: {report['learning']}; incident opened: {opened}; receiver got: {', '.join(types) or 'nothing'}")
    print(f"note in the opened message: {report['note_in_message']}; SDK answers left after flush: "
          f"{report['sdk_pending_after_flush']}")
    print(f"the app's own Hugging Face switched offline: {report['app_hf_offline']} "
          f"(HF_HUB_OFFLINE={report['app_hf_offline_env']}); Hugging Face telemetry off: "
          f"{report['hf_hub_telemetry_disabled']}")
    print(f"demo: exit {report['demo_exit']}; receiver got: {', '.join(report['demo_receiver_got']) or 'nothing'}; "
          f"marked as a demo: {report['demo_marked']}; throwaway file deleted: {report['demo_file_deleted']}")
    if not demo_ok:
        print(report["demo_output"])
    print(f"network attempts: {len(EVENTS)}, to: {', '.join(seen) or 'none'}")
    for e in blocked:
        print(f"  BLOCKED {e['event']} {e['target']}")
    print(report["result"])
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    return 0 if ok else 1


SYSCALL = re.compile(r"^(?:\d+ +)?(connect|sendto|sendmsg|bind)\((\d+), (.*)$")
FAMILY = re.compile(r"sa_family=(AF_[A-Z0-9]+)")
PORT = re.compile(r"sin6?_port=htons\((\d+)\)")
ADDR = re.compile(r'inet_addr\("([^"]+)"\)|inet_pton\(AF_INET6, "([^"]+)"')
LOOPBACK = {"127.0.0.1", "::1"}


def check_trace(trace_file, report_file):
    """Every connect/sendto/sendmsg/bind in an `strace -f -e trace=connect,sendto,sendmsg,bind` log,
    native code included. Allowed: Unix sockets and netlink (they do not leave the machine), binds to
    loopback, and connects/sends to the run's receiver port on loopback. Anything else fails, and at
    least one connect to the receiver must be there (proof the trace saw the traffic)."""
    port = json.loads(Path(report_file).read_text(encoding="utf-8"))["receiver_port"]
    bad, local, receiver = [], [], 0
    for line in Path(trace_file).read_text(encoding="utf-8", errors="replace").splitlines():
        m = SYSCALL.match(line)
        if not m:
            continue
        call, rest = m.group(1), m.group(3)
        fam = FAMILY.search(rest)
        if fam is None:                 # sendto/sendmsg on a connected socket: no address of its own
            continue
        fam = fam.group(1)
        if fam not in ("AF_INET", "AF_INET6"):
            local.append(f"{call} {fam} {rest[:80]}")
            continue
        a = ADDR.search(rest)
        addr = (a.group(1) or a.group(2)) if a else "?"
        p = PORT.search(rest)
        p = int(p.group(1)) if p else None
        if call == "bind" and addr in LOOPBACK:
            local.append(f"bind {addr}:{p}")
        elif call in ("connect", "sendto", "sendmsg") and addr in LOOPBACK and p == port:
            receiver += call == "connect"
        else:
            bad.append(f"{call} {addr}:{p}")
    print(f"strace: {receiver} connect(s) to the receiver 127.0.0.1:{port}; on this machine only: "
          f"{len(local)} ({', '.join(sorted(set(x[:60] for x in local))) or 'none'})")
    for b in bad:
        print(f"  NOT ALLOWED {b}")
    ok = not bad and receiver >= 1
    print("strace PASS" if ok else "strace FAIL")
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--preimport", action="store_true", help="import huggingface_hub and fastembed before shiftlens")
    p.add_argument("--report", help="write a JSON report here")
    p.add_argument("--check-trace", metavar="STRACE_LOG",
                   help="check an strace log of an earlier run instead (needs that run's --report)")
    args = p.parse_args()
    code = check_trace(args.check_trace, args.report) if args.check_trace else run(args)
    sys.stdout.flush()
    os._exit(code)          # skip interpreter teardown: the probe's own hook would see nothing new there


if __name__ == "__main__":
    main()
