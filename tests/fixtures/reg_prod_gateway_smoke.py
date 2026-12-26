"""Run the reviewed Caddy fragments against two loopback contract fixtures."""

import ctypes
import gzip
import json
import os
import subprocess
import tempfile
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import quote

CN, US = "aiactuary.cn", "www.aiinforsearch.com"
SUMMARY = "/api/v1/reg-prod/markets"
CHAT = f"{SUMMARY}/us/releases/example/chat"
HK_CHAT = f"{SUMMARY}/hk/releases/example/chat"
DIRECTORY = f"{SUMMARY}/us/releases/example/catalog"
MARKDOWN = "/api/files/" + quote("https://example.org/report.pdf?q=a%2Fb", safe="") + "/markdown"
BODY = json.dumps({"body": "Congressional evidence, rule § 6. " * 250}).encode()
TURN = "fixture-only-opaque-turn"
ROOT = Path(__file__).resolve().parents[2]


def main():
    seen = []
    validations = []
    authorization_ms = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle_fixture(self):
            started = time.perf_counter()
            headers = {name.lower(): value for name, value in self.headers.items()}
            if self.server.server_port == 18090:
                assert self.command == "GET" and self.path == "/_internal/reg-prod/access"
                assert "x-reg-prod-turn" not in headers and "x-reg-prod-ip" not in headers
                assert "if-none-match" not in headers and "if-modified-since" not in headers
                method, uri = headers["x-forwarded-method"], headers["x-forwarded-uri"]
                validations.append((method, uri))
                mode = headers.get("cookie", "")
                status = 204 if mode == "session=reader" else 401
                reply = {"Cache-Control": "no-store"}
                if mode == "session=unexpected":
                    status = 200
                elif mode == "session=unavailable":
                    status = 503
                elif headers.get("authorization") and status == 401:
                    status = 403
                elif status == 401 and uri in {
                    "/reg_prod/us",
                    "/reg_prod/us/",
                    "/reg_prod/hk",
                    "/reg_prod/hk/",
                    "/reg_prod/markets",
                }:
                    status = 302
                    reply["Location"] = "/login?next=" + quote(uri, safe="")
                if status == 204 and method == "POST" and uri.partition("?")[0] in {CHAT, HK_CHAT}:
                    reply["X-Reg-Prod-Turn"] = TURN
                authorization_ms.append((time.perf_counter() - started) * 1000)
                self.respond(status, reply)
                return

            body = self.rfile.read(int(headers.get("content-length", "0")))
            seen.append((self.command, self.path, headers, body))
            reply = {"Content-Type": "application/json", "ETag": '"fixture"'}
            if self.path.startswith(("/reg_prod/us", "/reg_prod/hk")):
                reply["Content-Type"] = "text/html"
            for status in (502, 504):
                if self.path == f"{DIRECTORY}/response-{status}":
                    self.respond(status, reply, b"upstream response")
                    return
            if self.path.startswith((CHAT, HK_CHAT)):
                if headers.get("x-reg-prod-snapshot") == "old-snapshot":
                    self.respond(409, {}, b"snapshot conflict")
                    return
                if body == b'{"fixture":"limit"}':
                    self.respond(429, {"Retry-After": "42"}, b"quotas exhausted")
                    return
                reply["X-Reg-Prod-Turn"] = TURN
            if headers.get("if-none-match") == '"fixture"':
                self.respond(304, reply)
                return
            if headers.get("x-test-preencoded") == "gzip":
                reply.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
                self.respond(200, reply, gzip.compress(BODY))
                return
            self.respond(200, reply, BODY)

        def respond(self, status, headers, body=b""):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = do_POST = handle_fixture

    def request(host, path, method="GET", status=200, session=None, body=None, **headers):
        values = {"Host": host, **headers}
        if session:
            values["Cookie"] = f"session={session}"
        connection = HTTPConnection("127.0.0.1", 18089, timeout=5)
        try:
            connection.request(method, path, body, values)
            response = connection.getresponse()
            output = response.read()
            assert response.status == status, (host, method, path, response.status, output[:100])
            assert response.getheader("X-Reg-Prod-Turn") is None
            return response, output
        finally:
            connection.close()

    def check_gateway(host):
        assert request(host, "/reg_prod")[1] == b"globe"
        assert request(host, "/reg_prod/")[1] == b"globe"
        assert request(host, SUMMARY)[1] == BODY
        assert request(host, "/assets/world.json")[1] == b"globe"
        assert request(host, "/_internal/reg-prod/access", status=404)[1] == b""
        visited = len(seen)
        for page in (
            "/reg_prod/us",
            "/reg_prod/us/",
            "/reg_prod/hk",
            "/reg_prod/hk/",
            "/reg_prod/markets",
        ):
            res, _ = request(host, page, status=302, **{"If-None-Match": '"fixture"'})
            assert res.getheader("Location") == "/login?next=" + quote(page, safe="")
        for path in ("/reg_prod/assets/main.js", DIRECTORY, SUMMARY + "/", "/api/v1/reg-prod"):
            request(host, path, status=401, **{"If-None-Match": '"fixture"'})
        request(host, SUMMARY, "HEAD", 401)
        request(host, SUMMARY, "POST", 401)
        request(host, DIRECTORY, status=403, Authorization="Bearer token-only")
        request(host, DIRECTORY, status=503, session="unexpected")
        request(host, DIRECTORY, status=503, session="unavailable")
        assert len(seen) == visited

        response, _ = request(host, "/reg_prod/us", session="reader")
        assert response.getheader("Cache-Control") == "private, no-store", response.getheaders()
        response, _ = request(host, "/reg_prod/hk", session="reader")
        assert response.getheader("Cache-Control") == "private, no-store", response.getheaders()
        request(host, DIRECTORY, session="reader")
        assert "x-reg-prod-turn" not in seen[-1][2]
        request(host, DIRECTORY, status=304, session="reader", **{"If-None-Match": '"fixture"'})
        request(host, DIRECTORY, status=401, **{"If-None-Match": '"fixture"'})

        forged = {
            "X-Reg-Prod-Snapshot": "current-snapshot",
            "X-Reg-Prod-Turn": "client-value",
            "X-Reg-Prod-IP": "client-value",
            "X-Forwarded-Uri": "/client-value",
            "X-Forwarded-Method": "DELETE",
            "X-API-Token": "client-value",
            "X-Auth-Token": "client-value",
            "Authorization": "Bearer client-value",
            "Content-Type": "application/json",
            "Origin": f"https://{host}",
        }
        question = CHAT + "?version=1"
        request(host, question, "POST", session="reader", body=b'{"q":"test"}', **forged)
        method, path, forwarded, body = seen[-1]
        assert validations[-1] == ("POST", question)
        assert (method, path, body) == ("POST", question, b'{"q":"test"}')
        assert forwarded["x-reg-prod-turn"] == TURN
        assert forwarded["x-reg-prod-ip"] == "127.0.0.1"
        assert forwarded["content-type"] == "application/json"
        assert forwarded["x-reg-prod-snapshot"] == "current-snapshot"
        assert forwarded["origin"] == f"https://{host}" and forwarded["host"] == host
        for name in (
            "cookie",
            "authorization",
            "x-auth-token",
            "x-api-token",
            "x-forwarded-uri",
            "x-forwarded-method",
        ):
            assert name not in forwarded
        request(
            host,
            question,
            "POST",
            409,
            "reader",
            b"{}",
            **{**forged, "X-Reg-Prod-Snapshot": "old-snapshot"},
        )
        response, output = request(
            host, question, "POST", 429, "reader", b'{"fixture":"limit"}', **forged
        )
        assert response.getheader("Retry-After") == "42" and output == b"quotas exhausted"
        request(host, HK_CHAT, "POST", 401, body=b"{}", **{"X-Reg-Prod-Turn": "client-value"})
        request(host, HK_CHAT, "POST", session="reader", body=b"{}", **forged)
        assert seen[-1][2]["x-reg-prod-turn"] == TURN

    def measure_directory(host):
        samples = []
        for round_number in range(1, 4):
            for revisit in (False, True):
                before = len(validations)
                headers = {"If-None-Match": '"fixture"'} if revisit else {}
                start = time.perf_counter()
                response, body = request(
                    host, DIRECTORY, status=304 if revisit else 200, session="reader", **headers
                )
                elapsed = (time.perf_counter() - start) * 1000
                assert len(validations) - before == 1
                samples.append(
                    {
                        "round": round_number,
                        "revisit": revisit,
                        "status": response.status,
                        "response_bytes": len(body),
                        "gateway_ms": round(elapsed, 3),
                        "authorization_requests": len(validations) - before,
                        "authorization_fixture_ms": round(sum(authorization_ms[before:]), 3),
                    }
                )
        return samples

    def check_outages(auth, market):
        def unavailable(host, path, method="GET", session=None, body=None):
            reply, output = request(host, path, method, 503, session, body)
            assert reply.getheader("Cache-Control") == "no-store"
            assert reply.getheader("Content-Type") == "application/json"
            assert TURN.encode() not in output
            assert json.loads(output) == {"detail": "Regulations service unavailable"}
            return reply.status

        statuses = {host: {} for host in (CN, US)}
        for host in statuses:
            for status in (502, 504):
                reply, output = request(
                    host, f"{DIRECTORY}/response-{status}", status=status, session="reader"
                )
                assert output == b"upstream response"
                statuses[host][f"upstream_explicit_{status}"] = reply.status

        market.shutdown()
        market.server_close()
        for host in statuses:
            statuses[host].update(
                {
                    "market_down_summary": unavailable(host, SUMMARY),
                    "market_down_directory": unavailable(host, DIRECTORY, session="reader"),
                    "market_down_chat": unavailable(host, CHAT, "POST", "reader", b"{}"),
                }
            )
            assert validations[-1] == ("POST", CHAT)
            reply, output = request(host, "/api/other-module", status=502)
            assert output == b""
            statuses[host]["market_down_other_module"] = reply.status

        auth.shutdown()
        auth.server_close()
        for host in statuses:
            statuses[host]["auth_down_portal"] = unavailable(host, "/reg_prod/us", session="reader")
        return statuses

    def check_compression():
        zstd = ctypes.CDLL("libzstd.so.1")
        zstd.ZSTD_decompress.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_char_p,
            ctypes.c_size_t,
        ]
        zstd.ZSTD_decompress.restype = ctypes.c_size_t
        sizes = {}
        for path in (
            "/api/files/detail?file_id=17",
            "/api/files/detail?url=https%3A%2F%2Fexample.org%2Fr.pdf",
            MARKDOWN,
        ):
            sizes[path] = {}
            for encoding in ("identity", "gzip", "zstd"):
                reply, body = request(US, path, **{"Accept-Encoding": encoding})
                sizes[path][encoding] = len(body)
                assert reply.getheader("Content-Encoding") == (
                    None if encoding == "identity" else encoding
                )
                if encoding == "gzip":
                    body = gzip.decompress(body)
                elif encoding == "zstd":
                    uncompressed = ctypes.create_string_buffer(len(BODY))
                    count = zstd.ZSTD_decompress(uncompressed, len(BODY), body, len(body))
                    assert count == len(BODY)
                    body = uncompressed.raw
                assert body == BODY
                if encoding != "identity":
                    assert "Accept-Encoding" in reply.getheader("Vary", "")
            reply, body = request(
                US, path, **{"Accept-Encoding": "gzip, zstd", "X-Test-Preencoded": "gzip"}
            )
            assert reply.getheader("Content-Encoding") == "gzip" and gzip.decompress(body) == BODY

        for method, path in (
            ("POST", "/api/files/detail"),
            ("HEAD", MARKDOWN),
            ("GET", MARKDOWN + "/more"),
            ("GET", "/api/files/sample/chunk-sets"),
        ):
            res, _ = request(
                US,
                path,
                method=method,
                status=501 if method == "HEAD" else 200,
                **{"Accept-Encoding": "gzip"},
            )
            assert res.getheader("Content-Encoding") is None
        res, _ = request(CN, "/api/files/other", **{"Accept-Encoding": "gzip"})
        assert res.getheader("Content-Encoding") == "gzip"
        return sizes

    auth = ThreadingHTTPServer(("127.0.0.1", 18090), Fixture)
    market = ThreadingHTTPServer(("127.0.0.1", 18091), Fixture)
    for server in (auth, market):
        Thread(target=server.serve_forever, daemon=True).start()
    site = f"""
        import {ROOT / 'Caddyfile.reg-prod'}
        handle /api/* {{
            COMPRESSION
            reverse_proxy 127.0.0.1:18091
        }}
        handle {{
            respond "globe" 200
        }}
    """
    config = (
        "{\n admin off\n auto_https off\n}\n"
        + f"http://{CN}:18089 {{\n{site.replace('COMPRESSION', 'encode zstd gzip')}\n}}\n"
        + f"http://{US}:18089 {{\n{site.replace('COMPRESSION', 'import ' + str(ROOT / 'Caddyfile.overseas-detail'))}\n}}\n"
    )
    env = {
        **os.environ,
        "CADDY_REG_PROD_AUTH_UPSTREAM": "127.0.0.1:18090",
        "CADDY_REG_PROD_MARKET_UPSTREAM": "127.0.0.1:18091",
    }
    with tempfile.TemporaryDirectory() as temp:
        filepath = Path(temp) / "Caddyfile"
        filepath.write_text(config, encoding="utf-8")
        with subprocess.Popen(
            [os.getenv("CADDY_BIN", "caddy"), "run", "--config", str(filepath)], env=env
        ) as process:
            try:
                for _ in range(50):
                    try:
                        request(CN, "/reg_prod")
                        break
                    except ConnectionRefusedError:
                        if process.poll() is not None:
                            raise
                        time.sleep(0.1)
                for host in (CN, US):
                    check_gateway(host)
                sizes = check_compression()
                timings = {host: measure_directory(host) for host in (CN, US)}
                outages = check_outages(auth, market)
                print(
                    json.dumps(
                        {
                            "sites": [CN, US],
                            "authorization_requests": len(validations),
                            "upstream_requests": len(seen),
                            "response_bytes": sizes,
                            "isolated_directory_timings": timings,
                            "upstream_outages": outages,
                        },
                        ensure_ascii=False,
                    )
                )
            finally:
                process.terminate()


if __name__ == "__main__":
    main()
