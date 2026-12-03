"""Local transport fixtures. No public requests leave the test process."""
from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.fixture()
def local_tls(tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl is needed to generate a temporary TLS fixture certificate")
    cert, key = tmp_path / "test-ca.pem", tmp_path / "test-key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return tls, cert


def serve(handler, tls=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    if tls:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_direct_tls_uses_operator_ca_bundle(home, local_tls, monkeypatch):
    from webdig import fetch

    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"Trusted fixture"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    tls, cert = local_tls
    server = serve(Origin, tls)
    try:
        url = f"https://localhost:{server.server_port}/"
        for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE"):
            monkeypatch.delenv(name, raising=False)
        assert fetch.fetch(url, transport="http", wayback=False).error == "SSLError"
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert))
        assert fetch.fetch(url, transport="http", wayback=False).body == b"Trusted fixture"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("encrypted", [False, True])
def test_public_proxy_pins_upstream_connect_and_forwards_http_post(home, local_tls, monkeypatch, encrypted):
    from webdig import config, fetch, public_proxy

    received = []

    class Upstream(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            received.append(self.path)
            self.send_response(200)
            self.end_headers()
            received.append(self.rfile.readline().strip())
            headers = {}
            for line in iter(self.rfile.readline, b"\r\n"):
                if not line:
                    return
                key, _, value = line.partition(b":")
                headers[key.lower()] = value.strip()
            received.append(headers[b"host"])
            body = self.rfile.read(int(headers[b"content-length"]))
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)

    tls, cert = local_tls
    upstream = serve(Upstream, tls if encrypted else None)
    cfg = config.load()["fetch"]
    cfg["allow_private_hosts"] = False
    cfg["ca_bundle"] = str(cert)
    monkeypatch.setenv("HTTP_PROXY", f"{'https' if encrypted else 'http'}://localhost:{upstream.server_port}")
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.delenv("no_proxy", raising=False)
    try:
        result = fetch.fetch("http://93.184.215.14/search?q=one", method="POST", data={"term": "paper"},
                             transport="http", wayback=False)
        assert result.ok and result.body == b"term=paper"
        assert received == ["93.184.215.14:80", b"POST /search?q=one HTTP/1.1", b"93.184.215.14"]
        import requests
        with requests.Session() as session:
            session.trust_env = False
            bypass = session.post("http://127.0.0.1/", data={"term": "paper"}, proxies={"http": public_proxy.endpoint()})
        assert bypass.status_code == 403 and len(received) == 3
    finally:
        public_proxy.close()
        upstream.shutdown()
        upstream.server_close()


def test_answer_reports_unreachable_local_model_without_traceback(home):
    from webdig import ops, store
    from webdig.document import Block, Doc

    rid = store.new_run("What did the fixture find?", "agent", 30)
    store.add_claim(rid, "Fixture result")
    doc = Doc("https://example.org/fixture", blocks=[Block(0, "para", "The fixture counted 27 records.")])
    store.save_doc(doc, rid, "primary")
    ops.evidence_add(rid, 1, doc.id, 0)
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        port = unavailable.getsockname()[1]
        result = subprocess.run(
            [sys.executable, "-m", "webdig.cli", "answer", rid, "--model-name", "fixture",
             "--model-url", f"http://127.0.0.1:{port}/v1", "--json"],
            capture_output=True, text=True, timeout=10,
        )
    assert result.returncode == 1
    assert "Could not reach the local model endpoint" in result.stdout
    assert "Traceback" not in result.stderr
