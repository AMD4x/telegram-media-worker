"""Isolated TLS fixtures; no external hosts or credentials required."""
import contextlib
from datetime import datetime, timedelta, timezone
import http.server
import io
import signal
import os
from pathlib import Path
import ssl
import subprocess
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import AuthorityInformationAccessOID, ExtendedKeyUsageOID, NameOID

sys.path.insert(0, str(Path(__file__).parent))
import tls_recovery as tls


def make_cert(name, key, issuer, issuer_key, ca, *, aia=None, expired=False):
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    builder = (x509.CertificateBuilder().subject_name(subject)
               .issuer_name(issuer.subject if issuer else subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=3))
               .not_valid_after(now - timedelta(days=1) if expired else now + timedelta(days=30))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if not ca:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
    if aia:
        builder = builder.add_extension(x509.AuthorityInformationAccess([x509.AccessDescription(
            AuthorityInformationAccessOID.CA_ISSUERS, x509.UniformResourceIdentifier(aia))]), False)
    return builder.sign(issuer_key or key, hashes.SHA256())


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_HEAD(self):
        self.server.methods.append(self.command)
        if self.path in ("/redirect", "/downgrade", "/private"):
            self.send_response(302)
            target={"/redirect":"/file","/downgrade":"http://127.0.0.1/private","/private":"https://127.0.0.1/private"}[self.path]
            self.send_header("Location", target)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", "4")
        self.end_headers()

    def do_GET(self):
        self.server.methods.append(self.command)
        if self.path in ("/redirect", "/downgrade", "/private"):
            self.send_response(302)
            target={"/redirect":"/file","/downgrade":"http://127.0.0.1/private","/private":"https://127.0.0.1/private"}[self.path]
            self.send_header("Location", target)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", "4")
        self.end_headers()
        self.wfile.write(b"test")


@contextlib.contextmanager
def server(directory, leaf, key, chain=()):
    cert_path, key_path = directory / "server.pem", directory / "server.key"
    cert_path.write_bytes(tls._pem(leaf) + b"".join(tls._pem(cert) for cert in chain))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.methods = []
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv, f"https://localhost:{srv.server_port}/file"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


class TLSRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.root = make_cert("Trusted fixture root", cls.root_key, None, None, True)
        cls.inter_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.inter = make_cert("Fixture intermediate", cls.inter_key, cls.root, cls.root_key, True)
        cls.leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.leaf = make_cert("localhost", cls.leaf_key, cls.inter, cls.inter_key, False,
                             aia="http://issuer.example/ca.crt")
        cls.expired = make_cert("localhost", cls.leaf_key, cls.inter, cls.inter_key, False,
                                aia="http://issuer.example/ca.crt", expired=True)
        cls.other_host = make_cert("wrong.example", cls.leaf_key, cls.inter, cls.inter_key, False,
                                   aia="http://issuer.example/ca.crt")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        root = self.path / "root.pem"
        root.write_bytes(tls._pem(self.root))
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"SSL_CERT_FILE": str(root), "SSL_CERT_DIR": str(self.path / "nonexistent"),
                                "NO_PROXY": "*", "no_proxy": "*", "HTTPS_PROXY": "", "HTTP_PROXY": "",
                                "ALL_PROXY": "", "https_proxy": "", "http_proxy": "", "all_proxy": ""}).start()

    def recover(self, peer, host="localhost", issuer=None):
        with patch.object(tls, "_probe_peer", return_value=peer), patch.object(
                tls, "_fetch_issuer", return_value=tls._pem(issuer or self.inter)):
            return tls.recover_context(f"https://{host}/fixture")

    def test_missing_intermediate_recovered(self):
        self.assertFalse(tls._verify_to_system_roots(self.leaf, [], "localhost", time.monotonic()+10))
        self.assertTrue(tls._verify_to_system_roots(self.leaf, [self.inter], "localhost", time.monotonic()+10))
        context = self.recover([self.leaf])
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertFalse(context.verify_flags & getattr(ssl,"VERIFY_X509_PARTIAL_CHAIN",0))

    def test_unrelated_candidate_rejected(self):
        with self.assertRaises(tls.RecoveryError):
            self.recover([self.leaf], issuer=self.root)

    def test_wrong_hostname_rejected(self):
        with self.assertRaises(tls.RecoveryError):
            self.recover([self.other_host])

    def test_expired_leaf_rejected(self):
        with self.assertRaises(tls.RecoveryError):
            self.recover([self.expired])

    def test_untrusted_root_rejected(self):
        foreign_key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        foreign_root = make_cert("Untrusted fixture root", foreign_key, None,None,True)
        foreign_inter = make_cert("Untrusted intermediate", self.inter_key, foreign_root,foreign_key,True)
        leaf = make_cert("localhost",self.leaf_key,foreign_inter,self.inter_key,False,aia="http://issuer.example/ca.crt")
        with self.assertRaises(tls.RecoveryError):
            self.recover([leaf],issuer=foreign_inter)

    def test_private_issuer_rejected(self):
        with self.assertRaises(tls.RecoveryError):
            tls._fetch_issuer("http://127.0.0.1/cert", time.monotonic()+5)
        with self.assertRaises(tls.RecoveryError):
            tls._fetch_issuer("http://user:pass@issuer.example/cert",time.monotonic()+5)
        with self.assertRaises(tls.RecoveryError):
            tls._fetch_issuer("http://issuer.example:1234/cert",time.monotonic()+5)

    def test_mixed_dns_rejected(self):
        with patch.object(tls.socket,"getaddrinfo",return_value=[(0,0,0,"",("8.8.8.8",80)),(0,0,0,"",("127.0.0.1",80))]):
            with self.assertRaises(tls.RecoveryError):
                tls._public_addresses("issuer.example",80)

    def test_normal_connection_does_not_recover(self):
        with server(self.path,self.leaf,self.leaf_key,[self.inter]) as (srv,url):
            with patch.object(tls,"recover_context") as mocked:
                opener=urllib.request.build_opener(tls.RecoveryHTTPSHandler())
                with opener.open(url,timeout=3) as resp:
                    self.assertEqual(resp.read(),b"test")
                mocked.assert_not_called()
                self.assertEqual(srv.methods,["GET"])

    def test_missing_intermediate_real_handshake_and_stream(self):
        with server(self.path,self.leaf,self.leaf_key) as (srv,url):
            with self.assertRaises(urllib.error.URLError) as original:
                urllib.request.urlopen(url,timeout=3)
            self.assertTrue(tls._missing_issuer(original.exception))
            # Allow the loopback fixture only in this test, keeping production's
            # public-only address validation intact. Real openssl probe and TLS
            # handshake are exercised; issuer HTTP content is isolated/mocked.
            with patch.object(tls,"_public_addresses",return_value=["127.0.0.1"]), patch.object(
                tls,"_fetch_issuer",return_value=tls._pem(self.inter)):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(tls.direct_retry("head",url,"","",""),0)
                self.assertIn("Content-Length: 4",out.getvalue())
                output, headers=self.path/"download.bin", self.path/"headers.txt"
                self.assertEqual(tls.direct_retry("get",url,"",str(headers),str(output)),0)
                self.assertEqual(output.read_bytes(),b"test")
                self.assertIn("Content-Type: application/octet-stream",headers.read_text())
                self.assertEqual(srv.methods,["HEAD","GET"])
                self.assertEqual(tls.direct_retry("get",url.replace("/file","/redirect"),"",str(headers),str(output)),0)
                self.assertEqual(output.read_bytes(),b"test")
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(tls.direct_retry("head",url.replace("/file","/redirect"),"","",""),0)
                self.assertEqual(srv.methods[-2:],["HEAD","HEAD"])
                self.assertIn("Content-Length: 4", out.getvalue())

    def test_cross_signed_alternate_path(self):
        foreign_key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        foreign_root = make_cert("Foreign root",foreign_key,None,None,True)
        foreign_inter = make_cert("Fixture intermediate",self.inter_key,foreign_root,foreign_key,True)
        with patch.object(tls,"_probe_peer",return_value=[self.leaf,foreign_inter]), patch.object(
                tls,"_fetch_issuer",return_value=tls._pem(self.inter)) as fetch:
            context=tls.recover_context("https://localhost/fixture")
            self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED)
            fetch.assert_called()

    def test_http_issuer_download_pinned_and_redirect(self):
        issuer_bytes=self.inter.public_bytes(serialization.Encoding.DER)
        observed=[]
        class IssuerHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*_args): pass
            def do_GET(self):
                observed.append((self.path,self.headers.get("Host"),self.headers.get("Referer"),self.headers.get("Cookie")))
                if self.path=="/redirect":
                    self.send_response(302); self.send_header("Location","/issuer.crt"); self.end_headers(); return
                if self.path=="/private":
                    self.send_response(302); self.send_header("Location","http://127.0.0.1/issuer.crt"); self.end_headers(); return
                if self.path=="/big":
                    self.send_response(200); self.send_header("Content-Length",str(tls.MAX_ISSUER_BYTES+1)); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Length",str(len(issuer_bytes))); self.end_headers();self.wfile.write(issuer_bytes)
        srv=http.server.ThreadingHTTPServer(("127.0.0.1",0),IssuerHandler)
        t=threading.Thread(target=srv.serve_forever,daemon=True);t.start()
        actual_connect=socket.create_connection
        def public(host,port):
            if host!="issuer.example": raise tls.RecoveryError("non-public network target")
            self.assertEqual(port,80);return ["8.8.8.8"]
        def pinned(address,timeout=None,*args):
            self.assertEqual(address,("8.8.8.8",80));return actual_connect(("127.0.0.1",srv.server_port),timeout,*args)
        try:
            with patch.object(tls,"_public_addresses",side_effect=public),patch.object(tls.socket,"create_connection",side_effect=pinned):
                base="http://issuer.example"
                self.assertEqual(tls._fetch_issuer(base+"/redirect",time.monotonic()+5),issuer_bytes)
                self.assertEqual(tls._parse_certificates(issuer_bytes)[0],self.inter)
                with self.assertRaises(tls.RecoveryError): tls._fetch_issuer(base+"/private",time.monotonic()+5)
                with self.assertRaises(tls.RecoveryError): tls._fetch_issuer(base+"/big",time.monotonic()+5)
                self.assertTrue(all(host=="issuer.example" and referer is None and cookie is None for _,host,referer,cookie in observed))
        finally:
            srv.shutdown();srv.server_close();t.join(timeout=2)

    def test_address_platform_and_ipv6_transition_blocked(self):
        for address in ("127.0.0.1", "169.254.169.254", "168.63.129.16", "192.0.0.9",
                        "::ffff:8.8.8.8", "64:ff9b::a00:1", "64:ff9b:1::1", "2002:a00:1::1", "2001::1"):
            with self.subTest(address=address): self.assertFalse(tls._is_public_address(address))
        self.assertTrue(tls._is_public_address("8.8.8.8"))
        self.assertTrue(tls._is_public_address("2606:4700:4700::1111"))

    def test_curl_policy_override_declined_without_network(self):
        for key,value in (("CURL_CA_BUNDLE", "/custom/ca.pem"),("SSL_CERT_FILE","/custom/ca.pem"),
                          ("SSL_CERT_DIR","/custom/ca"),("HTTPS_PROXY","http://proxy.example:8080")):
            with self.subTest(key=key), patch.dict(os.environ,{key:value},clear=True), patch.object(tls.subprocess,"run") as run:
                self.assertFalse(tls._curl_policy_compatible());run.assert_not_called()
        with patch.dict(os.environ,{"CURL_HOME":str(self.path)},clear=True):
            (self.path/".curlrc").write_text("cacert = /custom/ca.pem")
            with patch.object(tls.subprocess,"run") as run:
                self.assertFalse(tls._curl_policy_compatible());run.assert_not_called()
        with patch.dict(os.environ,{},clear=True),patch.object(tls.Path,"home",return_value=self.path),patch("pwd.getpwuid",return_value=type("User",(),{"pw_dir":str(self.path)})()):
            (self.path/".curlrc").unlink()
            with patch.object(tls.os.path,"samefile",return_value=True),patch.object(tls.ssl,"get_default_verify_paths",return_value=type("Paths",(),{"cafile":"/ca","capath":"/capath"})()),patch.object(tls.subprocess,"run",return_value=subprocess.CompletedProcess([],0,stdout="curl 8.0 libcurl/8.0 OpenSSL/3.0")):
                self.assertTrue(tls._curl_policy_compatible())

    def test_proxy_for_other_hop_declines_recovery(self):
        with patch.dict(os.environ,{"HTTPS_PROXY":"http://proxy.example:8080","NO_PROXY":"localhost"},clear=True),patch.object(tls,"_probe_peer") as probe:
            with self.assertRaises(tls.RecoveryError): tls.recover_context("https://localhost/")
            probe.assert_not_called()

    def test_wall_clock_nested_and_probe_output_cap(self):
        previous=signal.getsignal(signal.SIGALRM)
        start=time.monotonic()
        with self.assertRaises(tls.RecoveryDeadline):
            with tls._wall_clock(.05):
                with tls._wall_clock(2): time.sleep(2)
        self.assertLess(time.monotonic()-start,1)
        self.assertEqual(signal.getsignal(signal.SIGALRM),previous)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL),(0.0,0.0))
        with patch.object(tls,"MAX_ISSUER_BYTES",64):
            with self.assertRaises(tls.RecoveryError):
                tls._bounded_probe_output([sys.executable,"-c","print('x'*10000)"],time.monotonic()+2)
            self.assertEqual(tls._bounded_probe_output([sys.executable,"-c","print('ok',end='')"],time.monotonic()+2),b"ok")

    def test_resolver_recovered_redirects_guarded_before_connect(self):
        with server(self.path,self.leaf,self.leaf_key) as (srv,url):
            def addresses(host,port):
                if host!="localhost": raise tls.RecoveryError("non-public target")
                return ["127.0.0.1"]
            with patch.object(tls,"_public_addresses",side_effect=addresses),patch.object(tls,"_fetch_issuer",return_value=tls._pem(self.inter)):
                for target in ("/downgrade","/private"):
                    opener=urllib.request.build_opener(*tls.resolver_handlers())
                    prior=len(srv.methods)
                    with self.assertRaises(tls.RecoveryError): opener.open(url.replace("/file",target),timeout=3)
                    self.assertEqual(srv.methods[prior:],["GET"])
                opener=urllib.request.build_opener(*tls.resolver_handlers())
                with opener.open(url.replace("/file","/redirect"),timeout=3) as response:
                    self.assertEqual(response.read(),b"test")
                with self.assertRaises(tls.RecoveryError): opener.open("http://127.0.0.1/",timeout=3)

    def test_guarded_redirect_discards_body_before_urllib_read(self):
        recovery=tls.RecoveryHTTPSHandler(); recovery.recovery_active=True
        for handler in (tls._ResolverRedirectHandler(recovery),tls._DirectRedirectHandler()):
            closed=[]
            fp=Mock()
            fp.close.side_effect=lambda:closed.append(True)
            def read(*_args):
                self.assertTrue(closed,"redirect body was read before it was closed")
                return b""
            fp.read.side_effect=read
            request=urllib.request.Request("https://example.test/start");request.timeout=3
            handler.parent=Mock();sentinel=object();handler.parent.open.return_value=sentinel
            with patch.object(tls,"_public_addresses",return_value=["8.8.8.8"]):
                result=handler.http_error_302(request,fp,302,"Found",{"location":"https://example.test/target"})
            self.assertIs(result,sentinel);self.assertTrue(closed)

    def test_direct_retry_rejects_plaintext_final_response(self):
        response=Mock();response.geturl.return_value="http://example.test/file"
        opener=Mock();opener.open.return_value.__enter__=Mock(return_value=response);opener.open.return_value.__exit__=Mock(return_value=False)
        with patch.object(tls,"_public_addresses",return_value=["8.8.8.8"]),patch.object(tls.urllib.request,"build_opener",return_value=opener):
            for mode in ("head","get"):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    with self.assertRaises(tls.RecoveryError): tls.direct_retry(mode,"http://example.test/file","",str(self.path/"headers"),str(self.path/"output"))
                self.assertEqual(output.getvalue(),"")
            response.read1.assert_not_called()
            self.assertFalse((self.path/"output").exists())

    def test_wrong_hostname_does_not_trigger_recovery_when_chain_complete(self):
        with server(self.path,self.other_host,self.leaf_key,[self.inter]) as (_srv,url):
            with patch.object(tls,"recover_context") as mocked:
                opener=urllib.request.build_opener(tls.RecoveryHTTPSHandler())
                with self.assertRaises(urllib.error.URLError): opener.open(url,timeout=3)
                mocked.assert_not_called()

    def test_expired_does_not_trigger_recovery_when_chain_complete(self):
        with server(self.path,self.expired,self.leaf_key,[self.inter]) as (_srv,url):
            with patch.object(tls,"recover_context") as mocked:
                with self.assertRaises(urllib.error.URLError):
                    urllib.request.build_opener(tls.RecoveryHTTPSHandler()).open(url,timeout=3)
                mocked.assert_not_called()


if __name__ == "__main__":
    unittest.main()
