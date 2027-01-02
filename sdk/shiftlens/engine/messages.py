"""
Incident messages (moved word for word from the server's main.py in phase 33, L3b): the text every
destination gets, and the structured event the plain webhook gets. The server and local mode send
the same words.
"""
from . import incidents

SEV_LABEL = {1: "SEV1", 2: "SEV2", 3: "SEV3"}
# An incident that opens before the bot has a baseline: there is nothing to investigate against.
NOTE_LEARNING = "_No investigation note: the bot is still learning what normal looks like._"
# An incident opened by agent runs only (phase 53): the investigation reads answers, not runs.
NOTE_AGENT = "_No investigation note for agent runs: open the run ids above on the Runs page to see each step._"


def opening_note(incident, ready):
    """The note of an 'opened' message that gets no investigation, or None if it gets one."""
    from .pipeline import agent_only
    if agent_only(incident):
        return NOTE_AGENT
    return None if ready else NOTE_LEARNING


def incident_event(company_name, inc, action, result=None, url_template=None):
    """Structured fields of an incident message for the plain webhook (docs/API.md). url_template:
    the hosted app's incident page (the server); None in local mode, where there is no hosted page."""
    kind = {"open": "incident.opened", "escalate": "incident.escalated", "resolve": "incident.resolved"}[action]
    iso = lambda t: t.isoformat(timespec="seconds") if t else None
    event = {"type": kind, "bot_name": company_name, "incident": {
        "id": inc["id"], "severity": SEV_LABEL[inc["severity"]], "status": inc["status"],
        "reasons": list(inc["reasons"]), "opened_at": iso(inc["opened_at"]), "closed_at": iso(inc.get("closed_at")),
        "flapping": bool(inc.get("flapping")), "url": url_template.format(id=inc["id"]) if url_template else None}}
    if result and result.get("report"):
        r = result["report"]
        event["note"] = {"investigation_id": result.get("id"), "cause": r.get("cause"),
                         "confidence": r.get("confidence"), "headline": r.get("headline"),
                         "claims": [{"text": c.get("text"), "evidence_ids": c.get("evidence_ids", [])}
                                    for c in r.get("claims", [])],
                         "example_request_ids": r.get("example_ids", []),
                         "suggested_check": r.get("suggested_check"), "written_by": result.get("written_by")}
    return event


def incident_text(company_name, inc, action, note=None):
    sev = SEV_LABEL[inc["severity"]]
    reasons = "\n".join(f"- {r}" for r in inc["reasons"][:5])
    if action == "open":
        head = f"*Incident #{inc['id']} opened ({sev}): {company_name}*\n{reasons}"
        return head + ("\n\n" + note if note else "\n\n_No investigation note (daily cap reached or disabled)._")
    if action == "escalate":
        again = "\nIt had been resolved and opened again." if inc.get("reopen_count") else ""
        return f"*Incident #{inc['id']} escalated to {sev}: {company_name}*{again}\n{reasons}"
    minutes = int((inc["closed_at"] - inc["opened_at"]).total_seconds() // 60)
    flap = f" It reopened {inc['reopen_count']} time(s) (flapping)." if inc["flapping"] else ""
    return (f"*Incident #{inc['id']} resolved: {company_name}*\nNo new signal for {incidents.QUIET_MINUTES} min; "
            f"open for {minutes} min, worst {sev}.{flap}")
