"""Phase 24 (A2): the plain webhook's protections (safe_webhook.py).

1. URL rules and address checks: a table of blocked and allowed URLs, no network.
2. Name resolution: every address must be public; a name with one internal address is refused.
3. A real HTTPS server on this machine, with its own certificate, standing in for a receiver
   with a public address (resolve() is pointed at it): redirects are not followed, a big answer
   is cut at 4 KB, a slow answer times out, the signature checks out, the certificate is still
   checked for the host name, and the name is looked up only once (no DNS rebinding).
"""
import contextlib
import datetime
import hashlib
import hmac
import http.server
import io
import ipaddress
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import safe_webhook as w  # noqa: E402

BLOCKED = [
    ("http://hooks.example.com/x", "plain http"),
    ("ftp://hooks.example.com/x", "other scheme"),
    ("https://hooks.example.com:8443/x", "other port"),
    ("https://hooks.example.com:22/x", "ssh port"),
    ("https://user:pw@hooks.example.com/x", "user and password"),
    ("https://user@hooks.example.com/x", "user name"),
    ("https://localhost/x", "localhost"),
    ("https://api.localhost/x", "*.localhost"),
    ("https://printer.local/x", "*.local (mDNS)"),
    ("https://metadata.google.internal/x", "*.internal (cloud metadata name)"),
    ("https://router.home.arpa/x", "*.home.arpa"),
    ("https://intranet/x", "name without a dot"),
    ("https://127.0.0.1/x", "loopback"),
    ("https://127.1/x", "loopback shorthand"),
    ("https://2130706433/x", "loopback as a decimal number"),
    ("https://0x7f000001/x", "loopback in hex"),
    ("https://0x7f.1/x", "loopback in hex shorthand"),
    ("https://017700000001/x", "loopback in octal"),
    ("https://0.0.0.0/x", "unspecified"),
    ("https://10.1.2.3/x", "private 10/8"),
    ("https://172.16.0.1/x", "private 172.16/12"),
    ("https://192.168.1.1/x", "private 192.168/16"),
    ("https://169.254.169.254/latest/meta-data", "link-local (cloud metadata address)"),
    ("https://100.64.0.1/x", "carrier-grade NAT"),
    ("https://198.18.0.1/x", "benchmark network"),
    ("https://224.0.0.1/x", "multicast"),
    ("https://240.0.0.1/x", "reserved"),
    ("https://255.255.255.255/x", "broadcast"),
    ("https://[::1]/x", "IPv6 loopback"),
    ("https://[::]/x", "IPv6 unspecified"),
    ("https://[fd00::1]/x", "IPv6 unique local"),
    ("https://[fe80::1]/x", "IPv6 link-local"),
    ("https://[ff02::1]/x", "IPv6 multicast"),
    ("https://[::ffff:127.0.0.1]/x", "IPv4-mapped loopback"),
    ("https://[::ffff:10.0.0.1]/x", "IPv4-mapped private"),
    ("https://[64:ff9b::a00:1]/x", "NAT64 of a private address"),
    ("https://[2002:a00:1::]/x", "6to4 of a private address"),
    ("https://hooks.example.com/x y", "space in the URL"),
    ("https://hooks.example.com/\nx", "newline in the URL"),
    ("https://" + "a" * 500 + ".com/", "longer than 500 characters"),
    ("", "empty"),
    ("not a url", "not a URL"),
]
ALLOWED = ["https://hooks.example.com/shiftlens", "https://hooks.example.com:443/in?token=abc",
           "https://8.8.8.8/hook", "https://[2606:4700:4700::1111]/hook", "https://beef.cafe/x"]

RESULTS = []          # (url, why, outcome) for the printed table


def tearDownModule():
    out = ["| URL | case | result |", "|---|---|---|"]
    out += [f"| `{u[:60]}` | {why} | {res} |" for u, why, res in RESULTS]
    Path("test-results").mkdir(exist_ok=True)
    Path("test-results/webhook-blocked.md").write_text("\n".join(out) + "\n", encoding="utf-8")


class UrlRules(unittest.TestCase):
    def test_blocked(self):
        for url, why in BLOCKED:
            with self.subTest(why=why):
                with self.assertRaises(w.Refused):
                    w.check_url(url)
                RESULTS.append((url.replace("\n", "\\n"), why, "refused before any network"))

    def test_allowed(self):
        for url in ALLOWED:
            host, path = w.check_url(url)
            self.assertTrue(host and path.startswith("/"))

    def test_public_ip(self):
        self.assertTrue(w.public_ip("8.8.8.8"))
        self.assertTrue(w.public_ip("2606:4700:4700::1111"))
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "::ffff:192.168.0.1", "fd00::1"):
            self.assertFalse(w.public_ip(ip), ip)


def fake_dns(*addrs):
    def getaddrinfo(host, port, *a, **k):
        if not addrs:
            raise socket.gaierror("no such name")
        fam = lambda a: socket.AF_INET6 if ":" in a else socket.AF_INET
        return [(fam(a), socket.SOCK_STREAM, 6, "", (a, port)) for a in addrs]
    return getaddrinfo


class Resolve(unittest.TestCase):
    def test_name_pointing_inside_is_refused(self):
        cases = [(("10.0.0.5",), "name that resolves to a private address"),
                 (("127.0.0.1",), "name that resolves to loopback (e.g. 127.0.0.1.nip.io)"),
                 (("169.254.169.254",), "name that resolves to the metadata address"),
                 (("93.184.216.34", "10.0.0.5"), "name with one public and one private address"),
                 (("::ffff:127.0.0.1",), "name that resolves to IPv4-mapped loopback"),
                 ((), "name that does not resolve")]
        for addrs, why in cases:
            with self.subTest(why=why), mock.patch.object(w.socket, "getaddrinfo", fake_dns(*addrs)):
                with self.assertRaises(w.Refused):
                    w.resolve("hooks.example.com")
                RESULTS.append(("https://hooks.example.com/ -> " + (", ".join(addrs) or "nothing"), why,
                                "refused after resolving, before connecting"))

    def test_public_name_ipv4_first(self):
        with mock.patch.object(w.socket, "getaddrinfo", fake_dns("2606:4700::1", "93.184.216.34")):
            self.assertEqual(w.resolve("hooks.example.com"), ["93.184.216.34", "2606:4700::1"])

    def test_post_refuses_before_connecting(self):
        with mock.patch.object(w.socket, "getaddrinfo", fake_dns("10.0.0.5")), \
             mock.patch.object(w, "_pool", side_effect=AssertionError("must not connect")):
            with self.assertRaises(w.Refused):
                w.post("https://hooks.example.com/x", {"type": "test"}, "whsec_x", "test")


# ---- a real HTTPS receiver on this machine ---------------------------------------------------

def _cert(tmp, name):
    """A test certificate authority (its own, per name) and a server certificate for `name`
    signed by it. Returns (server cert + key files, CA file the client trusts)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.timezone.utc)
    day = datetime.timedelta(days=1)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Test CA for {name}")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - day).not_valid_after(now + day)
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                       key_encipherment=False, data_encipherment=False, key_agreement=False,
                                       encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - day).not_valid_after(now + day)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    d = Path(tmp)
    (d / f"{name}.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (d / f"{name}.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
    (d / f"{name}-ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    return (str(d / f"{name}.pem"), str(d / f"{name}.key")), str(d / f"{name}-ca.pem")


class Receiver(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Receiver.seen.append((self.path, dict(self.headers), body))
        if self.mode == "redirect":
            self.send_response(302); self.send_header("Location", "https://hooks.test/elsewhere")
            self.send_header("Content-Length", "0"); self.end_headers(); return
        if self.mode == "slow":
            time.sleep(2)
        if self.mode == "big":
            self.send_response(200); self.send_header("Content-Length", str(50 * 1024 * 1024)); self.end_headers()
            try:
                for _ in range(50 * 16):
                    self.wfile.write(b"x" * 65536)
            except OSError:
                pass                       # the client stopped reading: that is the point
            return
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")


class RealReceiver(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.good, cls.good_ca = _cert(cls.tmp, "hooks.test")
        cls.other, cls.other_ca = _cert(cls.tmp, "other.test")

    def serve(self, certfile):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*certfile)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def setUp(self):
        Receiver.seen, Receiver.mode = [], "ok"
        port = self.serve(self.good)
        self.skip_if_intercepted(port)
        # hooks.test stands for a public receiver: resolve() says 127.0.0.1 is its checked
        # address; any second lookup of the name fails the test (DNS rebinding check).
        real = socket.getaddrinfo

        def no_second_lookup(host, *a, **k):
            if host == "hooks.test":
                raise AssertionError("the host name was looked up again")
            return real(host, *a, **k)
        for p in (mock.patch.object(w, "resolve", lambda host: ["127.0.0.1"]),
                  mock.patch.object(w, "PORT", port), mock.patch.object(w, "CA_FILE", self.good_ca),
                  mock.patch.object(socket, "getaddrinfo", no_second_lookup)):
            p.start(); self.addCleanup(p.stop)
        self.secret = w.new_secret()

    def skip_if_intercepted(self, port):
        """Antivirus HTTPS scanning (Avast on the owner's laptop) answers even connections to
        127.0.0.1 with its own certificate; then these tests cannot run here (CI runs them)."""
        from cryptography import x509
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, \
                ctx.wrap_socket(raw, server_hostname="hooks.test") as tls:
            issuer = x509.load_der_x509_certificate(tls.getpeercert(binary_form=True)).issuer.rfc4514_string()
        if "Test CA for hooks.test" not in issuer:
            if os.environ.get("CI"):          # GitHub Actions: these tests must really run
                self.fail(f"HTTPS to 127.0.0.1 is intercepted in CI ({issuer})")
            self.skipTest(f"HTTPS on this machine is intercepted ({issuer.split(',')[0]}); runs in CI")

    def post(self, payload=None):
        return w.post("https://hooks.test/in?x=1", payload or {"type": "test", "text": "hello"}, self.secret, "test")

    def test_delivers_signed_json(self):
        self.assertEqual(self.post({"type": "test", "text": "héllo"}), (200, "ok"))
        path, headers, body = Receiver.seen[0]
        self.assertEqual(path, "/in?x=1")
        self.assertEqual(headers["Host"], "hooks.test")
        self.assertEqual(headers["X-ShiftLens-Event"], "test")
        self.assertEqual(json.loads(body), {"type": "test", "text": "héllo"})
        ts = headers["X-ShiftLens-Timestamp"]
        want = "v1=" + hmac.new(self.secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        self.assertTrue(hmac.compare_digest(headers["X-ShiftLens-Signature"], want))
        self.assertLess(abs(time.time() - int(ts)), 60)
        RESULTS.append(("https://hooks.test/in (real local HTTPS)", "normal delivery", "200, signature verified"))

    def test_redirect_is_not_followed(self):
        Receiver.mode = "redirect"
        self.assertEqual(self.post(), (302, "redirects are not followed"))
        self.assertEqual(len(Receiver.seen), 1)
        RESULTS.append(("https://hooks.test/in -> 302", "redirect", "not followed, 1 request"))

    def test_big_answer_is_cut(self):
        Receiver.mode = "big"
        t0 = time.monotonic()
        status, _ = self.post()
        self.assertEqual(status, 200)
        self.assertLess(time.monotonic() - t0, 5)          # did not download 50 MB
        RESULTS.append(("https://hooks.test/in -> 50 MB answer", "huge response", f"read 4 KB, done in {time.monotonic() - t0:.1f} s"))

    def test_slow_answer_times_out(self):
        Receiver.mode = "slow"
        with mock.patch.object(w, "READ_TIMEOUT", 0.5):
            t0 = time.monotonic()
            self.assertEqual(self.post(), (None, "timed out"))
            self.assertLess(time.monotonic() - t0, 1.9)
        RESULTS.append(("https://hooks.test/in -> waits 2 s", "slow receiver (read timeout 0.5 s in the test, 5 s live)", "timed out"))

    def test_certificate_is_still_checked_for_the_name(self):
        # same address and a trusted authority, but the certificate is for other.test: refused
        port = self.serve(self.other)
        with mock.patch.object(w, "PORT", port), mock.patch.object(w, "CA_FILE", self.other_ca):
            self.assertEqual(self.post(), (None, "TLS certificate check failed"))
        RESULTS.append(("https://hooks.test/in, certificate for other.test", "wrong certificate", "refused (TLS check)"))


class NeverLogs(unittest.TestCase):
    def test_refusals_and_failures_print_no_url_or_secret(self):
        import alerts
        url, secret = "https://hooks.example.com/very-secret-path", "whsec_TOPSECRET"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch.object(w.socket, "getaddrinfo", fake_dns("10.0.0.5")):
                self.assertFalse(alerts.send_webhook(url, secret, {"type": "test"}))
            with mock.patch.object(w, "post", return_value=(None, "timed out")):
                self.assertFalse(alerts.send_webhook(url, secret, {"type": "test"}))
            with mock.patch.object(w, "post", return_value=(500, "answered HTTP 500")):
                self.assertFalse(alerts.send_webhook(url, secret, {"type": "test"}))
        for leak in ("very-secret-path", "hooks.example.com", "TOPSECRET", "10.0.0.5"):
            self.assertNotIn(leak, out.getvalue())


if __name__ == "__main__":
    unittest.main()
