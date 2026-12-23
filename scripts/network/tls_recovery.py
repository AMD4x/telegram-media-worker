"""Recover missing public HTTPS intermediates without adding trust anchors.

Only a missing-issuer verification failure triggers recovery. Probe certificate
metadata, fetch bounded AIA issuer objects, verify to the original system roots,
then retry the same request with the existing verification policy. Never use
this helper to bypass other TLS errors, and never send request credentials to
an issuer URL.
"""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
import http.client
import ipaddress
import os
from pathlib import Path
import re
import selectors
import signal
import threading
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import AuthorityInformationAccessOID

MISSING_ISSUER_CODES = {20, 21}
MAX_ISSUER_BYTES = 512 * 1024
MAX_CERTIFICATES = 12
MAX_ISSUER_REQUESTS = 6
MAX_CHAIN_STATES = 32
MAX_REDIRECTS = 3
RECOVERY_TIMEOUT = 45
_PEER_CERT_RE = re.compile(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)


class RecoveryError(Exception):
    pass


class RecoveryDeadline(RecoveryError):
    pass


def _alarm_handler(_signal, _frame):
    raise RecoveryDeadline("TLS recovery wall-clock deadline elapsed")


@contextmanager
def _wall_clock(seconds: float):
    """Hard deadline for Linux worker main thread, including DNS and trickle IO."""
    if (threading.current_thread() is not threading.main_thread() or
            not hasattr(signal, "setitimer")):
        raise RecoveryError("hard TLS recovery timer unavailable")
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_delay, previous_interval = signal.getitimer(signal.ITIMER_REAL)
    if previous_delay and (previous_handler is not _alarm_handler or previous_interval):
        raise RecoveryError("incompatible existing wall timer")
    started = time.monotonic()
    signal.signal(signal.SIGALRM, _alarm_handler)
    signal.setitimer(signal.ITIMER_REAL, min(seconds, previous_delay) if previous_delay else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_delay:
            left = previous_delay - (time.monotonic() - started)
            if left > 0:
                signal.setitimer(signal.ITIMER_REAL, left, previous_interval)


# Azure platform and special-use/IPv6 translation ranges can be considered
# global by some ipaddress versions despite not being ordinary public targets.
_DENIED_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "168.63.129.16/32", "192.0.0.0/24", "192.88.99.0/24",
    "::/96", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48",
    "2001::/23", "2002::/16",
))


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
        return (address.is_global and not address.is_multicast and
                not address.is_reserved and not address.is_loopback and
                not address.is_link_local and not address.is_unspecified and
                not any(address.version == network.version and address in network
                        for network in _DENIED_NETWORKS))
    except ValueError:
        return False


def _proxy_configured() -> bool:
    # NO_PROXY for the source is not permission to bypass egress policy for AIA.
    return any(value for key, value in urllib.request.getproxies().items()
               if key.lower() in {"http", "https", "all"})


def _curl_policy_compatible() -> bool:
    """Only the known Debian/OpenSSL default trust configuration is mapped.

    If curl is customized, decline rather than silently broadening trust or
    bypassing configured proxies. No configuration contents are read/logged.
    """
    if _proxy_configured() or any(os.environ.get(key) for key in (
            "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_SSL_BACKEND")):
        return False
    home = Path.home()
    configs = [home / ".curlrc"]
    import pwd
    try:
        configs.append(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".curlrc")
    except (KeyError, OSError):
        return False
    if os.environ.get("CURL_HOME"):
        configs.append(Path(os.environ["CURL_HOME"]) / ".curlrc")
    if os.environ.get("XDG_CONFIG_HOME"):
        configs.append(Path(os.environ["XDG_CONFIG_HOME"]) / "curlrc")
    if any(path.exists() or path.is_symlink() for path in configs):
        return False
    defaults = ssl.get_default_verify_paths()
    try:
        if (not defaults.cafile or not defaults.capath or
                not os.path.samefile(defaults.cafile, "/etc/ssl/certs/ca-certificates.crt") or
                not os.path.samefile(defaults.capath, "/etc/ssl/certs")):
            return False
        version = subprocess.run(["curl", "--version"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, timeout=5, check=False)
        return version.returncode == 0 and " OpenSSL/" in version.stdout.splitlines()[0]
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return False


def _remaining(deadline: float, cap: float = 10) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RecoveryError("certificate recovery timed out")
    return min(left, cap)


def _public_addresses(host: str, port: int) -> list[str]:
    """Resolve once. Fail closed if ANY result is not globally routable."""
    try:
        addresses = list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM)))
        if not addresses or any(not _is_public_address(ip) for ip in addresses):
            raise RecoveryError("non-public network target")
        return addresses
    except (OSError, ValueError) as exc:
        raise RecoveryError("unable to resolve public target") from exc


def _url_parts(url: str, *, issuer: bool = False, allow_http: bool = False):
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if (scheme not in ("http", "https") or not parsed.hostname or
                parsed.username is not None or parsed.password is not None or
                (not issuer and not allow_http and scheme != "https")):
            raise RecoveryError("unsupported certificate recovery URL")
        port = parsed.port or (443 if scheme == "https" else 80)
        if issuer and port != (443 if scheme == "https" else 80):
            raise RecoveryError("issuer URL uses a nonstandard port")
        host = parsed.hostname.encode("idna").decode("ascii")
        return parsed, host, port
    except (UnicodeError, ValueError) as exc:
        raise RecoveryError("invalid certificate recovery URL") from exc


def _strict_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # Python/OpenSSL versions differ in their partial-chain default. Never
    # allow a retrieved intermediate to become a trust anchor on retry.
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    return context


def _open_pinned_issuer(url: str, deadline: float):
    parsed, host, port = _url_parts(url, issuer=True)
    ips = _public_addresses(host, port)
    target = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    last_error = None
    for ip in ips:
        connection = None
        sock = None
        try:
            sock = socket.create_connection((ip, port), timeout=_remaining(deadline))
            if parsed.scheme.lower() == "https":
                sock = _strict_context().wrap_socket(sock, server_hostname=host)
            connection = http.client.HTTPConnection(host, port, timeout=_remaining(deadline))
            connection.sock = sock
            sock.settimeout(_remaining(deadline))
            connection.request("GET", target, headers={"Accept": "application/pkix-cert, application/pkcs7-mime, */*", "Connection": "close"})
            return connection, connection.getresponse()
        except RecoveryDeadline:
            if connection is not None:
                connection.close()
            if sock is not None:
                sock.close()
            raise
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
            if connection is not None:
                connection.close()
            if sock is not None:
                sock.close()
    raise RecoveryError("issuer connection failed") from last_error


def _fetch_issuer(url: str, deadline: float) -> bytes:
    """AIA often uses HTTP; the bytes are untrusted and validated cryptographically.

    Pin each public address, revalidate every redirect, no proxies, no cookies,
    no credentials or source URL. The download cap also covers chunked bodies.
    """
    for _ in range(MAX_REDIRECTS + 1):
        connection, response = _open_pinned_issuer(url, deadline)
        try:
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise RecoveryError("issuer redirect without target")
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status != 200:
                raise RecoveryError("issuer HTTP request failed")
            length = response.getheader("Content-Length")
            if length and (not length.isdigit() or int(length) > MAX_ISSUER_BYTES):
                raise RecoveryError("issuer response too large or invalid")
            chunks = bytearray()
            while True:
                _remaining(deadline)
                chunk = response.read1(min(65536, MAX_ISSUER_BYTES + 1 - len(chunks)))
                if not chunk:
                    return bytes(chunks)
                chunks.extend(chunk)
                if len(chunks) > MAX_ISSUER_BYTES:
                    raise RecoveryError("issuer response too large")
        except (ValueError, OSError, http.client.HTTPException) as exc:
            raise RecoveryError("issuer body could not be read") from exc
        finally:
            response.close()
            connection.close()
    raise RecoveryError("too many issuer redirects")


def _parse_certificates(raw: bytes) -> list[x509.Certificate]:
    if not raw or len(raw) > MAX_ISSUER_BYTES:
        return []
    try:
        pems = _PEER_CERT_RE.findall(raw)
        if pems:
            if len(pems) > MAX_CERTIFICATES:
                return []
            return [x509.load_pem_x509_certificate(pem) for pem in pems]
        try:
            return [x509.load_der_x509_certificate(raw)]
        except ValueError:
            if b"-----BEGIN PKCS7-----" in raw:
                certs = pkcs7.load_pem_pkcs7_certificates(raw)
            else:
                certs = pkcs7.load_der_pkcs7_certificates(raw)
            return certs if len(certs) <= MAX_CERTIFICATES else []
    except (ValueError, TypeError):
        return []


def _bounded_probe_output(args: list[str], deadline: float) -> bytes:
    """Capture only a bounded certificate transcript; always reap OpenSSL."""
    limit = time.monotonic() + _remaining(deadline)
    process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    result = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                if not selector.select(_remaining(limit)):
                    raise RecoveryDeadline("certificate probe timed out")
                block = os.read(process.stdout.fileno(), min(65536, MAX_ISSUER_BYTES + 1 - len(result)))
                if not block:
                    break
                result.extend(block)
                if len(result) > MAX_ISSUER_BYTES:
                    raise RecoveryError("certificate transcript too large")
        return bytes(result)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()


def _probe_peer(host: str, port: int, deadline: float) -> list[x509.Certificate]:
    """Observe public certificate chain only; no HTTP data is transmitted."""
    args = ["openssl", "s_client", "-showcerts", "-servername", host]
    for ip in _public_addresses(host, port):
        address = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        try:
            certs = _parse_certificates(_bounded_probe_output(args + ["-connect", address], deadline))
        except RecoveryDeadline:
            raise
        except (OSError, RecoveryError):
            continue
        if certs:
            return certs
    raise RecoveryError("could not obtain peer certificate chain")


def _fingerprint(cert: x509.Certificate) -> bytes:
    return cert.fingerprint(hashes.SHA256())


def _pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _is_issuer(child: x509.Certificate, candidate: x509.Certificate) -> bool:
    # Never add a self-issued root or unrelated cert to the retry context.
    if candidate.subject == candidate.issuer or candidate.subject != child.issuer:
        return False
    try:
        if not candidate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            return False
        child.verify_directly_issued_by(candidate)
        return True
    except (ValueError, TypeError, x509.ExtensionNotFound, InvalidSignature, UnsupportedAlgorithm):
        return False


def _aia_urls(cert: x509.Certificate) -> list[str]:
    try:
        access = cert.extensions.get_extension_for_class(x509.AuthorityInformationAccess).value
    except x509.ExtensionNotFound:
        return []
    return [entry.access_location.value for entry in access
            if entry.access_method == AuthorityInformationAccessOID.CA_ISSUERS
            and isinstance(entry.access_location, x509.UniformResourceIdentifier)]


def _verify_to_system_roots(leaf: x509.Certificate, chain: list[x509.Certificate],
                            host: str, deadline: float) -> bool:
    # Intermediate objects must be in the untrusted chain, not the original
    # CA store. The independent verification also checks host, time, purpose,
    # signatures and constraints. No -partial_chain or -no_check_time.
    with tempfile.TemporaryDirectory(prefix="tls-aia-") as directory:
        p = Path(directory)
        (p / "leaf.pem").write_bytes(_pem(leaf))
        args = ["openssl", "verify", "-purpose", "sslserver"]
        try:
            ipaddress.ip_address(host)
            args += ["-verify_ip", host]
        except ValueError:
            args += ["-verify_hostname", host]
        if chain:
            (p / "chain.pem").write_bytes(b"".join(_pem(c) for c in chain))
            args += ["-untrusted", str(p / "chain.pem")]
        args.append(str(p / "leaf.pem"))
        try:
            result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=_remaining(deadline), check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RecoveryError("unable to verify recovered chain") from exc
        return result.returncode == 0


def recover_context(url: str) -> ssl.SSLContext:
    """Return a per-request context only after building a verified public chain."""
    if _proxy_configured():
        raise RecoveryError("TLS recovery does not bypass configured proxies")
    with _wall_clock(RECOVERY_TIMEOUT):
        return _recover_context(url)


def _recover_context(url: str) -> ssl.SSLContext:
    _, host, port = _url_parts(url)
    deadline = time.monotonic() + RECOVERY_TIMEOUT
    peer = _probe_peer(host, port, deadline)
    leaf = peer[0]
    pool = {_fingerprint(cert): cert for cert in peer[1:]}
    requested: set[str] = set()
    queue = deque([((), False)])
    seen = set()
    states = 0
    while queue and states < MAX_CHAIN_STATES:
        _remaining(deadline)
        chain, fetch_only = queue.popleft()
        used = {_fingerprint(leaf), *(_fingerprint(cert) for cert in chain)}
        key = (tuple(_fingerprint(cert) for cert in chain), fetch_only)
        if key in seen or len(chain) >= MAX_CERTIFICATES:
            continue
        seen.add(key)
        states += 1
        child = chain[-1] if chain else leaf
        if not fetch_only and _verify_to_system_roots(leaf, list(chain), host, deadline):
            if not chain:
                raise RecoveryError("no missing intermediate was established")
            context = _strict_context()
            context.load_verify_locations(cadata=b"".join(_pem(c) for c in chain).decode("ascii"))
            return context
        matches = [cert for fingerprint, cert in pool.items()
                   if fingerprint not in used and _is_issuer(child, cert)]
        if matches and not fetch_only:
            # Try server-provided/cached paths first. If none succeeds, AIA
            # can supply an alternative cross-sign for the same issuer key.
            queue.extend((chain + (cert,), False) for cert in matches)
            queue.append((chain, True))
            continue
        for uri in _aia_urls(child):
            if uri in requested or len(requested) >= MAX_ISSUER_REQUESTS or len(uri) > 2048:
                continue
            requested.add(uri)
            try:
                candidates = _parse_certificates(_fetch_issuer(uri, deadline))
            except RecoveryDeadline:
                raise
            except (RecoveryError, OSError, ValueError):
                continue
            for candidate in candidates:
                pool.setdefault(_fingerprint(candidate), candidate)
        queue.extend((chain + (cert,), False) for fingerprint, cert in pool.items()
                     if fingerprint not in used and _is_issuer(child, cert))
    raise RecoveryError("no complete trusted chain could be recovered")


def _missing_issuer(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, ssl.SSLCertVerificationError) and reason.verify_code in MISSING_ISSUER_CODES


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect only to a DNS answer validated as public, retaining TLS SNI."""
    def connect(self):
        if self._tunnel_host:
            raise RecoveryError("proxy tunnel is not supported for recovery")
        last_error = None
        for ip in _public_addresses(self.host, self.port):
            raw = None
            try:
                raw = socket.create_connection((ip, self.port), self.timeout, self.source_address)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except RecoveryDeadline:
                if raw is not None:
                    raw.close()
                raise
            except (OSError, ssl.SSLError) as exc:
                last_error = exc
                if raw is not None:
                    raw.close()
                # A cert error belongs to that TLS peer; do not mask it by
                # silently selecting a different address or certificate.
                if isinstance(exc, ssl.SSLCertVerificationError):
                    raise
        raise OSError("public TLS connection failed") from last_error


class RecoveryHTTPSHandler(urllib.request.HTTPSHandler):
    """Preserve ordinary urllib behavior; retry only the failed TLS request."""
    def __init__(self, *, public_only: bool = False):
        super().__init__()
        self.public_only = public_only
        self.recovery_active = False
        self.recoveries = 0

    def https_open(self, req):
        proxied = req.has_proxy() or getattr(req, "_tunnel_host", None)
        guarded = self.public_only or self.recovery_active
        if guarded and (proxied or _proxy_configured()):
            raise urllib.error.URLError("TLS recovery does not bypass configured proxies")
        try:
            if guarded:
                with _wall_clock(60):
                    return self.do_open(_PinnedHTTPSConnection, req, context=self._context)
            return super().https_open(req)
        except urllib.error.URLError as original:
            if not _missing_issuer(original) or proxied or _proxy_configured():
                raise
            with _wall_clock(RECOVERY_TIMEOUT):
                try:
                    context = recover_context(req.full_url)
                except RecoveryDeadline:
                    raise
                except (RecoveryError, OSError, ValueError, ssl.SSLError):
                    raise original from None
                # Retry the same TLS request; the HTTP body was not sent on
                # the failed handshake. Pin its address and validate SNI.
                self.recovery_active = True
                response = self.do_open(_PinnedHTTPSConnection, req, context=context)
                self.recoveries += 1
                return response


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        if self._tunnel_host:
            raise RecoveryError("proxy tunnel is not supported for recovery")
        last_error = None
        for ip in _public_addresses(self.host, self.port):
            try:
                self.sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
                return
            except OSError as exc:
                last_error = exc
        raise OSError("public HTTP connection failed") from last_error


class _ResolverHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, recovery: RecoveryHTTPSHandler):
        super().__init__()
        self.recovery = recovery

    def http_open(self, req):
        if self.recovery.recovery_active:
            raise RecoveryError("HTTP is not permitted after TLS recovery")
        return super().http_open(req)


class _ResolverRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, recovery: RecoveryHTTPSHandler):
        super().__init__()
        self.recovery = recovery

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.recovery.recovery_active:
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        try:
            _, host, port = _url_parts(newurl)
            _public_addresses(host, port)
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        finally:
            # urllib otherwise buffers the entire discarded redirect body.
            fp.close()


def resolver_handlers():
    recovery = RecoveryHTTPSHandler()
    return [recovery, _ResolverHTTPHandler(recovery), _ResolverRedirectHandler(recovery)]


class _DirectHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        if req.has_proxy() or getattr(req, "_tunnel_host", None) or _proxy_configured():
            raise urllib.error.URLError("TLS recovery does not bypass configured proxies")
        return self.do_open(_PinnedHTTPConnection, req)


class _DirectRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 10
    max_repeats = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not let a HEAD probe turn into a GET on redirect, and do not
        # downgrade HTTPS during recovery. Ordinary curl path is unchanged.
        try:
            target, host, port = _url_parts(newurl, allow_http=True)
            if req.type == "https" and target.scheme.lower() != "https":
                raise RecoveryError("HTTPS downgrade is not permitted during recovery")
            _public_addresses(host, port)
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None and req.get_method() == "HEAD":
                redirected.method = "HEAD"
            return redirected
        finally:
            # Close before urllib's redirect handler attempts its eager read.
            fp.close()


def _write_headers(response, target):
    status = response.getcode()
    reason = str(response.reason).replace("\r", " ").replace("\n", " ")
    target.write(f"HTTP/1.1 {status} {reason}\r\n")
    for key, value in response.headers.items():
        clean = str(value).replace("\r", " ").replace("\n", " ")
        target.write(f"{key}: {clean}\r\n")
    target.write("\r\n")


def direct_retry(mode: str, url: str, referer: str, headers_path: str, output_path: str) -> int:
    """Fallback only. Original curl commands retain normal success semantics."""
    _, host, port = _url_parts(url, allow_http=True)
    _public_addresses(host, port)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
               "Accept-Language": "en-US,en;q=0.9", "Accept": "*/*" if mode == "head" else "application/octet-stream,*/*"}
    if referer:
        headers["Referer"] = referer
    recovery = RecoveryHTTPSHandler(public_only=True)
    opener = urllib.request.build_opener(recovery, _DirectHTTPHandler(), _DirectRedirectHandler())
    req = urllib.request.Request(url, headers=headers, method="HEAD" if mode == "head" else "GET")
    if mode == "head":
        with opener.open(req, timeout=20) as response:
            _url_parts(response.geturl())  # TLS retry must end on verified HTTPS.
            _write_headers(response, sys.stdout)
        print("TLS_CHAIN_RESULT=" + ("recovered" if recovery.recoveries else "verified_retry"), file=sys.stderr)
        return 0
    deadline = time.monotonic() + 21600
    destination = Path(output_path)
    partial_path = None
    try:
        with opener.open(req, timeout=20) as response:
            _url_parts(response.geturl())  # Reject plaintext replay results.
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".tls-download-", delete=False) as file:
                partial_path = Path(file.name)
                while True:
                    if time.monotonic() > deadline:
                        raise RecoveryError("download deadline elapsed")
                    block = response.read1(1024 * 1024)
                    if not block:
                        break
                    file.write(block)
                if response.headers.get("Content-Length", "").isdigit() and file.tell() != int(response.headers["Content-Length"]):
                    raise RecoveryError("incomplete download")
            with open(headers_path, "w", encoding="utf-8", newline="") as out:
                _write_headers(response, out)
            os.replace(partial_path, destination)
            partial_path = None
        print("TLS_CHAIN_RESULT=" + ("recovered" if recovery.recoveries else "verified_retry"), file=sys.stderr)
        return 0
    finally:
        if partial_path is not None:
            partial_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("head", "get"))
    parser.add_argument("url")
    parser.add_argument("referer")
    parser.add_argument("headers_path")
    parser.add_argument("output_path")
    args = parser.parse_args()
    try:
        with _wall_clock(60 if args.mode == "head" else 21600):
            if not _curl_policy_compatible():
                print("TLS_CHAIN_RECOVERY=skipped_policy", file=sys.stderr)
                return 60
            return direct_retry(args.mode, args.url, args.referer, args.headers_path, args.output_path)
    except (RecoveryError, urllib.error.URLError, OSError, http.client.HTTPException, ValueError, ssl.SSLError):
        # Never print untrusted URLs or certificates (may contain tokens).
        print("TLS_CHAIN_RECOVERY=failed", file=sys.stderr)
        return 60


if __name__ == "__main__":
    raise SystemExit(main())
