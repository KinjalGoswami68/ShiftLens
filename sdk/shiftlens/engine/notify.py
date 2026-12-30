"""
How an alert looks on each destination (moved word for word from the server's alerts.py and
safe_webhook.py in phase 33, L3b), so the server and local mode send the same bodies:
  - Slack: mrkdwn text plus one section block;
  - Discord: the same text with *bold* turned into **bold**, cut to 2000 characters, nobody pinged;
  - plain webhook: signed JSON (docs/API.md, "Plain webhook").
Sending itself is not here: the server sends through alerts.py / safe_webhook.py (its guard against
addresses a stranger typed), local mode through shiftlens.local_alerts. Standard library only.
"""
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone

SLACK_WEBHOOK_RE = re.compile(r"^https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+$")
DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d{5,25}/[A-Za-z0-9_-]{20,120}$")
DISCORD_MAX = 2000                      # Discord's limit for a message's content
_SLACK_BOLD = re.compile(r"(?<![*\w])\*(?!\*)([^*\n]+?)(?<!\*)\*(?![*\w])")
WEBHOOK_VERSION = 1


def slack_body(text):
    """The JSON a Slack incoming webhook gets."""
    return {"text": text[:3000],
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}]}


def to_discord(text):
    """Slack mrkdwn -> Discord markdown: *bold* becomes **bold** (in Discord *x* is italic);
    _italic_ and `code` mean the same in both. Cut to Discord's 2000 characters."""
    out = _SLACK_BOLD.sub(r"**\1**", text or "")
    if len(out) > DISCORD_MAX:
        out = out[:DISCORD_MAX - 40].rstrip() + "\n… (full text on the incident page)"
    return out


def discord_body(text):
    """The JSON a Discord webhook gets: nobody is pinged, whatever the text says."""
    return {"content": to_discord(text), "allowed_mentions": {"parse": []}}


def webhook_payload(text, event=None, company_id=None):
    """The JSON a plain webhook receives (docs/API.md, "Plain webhook"). `text` is the same
    message Slack gets (Slack mrkdwn); `event` adds the structured fields for its type."""
    event = dict(event or {})
    kind = event.pop("type", "message")
    name = event.pop("bot_name", None)
    return {"version": WEBHOOK_VERSION, "type": kind,
            "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "bot": {"id": company_id, "name": name}, "text": text, **event}


def new_secret():
    return "whsec_" + secrets.token_urlsafe(32)


def sign(secret, timestamp, body):
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"v1={mac}"
