"""Loopback proxy that validates and pins public DNS destinations before connecting."""
from __future__ import annotations

import atexit
import base64
import os
import select
import socket
import ssl
import threading
import time
from http.client import HTTPException, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from . import config
from .safety import check_url, public_addresses

_server: ThreadingHTTPServer | None = None
_lock = threading.Lock()
_tor_servers = {}


def ca_bundle() -> str:
    return (config.load()["fetch"]["ca_bundle"] or os.environ.get("REQUESTS_CA_BUNDLE")
            or os.environ.get("CURL_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE") or "")


def _proxy_url(host: str, scheme: str) -> str:
    explicit = config.load()["fetch"]["upstream_proxy"]
    if explicit:
        return explicit
    if proxy_bypass(host):
        return ""
    proxies = getproxies()
    return proxies.get(scheme) or proxies.get("all") or ""


def _authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _proxy_tunnel(proxy_url: str, address: tuple) -> socket.socket:
    if "://" not in proxy_url:
        proxy_url = "http://" + proxy_url
    proxy = urlsplit(proxy_url)
    if proxy.scheme not in ("http", "https") or not proxy.hostname or proxy.path not in ("", "/") or proxy.query or proxy.fragment:
        raise OSError("Expected an HTTP or HTTPS upstream proxy URL")
    connection = socket.create_connection((proxy.hostname, proxy.port or (443 if proxy.scheme == "https" else 80)), timeout=6)
    try:
        if proxy.scheme == "https":
            bundle = ca_bundle()
            tls = ssl.create_default_context(
                cafile=bundle if bundle and not os.path.isdir(bundle) else None,
                capath=bundle if os.path.isdir(bundle) else None,
            )
            connection = tls.wrap_socket(connection, server_hostname=proxy.hostname)
        authority = _authority(address[0], address[1])
        headers = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
        if proxy.username is not None:
            credentials = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode()
            headers.append("Proxy-Authorization: Basic " + base64.b64encode(credentials).decode("ascii"))
        connection.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        with HTTPResponse(connection, method="CONNECT") as response:
            response.begin()
            if not 200 <= response.status < 300:
                raise OSError(f"Upstream proxy refused the public CONNECT tunnel (HTTP {response.status})")
        return connection
    except (OSError, HTTPException, ValueError):
        connection.close()
        raise


def _connect(host: str, port: int, scheme: str, tor_port=None) -> socket.socket:
    error = None
    for family, address in public_addresses(host, port):
        upstream = None
        try:
            if tor_port:
                # The local SOCKS listener receives only an already-validated numeric IP.
                import socks
                return socks.create_connection((address[0], port), timeout=6,
                    proxy_type=socks.SOCKS5, proxy_addr="127.0.0.1", proxy_port=tor_port, proxy_rdns=False)
            if proxy := _proxy_url(host, scheme):
                return _proxy_tunnel(proxy, address)
            upstream = socket.socket(family, socket.SOCK_STREAM)
            upstream.settimeout(6)
            upstream.connect(address)
            return upstream
        except (OSError, HTTPException, ValueError) as exc:
            error = exc
            if upstream is not None:
                upstream.close()
    raise OSError("Could not connect to a public address") from error


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *_args):
        pass

    def _relay(self, upstream: socket.socket) -> None:
        sockets = [self.connection, upstream]
        deadline = time.monotonic() + 60
        remaining = 64 * 1024 * 1024
        while time.monotonic() < deadline and remaining > 0:
            if isinstance(upstream, ssl.SSLSocket) and upstream.pending():
                ready = [upstream]
            else:
                ready, _, _ = select.select(sockets, [], [], 2)
            for source in ready:
                data = source.recv(min(remaining, 65536))
                if not data:
                    return
                remaining -= len(data)
                other = upstream if source is self.connection else self.connection
                other.sendall(data)

    def do_CONNECT(self) -> None:
        self.close_connection = True
        try:
            check_url("https://" + self.path, resolve=False)
            parsed = urlsplit("//" + self.path)
            if parsed.path or parsed.query or parsed.fragment or parsed.port is None:
                raise ValueError("Invalid CONNECT authority")
            upstream = _connect(parsed.hostname or "", parsed.port, "https", getattr(self.server, "tor_port", None))
        except ValueError:
            self.send_error(403, "Public destination unavailable")
            return
        except OSError:
            self.send_error(502, "Could not establish public tunnel")
            return
        with upstream:
            self.send_response(200)
            self.end_headers()
            try:
                self._relay(upstream)
            except OSError:
                pass

    def _forward(self) -> None:
        self.close_connection = True
        try:
            check_url(self.path, resolve=False)
            parsed = urlsplit(self.path)
            if parsed.scheme != "http" or parsed.fragment:
                raise ValueError("Expected an absolute public URL")
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1:
                raise ValueError("Unsupported request framing")
            if lengths and (len(lengths[0]) > 7 or not lengths[0].isascii() or not lengths[0].isdigit()):
                raise ValueError("Invalid Content-Length")
            length = int(lengths[0]) if lengths else 0
            if length > 1_048_576:
                self.send_error(413, "Request body exceeds one MiB")
                return
            if length and self.command != "POST":
                raise ValueError("An HTTP request body is supported only for POST")
            body = self.rfile.read(length) if length else b""
            if len(body) != length:
                raise ValueError("Incomplete request body")
            upstream = _connect(parsed.hostname or "", parsed.port or 80, "http", getattr(self.server, "tor_port", None))
        except ValueError:
            self.send_error(403, "Public destination or request unavailable")
            return
        except OSError:
            self.send_error(502, "Could not connect to public destination")
            return
        try:
            with upstream:
                target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
                headers = {"Host": parsed.netloc, "Connection": "close"}
                for key in ("User-Agent", "Accept", "Accept-Language", "Content-Type"):
                    value = self.headers.get(key, "")
                    if value and "\r" not in value and "\n" not in value:
                        headers[key] = value
                if self.command == "POST":
                    headers["Content-Length"] = str(length)
                lines = [f"{self.command} {target} HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
                upstream.sendall("\r\n".join(lines).encode("latin1") + body)
                remaining = 64 * 1024 * 1024
                deadline = time.monotonic() + 60
                while remaining > 0 and time.monotonic() < deadline:
                    chunk = upstream.recv(min(65536, remaining))
                    if not chunk:
                        break
                    self.connection.sendall(chunk)
                    remaining -= len(chunk)
        except (OSError, UnicodeError):
            return

    do_GET = _forward
    do_HEAD = _forward
    do_POST = _forward


def endpoint(tor_port=None) -> str:
    global _server
    with _lock:
        if tor_port:
            if tor_port not in _tor_servers:
                srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                srv.tor_port = tor_port
                _tor_servers[tor_port] = srv
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                atexit.register(close)
            return f"http://127.0.0.1:{_tor_servers[tor_port].server_port}"
        if _server is None:
            _server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=_server.serve_forever, daemon=True).start()
            atexit.register(close)
        return f"http://127.0.0.1:{_server.server_port}"


def close() -> None:
    global _server
    while _tor_servers:
        _, srv = _tor_servers.popitem()
        srv.shutdown()
        srv.server_close()
    if _server is not None:
        _server.shutdown()
        _server.server_close()
        _server = None
