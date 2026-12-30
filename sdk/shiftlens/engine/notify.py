"""
How an alert looks on each destination (moved word for word from the server's alerts.py and
safe_webhook.py in phase 33, L3b), so the server and local mode send the same bodies:
  - Slack: mrkdwn text plus one section block;
  - Discord: the same text read the way Slack reads it (*bold* -> **bold**, other markdown
    characters escaped), cut to 2000 characters, nobody pinged;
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
WEBHOOK_VERSION = 1

# Slack -> Discord (phase 38). Discord reads markdown more eagerly than Slack: it pairs the '_' in
# prompt_version with a later '_', and any two '*' or '`'. So the text is read the way Slack reads
# it, and every other markdown character is escaped for Discord.
_KEEP = re.compile(r"```.*?```|`[^`\n]+`|https?://[^\s<>`]+", re.S)   # code and links, sent as they are
_TO_DISCORD = {"*": "**", "_": "_", "~": "~~"}                       # Slack marker -> Discord marker
_DISCORD_SPECIAL = re.compile(r"([\\*_~`]|\|(?=\|)|(?<=\|)\|)")   # a lone | is no markdown, || is
_PLACEHOLDER = 0xF0000                                               # private use plane, one char per kept part


def _slack_span(marker):
    """One Slack formatting run: the opening marker is not inside a word and is followed by a
    non-space; the closing one follows a non-space and is not followed by a word character.
    Inside, the marker counts as text only between two word characters (prompt_version)."""
    m = re.escape(marker)
    return re.compile(rf"(?<![\w{m}]){m}(?=\S)((?:[^{m}\n]|(?<=\w){m}(?=\w))+?)(?<!\s){m}(?![\w{m}])")


_SLACK_SPANS = {marker: _slack_span(marker) for marker in _TO_DISCORD}


def _inline_to_discord(s):
    out, i = [], 0
    while True:
        hits = [(rx.search(s, i), marker) for marker, rx in _SLACK_SPANS.items()]
        hits = [(h, marker) for h, marker in hits if h]
        if not hits:
            break
        h, marker = min(hits, key=lambda hm: hm[0].start())
        out.append(_DISCORD_SPECIAL.sub(r"\\\1", s[i:h.start()]))
        out.append(_TO_DISCORD[marker] + _inline_to_discord(h.group(1)) + _TO_DISCORD[marker])
        i = h.end()
    out.append(_DISCORD_SPECIAL.sub(r"\\\1", s[i:]))
    return "".join(out)


def slack_body(text):
    """The JSON a Slack incoming webhook gets."""
    return {"text": text[:3000],
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}]}


def to_discord(text):
    """Slack mrkdwn -> Discord markdown, so Discord shows what Slack shows: *bold* becomes
    **bold** (in Discord *x* is italic), ~strike~ becomes ~~strike~~, _italic_ stays; `code`,
    ``` blocks and links are sent as they are. Every other \\ * _ ~ ` (and || ) is escaped, so words such
    as prompt_version, request ids, bot names and answer text keep their characters.
    Cut to Discord's 2000 characters."""
    text = text or ""
    kept = []

    def keep(m):
        kept.append(m.group(0))
        return chr(_PLACEHOLDER + len(kept) - 1)

    out = _inline_to_discord(_KEEP.sub(keep, text))
    if kept:
        out = re.sub(f"[{chr(_PLACEHOLDER)}-{chr(_PLACEHOLDER + len(kept) - 1)}]",
                     lambda m: kept[ord(m.group(0)) - _PLACEHOLDER], out)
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
