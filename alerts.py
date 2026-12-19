# alerts.py

import requests
import json
import re
import os
from datetime import datetime, timezone
from dotenv import load_dotenv
import warnings
warnings.filterwarnings("ignore")

load_dotenv()

SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")


SLACK_WEBHOOK_RE = re.compile(r"^https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+$")


def send_slack_text(text, webhook=None):
    """Post one mrkdwn message (used for investigation notes). Incoming webhooks
    cannot reply in a thread (they return no message id), so the note is a
    separate message after the alert. `webhook`: a bot's own URL (M14), else the
    owner's SLACK_WEBHOOK_URL. True if Slack accepted it. Never logs the URL."""
    url = webhook or SLACK_WEBHOOK_URL
    if not url:
        print("Warning: SLACK_WEBHOOK_URL not set")
        return False
    body = {"text": text[:3000],
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}]}
    try:
        resp = requests.post(url, data=json.dumps(body),
                             headers={"Content-Type": "application/json"}, timeout=10)
    except requests.exceptions.SSLError:
        print("Slack note failed: TLS certificate verification failed (SSLError)")
        return False
    except requests.exceptions.RequestException as e:
        print(f"Slack note failed: {type(e).__name__}")   # never the URL: it is the secret
        return False
    if resp.status_code != 200:
        print(f"Slack note error {resp.status_code}: {resp.text[:100]}")
        return False
    print("Slack message sent")
    return True


# ---------------------------------------------------------------------------
# Phase 24: Discord, and one send() for every alert destination
# ---------------------------------------------------------------------------

DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d{5,25}/[A-Za-z0-9_-]{20,120}$")
DISCORD_MAX = 2000                      # Discord's limit for a message's content
_SLACK_BOLD = re.compile(r"(?<![*\w])\*(?!\*)([^*\n]+?)(?<!\*)\*(?![*\w])")


def to_discord(text):
    """Slack mrkdwn -> Discord markdown: *bold* becomes **bold** (in Discord *x* is italic);
    _italic_ and `code` mean the same in both. Cut to Discord's 2000 characters."""
    out = _SLACK_BOLD.sub(r"**\1**", text or "")
    if len(out) > DISCORD_MAX:
        out = out[:DISCORD_MAX - 40].rstrip() + "\n… (full text on the incident page)"
    return out


def send_discord_text(text, webhook):
    """Post one message to a Discord webhook. Nobody is pinged, whatever the text says
    (allowed_mentions: none), redirects are not followed, 10 s timeout. True if Discord
    accepted it. Never logs the URL (it holds the webhook's token)."""
    if not webhook:
        return False
    body = {"content": to_discord(text), "allowed_mentions": {"parse": []}}
    try:
        resp = requests.post(webhook, params={"wait": "true"}, json=body, timeout=10, allow_redirects=False)
    except requests.exceptions.RequestException as e:
        print(f"Discord message failed: {type(e).__name__}")
        return False
    if resp.status_code not in (200, 204):
        print(f"Discord message error {resp.status_code}")
        return False
    print("Discord message sent")
    return True


WEBHOOK_VERSION = 1


def webhook_payload(text, event=None, company_id=None):
    """The JSON a plain webhook receives (docs/API.md, "Plain webhook"). `text` is the same
    message Slack gets (Slack mrkdwn); `event` adds the structured fields for its type."""
    event = dict(event or {})
    kind = event.pop("type", "message")
    name = event.pop("bot_name", None)
    return {"version": WEBHOOK_VERSION, "type": kind,
            "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "bot": {"id": company_id, "name": name}, "text": text, **event}


def send_webhook(url, secret, payload):
    """POST one signed JSON alert through safe_webhook (address checks, no redirects, short
    timeouts). True only for a 2xx answer. Never logs the URL or the secret."""
    import safe_webhook
    try:
        status, reason = safe_webhook.post(url, payload, secret, payload["type"])
    except safe_webhook.Refused as e:
        print(f"Webhook alert refused: {e}")
        return False
    if status is None or not 200 <= status < 300:
        print(f"Webhook alert not delivered: {reason}")
        return False
    print("Webhook alert sent")
    return True


def send(destination, url, text, event=None, secret=None, company_id=None):
    """Send one alert to a bot's destination ('slack' | 'discord' | 'webhook'). False if not
    sent. `event` (type and structured fields) is used by the plain webhook only."""
    if destination == "slack":
        return send_slack_text(text, webhook=url)
    if destination == "discord":
        return send_discord_text(text, url)
    if destination == "webhook" and secret:
        return send_webhook(url, secret, webhook_payload(text, event, company_id))
    return False


def valid_url(destination, url):
    """Format check only (no network). The webhook's address is checked again, resolved, when
    each message is sent."""
    if destination == "webhook":
        import safe_webhook
        try:
            safe_webhook.check_url(url)
            return True
        except safe_webhook.Refused:
            return False
    rx = {"slack": SLACK_WEBHOOK_RE, "discord": DISCORD_WEBHOOK_RE}.get(destination)
    return bool(rx and url and rx.match(url))
