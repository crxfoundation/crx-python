"""The gateway and the RPC over a socket: requests to a local HTTP server on 127.0.0.1, no other host."""

import json
import logging
import re
import shutil
import socket
import ssl
import subprocess
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from eth_account import Account
from eth_account.messages import encode_defunct

import crx
from crx._chain import Rpc, RpcError
from crx._http import Gateway, rest_message

from .conftest import Pauses


class Server:
    """Answer each request from ``answers[(method, path)]`` = (status, content type, body bytes[, headers]) and
    record it. A list of answers is served in order, the last one repeating. Status None closes the
    connection with no answer. With ``tls``, the server speaks HTTPS and keeps each connection open."""

    def __init__(self, tls: ssl.SSLContext | None = None):
        self.answers, self.seen = {}, []  # seen: (method, path with query, headers in lower case, body)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def serve(self):
                n = int(self.headers.get("content-length") or 0)
                outer.seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()},
                                   self.rfile.read(n)))
                spec = outer.answers.get((self.command, self.path.split("?")[0]), (404, "", b""))
                if isinstance(spec, list):
                    spec = spec.pop(0) if len(spec) > 1 else spec[0]
                status, kind, body, *more = spec
                if status is None:  # no answer: the connection closes
                    self.close_connection = True
                    return
                self.send_response(status)
                if kind:
                    self.send_header("content-type", kind)
                for name, value in (more[0] if more else {}).items():
                    self.send_header(name, value)
                if status in (301, 302, 307, 308):
                    self.send_header("location", "/elsewhere")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = serve

            def log_message(self, *args):
                pass

        if tls is not None:
            Handler.protocol_version = "HTTP/1.1"
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.httpd.socket = tls.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"http{'s' if tls else ''}://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()  # 0.02 s: a short shutdown

    def json(self, method, path, body, status=200):
        self.answers[(method, path)] = (status, "application/json", json.dumps(body).encode())


@pytest.fixture
def server():
    s = Server()
    yield s
    s.httpd.shutdown()
    s.httpd.server_close()


@pytest.fixture
def http():
    s = requests.Session()
    s.trust_env = False  # no proxy from the environment
    yield s
    s.close()


def test_the_gateway_over_a_socket_signs_reads_and_follows_no_redirect(server, http, account, tmp_path):
    me = account.address.lower()
    server.json("GET", "/balance", {"account": me, "state": "live", "free": "12.500000"})
    server.answers[("GET", "/positions")] = (302, "", b"")
    server.answers[("GET", "/markets")] = (503, "text/html", b"<html><h1>503 Service Unavailable</h1></html>")
    c = crx.Client(key=account.key.hex(), base_url=server.url, rpc_url=server.url + "/rpc",
                   state_dir=tmp_path / "state", session=http)
    c._sleep = pauses = Pauses()
    assert c.balance().free == Decimal("12.500000")
    method, path, h, body = server.seen[0]
    assert (method, path, body, h["x-crx-address"]) == ("GET", "/balance?chain=avax-fuji", b"", me)
    assert h["x-crx-chain"] == "43113"
    msg = rest_message("GET", "/balance", me, me, int(h["x-crx-ts"]), b"", 43113)
    assert msg.split("\n")[2] == "Chain: 43113"
    assert Account.recover_message(encode_defunct(text=msg), signature=h["x-crx-sig"]).lower() == me
    with pytest.raises(crx.CrxError) as ei:
        c.positions()
    assert (ei.value.code, ei.value.status) == ("http_302", 302)
    with pytest.raises(crx.ServerError) as ei:
        c.markets()
    assert (ei.value.status, ei.value.details["body"]) == (503, "503 Service Unavailable")
    assert [p.split("?")[0] for _, p, _, _ in server.seen] == ["/balance", "/positions", "/markets", "/markets"]
    assert len(pauses) == 1 and 0.5 <= pauses[0] <= 1.0
    server.answers[("GET", "/balance")] = server.answers[("GET", "/markets")]
    with pytest.raises(crx.ServerError):
        c.balance()
    assert pauses[1:] == [0.5]


CERT_CONFIG = """[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = localhost
[ext]
basicConstraints = critical, CA:TRUE
keyUsage = critical, digitalSignature, keyCertSign
subjectAltName = IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
"""


def test_debug_names_the_tls_version_and_key_exchange_once_per_connection(tmp_path, caplog):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("the openssl command makes the test certificate")
    (tmp_path / "req.cnf").write_text(CERT_CONFIG)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", "1", "-config", tmp_path / "req.cnf", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    line = re.compile(r"127\.0\.0\.1: TLSv1\.3, key exchange "
                      r"(\w+|group not shown by this Python; .+, hybrid post-quantum: (yes|no|unknown))")
    for level, lines in ((logging.DEBUG, 1), (logging.INFO, 0)):  # one line per connection at DEBUG, none above
        srv = Server(tls)
        srv.json("GET", "/health", {"status": "ok"})
        http = requests.Session()
        http.trust_env, http.verify = False, str(cert)
        hooked = []
        http.hooks["response"].append(lambda r, *args, **kwargs: hooked.append(r.status_code))
        caplog.clear()
        with caplog.at_level(level, logger="crx"):
            gw = Gateway(srv.url, None, http)
            gw.request("GET", "/health", auth=False)
            gw.request("GET", "/health", auth=False)  # the same connection
        got = [r.getMessage() for r in caplog.records if "TLS" in r.getMessage()]
        assert len(got) == lines and all(line.fullmatch(m) for m in got), got
        assert len(srv.seen) == 2 and hooked == [200, 200]  # the session's own hooks still run
        http.close()
        srv.httpd.shutdown()
        srv.httpd.server_close()


def js(value) -> bytes:
    return json.dumps(value).encode()


RPC_REFUSALS = [  # status, content type, body bytes, error
    (200, "application/json", js({"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": "execution reverted"}}),
     RpcError),
    (502, "application/json", js({"error": "bad gateway"}), crx.BadAnswer),  # a proxy's error is no node revert
    (200, "text/plain", b"not json", crx.BadAnswer),
    (200, "application/json", js(["not", "an", "object"]), crx.BadAnswer),
    (200, "application/json", js({"jsonrpc": "2.0", "id": 1}), crx.BadAnswer),
]


def test_the_rpc_over_a_socket_sends_json_rpc_and_types_each_failure(server, http):
    rpc = Rpc(server.url + "/rpc", http)
    server.json("POST", "/rpc", {"jsonrpc": "2.0", "id": 1, "result": "0xa869"})
    assert rpc.int("eth_chainId") == 43113
    call = json.loads(server.seen[0][3])
    assert (call["jsonrpc"], call["method"], call["params"], type(call["id"])) == ("2.0", "eth_chainId", [], int)
    for status, kind, raw, err in RPC_REFUSALS:
        server.answers[("POST", "/rpc")] = (status, kind, raw)
        with pytest.raises(err):
            rpc("eth_call", {"to": "0x" + "00" * 20}, "latest")
    with socket.socket() as s:  # a port that nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(crx.NetworkError) as ei:
        Rpc(f"http://127.0.0.1:{port}/secret-path-key", http)("eth_chainId")
    assert "secret-path-key" not in str(ei.value) and ei.value.__context__ is None
