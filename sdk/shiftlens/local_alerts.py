"""
Local mode alerts: sent straight from the developer's machine to Slack, Discord or their own
webhook. Standard library only. Nothing goes through ShiftLens's servers.

Where alerts go is set per bot in <SHIFTLENS_HOME or ~/.shiftlens>/config.json (file mode 0600 where
the system supports it), only after a test message arrived (`configure()`, and the
`shiftlens local alerts` command). Without a destination, alerts are printed to the program's
error output.

Webhook URLs (decided in phase 33, L3b). The server's guard (safe_webhook.py) protects OUR server
from addresses a stranger typed: https on port 443 to public addresses only. In local mode the
developer runs the code on their own machine with their own permissions, so that risk does not
exist, and a receiver on localhost or the developer's own network is a normal setup. Local rules:
  - https to any host and port (public, own network, localhost); the certificate is always checked
    against the system's trusted certificates (SSL_CERT_FILE adds a private CA); never switched off;
  - plain http only to this machine itself (localhost, 127.0.0.0/8, ::1), where the message never
    crosses a network. Anywhere else the message (bot name, incident reasons, the note) would cross
    a network unencrypted, so http is refused there;
  - kept from the server: at most 500 characters, no user:password in the URL, redirects not
    followed, short timeouts, at most 4 KB of the answer read, every body signed.
Slack and Discord URLs must be real Slack / Discord webhook addresses, as on the server.
"""
import http.client
import ipaddress
import json
import os
import socket
import ssl
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .engine import notify

MAX_URL = 500
READ_LIMIT = 4096
TIMEOUT = 10.0
USER_AGENT = "ShiftLens-Webhook/1"
DESTINATIONS = ("slack", "discord", "webhook")
NAMES = {"slack": "Slack", "discord": "Discord", "webhook": "The webhook"}


class Refused(Exception):
    """The URL is not allowed. str(e) is safe to show (never contains the URL)."""


def _home():
    return Path(os.environ.get("SHIFTLENS_HOME") or (Path.home() / ".shiftlens"))


def config_path():
    return _home() / "config.json"


def _loopback_name(host):
    return host == "localhost"


def _loopback_ip(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(destination, url):
    """(scheme, host, port, path) for an allowed URL, else Refused. No network."""
    if destination not in DESTINATIONS:
        raise Refused("the destination must be slack, discord or webhook")
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise Refused(f"the URL must be at most {MAX_URL} characters")
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise Refused("the URL contains spaces or control characters")
    if destination == "slack" and not notify.SLACK_WEBHOOK_RE.match(url):
        raise Refused("that is not a Slack incoming webhook URL (https://hooks.slack.com/services/...)")
    if destination == "discord" and not notify.DISCORD_WEBHOOK_RE.match(url):
        raise Refused("that is not a Discord webhook URL (https://discord.com/api/webhooks/...)")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("that is not a valid URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise Refused("the URL must not contain a user name or password")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise Refused("the URL has no host name")
    if parts.scheme == "http":
        if not (_loopback_name(host) or _loopback_ip(host)):
            raise Refused("plain http is allowed only to this machine (localhost); use https anywhere else")
    elif parts.scheme != "https":
        raise Refused("the URL must start with https:// (or http://localhost)")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80), path


def _connect(scheme, host, port):
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=TIMEOUT, context=ssl.create_default_context())
    # http: localhost only (check_url). The name must resolve to loopback addresses only.
    if _loopback_name(host):
        try:
            addrs = {i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
        except OSError:
            raise Refused("localhost does not resolve")
        if not addrs or not all(_loopback_ip(a.split("%")[0]) for a in addrs):
            raise Refused("localhost does not point at this machine")
    return http.client.HTTPConnection(host, port, timeout=TIMEOUT)


def _post(parts, body, headers):
    """parts: check_url()'s answer. (status or None, reason). Never follows a redirect, reads at
    most 4 KB. Never logs the URL."""
    scheme, host, port, path = parts
    conn = _connect(scheme, host, port)
    try:
        conn.request("POST", path, body=body, headers={"Content-Type": "application/json",
                                                       "User-Agent": USER_AGENT, **headers})
        r = conn.getresponse()
        try:
            r.read(READ_LIMIT)
        except Exception:
            pass
        if 300 <= r.status < 400:
            return r.status, "redirects are not followed"
        return r.status, "ok" if 200 <= r.status < 300 else f"answered HTTP {r.status}"
    except ssl.SSLError:
        return None, "TLS certificate check failed"
    except socket.timeout:
        return None, "timed out"
    except (OSError, http.client.HTTPException) as e:
        return None, f"connection failed ({type(e).__name__})"
    finally:
        conn.close()


def post(destination, url, text, event=None, secret=None):
    """Send one message. (status or None, reason). Raises Refused for a URL that is not allowed."""
    parts = check_url(destination, url)
    if destination == "slack":
        return _post(parts, json.dumps(notify.slack_body(text)).encode("utf-8"), {})
    if destination == "discord":        # wait=true: Discord answers 200 only once the message exists
        scheme, host, port, path = parts
        return _post((scheme, host, port, path + "?wait=true"),
                     json.dumps(notify.discord_body(text)).encode("utf-8"), {})
    if not secret:
        raise Refused("the webhook has no signing secret; set it up again")
    payload = notify.webhook_payload(text, event, None)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time()))
    return _post(parts, body, {
        "X-ShiftLens-Event": payload["type"], "X-ShiftLens-Delivery": str(uuid.uuid4()),
        "X-ShiftLens-Timestamp": ts, "X-ShiftLens-Signature": notify.sign(secret, ts, body)})


def send(dest, text, event=None):
    """dest: {"destination", "url", "secret"}. (sent, reason)."""
    try:
        status, reason = post(dest["destination"], dest["url"], text, event, dest.get("secret"))
    except Refused as e:
        return False, f"refused: {e}"
    ok = status is not None and 200 <= status < 300
    return ok, "ok" if ok else reason


# ---- configuration ------------------------------------------------------------------------------
def _read():
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Refused(f"{config_path()} is not valid JSON; fix or delete it")


def _write(cfg):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".config.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    os.replace(str(tmp), str(path))


def destination(bot_slug):
    """The bot's saved destination, else the default one ("*"), else None (print to stderr)."""
    alerts = _read().get("alerts") or {}
    d = alerts.get(bot_slug) or alerts.get("*")
    return d if d and d.get("destination") in DESTINATIONS and d.get("url") else None


def configure(bot_name, bot_slug, dest, url):
    """Send a test message, then save. Returns {"destination", "ends_with", "signing_secret"?}.
    Raises Refused with a reason to show. bot_slug "*" sets the default for every local bot."""
    url = (url or "").strip()
    check_url(dest, url)
    if bot_slug == "*":
        text = ("*ShiftLens (local mode) is connected.* Incidents and investigation notes for every local bot "
                "on this computer will be posted here, except bots you send somewhere else.")
    else:
        text = (f"*ShiftLens (local mode) is connected for {bot_name}.* Incidents and investigation "
                "notes for this bot will be posted here.")
    secret = notify.new_secret() if dest == "webhook" else None
    status, reason = post(dest, url, text, {"type": "connected", "bot_name": bot_name}, secret)
    # As on the server: a webhook receiver cannot know the new secret yet, so 401/403 (it checks
    # signatures) also proves the address is right.
    if status is None or not (200 <= status < 300 or (dest == "webhook" and status in (401, 403))):
        raise Refused(f"{NAMES[dest]} did not accept the test message: {reason}")
    cfg = _read()
    cfg.setdefault("alerts", {})[bot_slug] = {"destination": dest, "url": url, **({"secret": secret} if secret else {})}
    _write(cfg)
    out = {"destination": dest, "ends_with": url[-4:]}
    if secret:
        out["signing_secret"] = secret
    return out


def remove(bot_slug):
    cfg = _read()
    gone = (cfg.get("alerts") or {}).pop(bot_slug, None) is not None
    if gone:
        _write(cfg)
    return gone
