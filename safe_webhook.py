"""
Phase 24 (A2): the plain webhook. ShiftLens POSTs signed JSON to a URL a bot's owner typed in.

That makes our server call an address a stranger chose (server-side request forgery risk), so
every request goes through `post()`, which:
  - accepts https only, port 443 only, no user:password in the URL, at most 500 characters;
  - refuses names that are local by definition (localhost, *.localhost, *.local, *.internal,
    *.home.arpa, a name with no dot);
  - resolves the name itself and refuses it if ANY address is not public (loopback, private,
    link-local incl. 169.254.169.254 metadata, carrier-grade NAT, multicast, reserved,
    unspecified, IPv4-mapped/NAT64/6to4 forms of those);
  - connects to the address it checked (no second lookup, so a name that changes its answer
    between the check and the connect, DNS rebinding, cannot move the request), while the TLS
    certificate is still verified for the host name;
  - never follows a redirect, times out after 3 s to connect and 5 s to read, and reads at most
    4 KB of the answer, which is then thrown away;
  - signs the body: X-ShiftLens-Signature: v1=<hex HMAC-SHA256(secret, "<timestamp>.<body>")>,
    with the timestamp in X-ShiftLens-Timestamp (receivers should refuse old timestamps).

Errors are returned as a short reason for the owner ("address is not public"); the URL, the
secret and the resolved address are never logged.
"""

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import time
import uuid
from urllib.parse import urlsplit

import certifi
import urllib3

MAX_URL = 500
READ_LIMIT = 4096
PORT = 443                # the only port allowed in a URL; tests point it at a local server
CA_FILE = certifi.where()
CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 5.0
USER_AGENT = "ShiftLens-Webhook/1"
NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")
LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan", ".intranet", ".corp")

# Not covered by ipaddress' is_global in every Python version, refused explicitly.
EXTRA_BLOCKED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "100.64.0.0/10", "192.0.0.0/24", "198.18.0.0/15", "240.0.0.0/4",
    "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "fc00::/7", "fe80::/10", "ff00::/8")]


class Refused(Exception):
    """The URL or its address is not allowed. str(e) is safe to show the owner."""


def new_secret():
    return "whsec_" + secrets.token_urlsafe(32)


def sign(secret, timestamp, body):
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"v1={mac}"


def check_url(url):
    """(host, path_with_query) for an allowed URL, else Refused. No network."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise Refused(f"the URL must be at most {MAX_URL} characters")
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise Refused("the URL contains spaces or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("that is not a valid URL")
    if parts.scheme != "https":
        raise Refused("the URL must start with https://")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise Refused("the URL must not contain a user name or password")
    if port not in (None, 443):
        raise Refused("only port 443 is allowed")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise Refused("the URL has no host name")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is None:
        if all(NUMERIC_LABEL.fullmatch(label) for label in host.split(".")):
            raise Refused("use a host name or a full IP address")      # 127.1, 0x7f.1, 017700000001
        if host == "localhost" or host.endswith(LOCAL_SUFFIXES) or "." not in host:
            raise Refused("the address is not public")
        try:
            host.encode("idna")
        except UnicodeError:
            raise Refused("that is not a valid host name")
    elif not public_ip(ip):
        raise Refused("the address is not public")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return host, path


def public_ip(ip):
    """True only for an address on the public internet."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip)
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return public_ip(ip.ipv4_mapped)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local \
            or ip.is_private or ip.is_unspecified:
        return False
    return not any(ip in n for n in EXTRA_BLOCKED if n.version == ip.version)


def resolve(host):
    """Every address the name resolves to, IPv4 first. Refused if there is none, or if ANY is
    not public (a name that points at both a public and an internal address is refused)."""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        raise Refused("the host name does not resolve")
    addrs = list(dict.fromkeys(i[4][0].split("%")[0] for i in infos))
    if not addrs:
        raise Refused("the host name does not resolve")
    if not all(public_ip(a) for a in addrs):
        raise Refused("the address is not public")
    return sorted(addrs, key=lambda a: ":" in a)


def _pool(ip, host):
    return urllib3.HTTPSConnectionPool(
        host=ip, port=PORT, maxsize=1, retries=False,
        timeout=urllib3.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT),
        cert_reqs="CERT_REQUIRED", ca_certs=CA_FILE,
        server_hostname=host, assert_hostname=host)


def post(url, payload, secret, event):
    """Send one signed JSON POST. Returns (status or None, reason). Never raises for network
    problems; raises Refused for a URL or address that is not allowed."""
    host, path = check_url(url)
    addrs = resolve(host)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time()))
    headers = {"Host": host, "Content-Type": "application/json", "User-Agent": USER_AGENT,
               "X-ShiftLens-Event": event, "X-ShiftLens-Delivery": str(uuid.uuid4()),
               "X-ShiftLens-Timestamp": ts, "X-ShiftLens-Signature": sign(secret, ts, body)}
    reason = "no answer"
    for ip in addrs[:2]:
        pool = _pool(ip, host)
        try:
            r = pool.urlopen("POST", path, body=body, headers=headers, redirect=False,
                             assert_same_host=False, preload_content=False, release_conn=False)
            try:
                r.read(READ_LIMIT, decode_content=False)     # at most 4 KB, then dropped
            except Exception:
                pass
            finally:
                r.close()
            if 300 <= r.status < 400:
                return r.status, "redirects are not followed"
            return r.status, "ok" if 200 <= r.status < 300 else f"answered HTTP {r.status}"
        except urllib3.exceptions.SSLError:
            return None, "TLS certificate check failed"
        except (urllib3.exceptions.ConnectTimeoutError, urllib3.exceptions.ReadTimeoutError):
            reason = "timed out"
        except urllib3.exceptions.HTTPError as e:
            reason = f"connection failed ({type(e).__name__})"
        finally:
            pool.close()
    return None, reason
