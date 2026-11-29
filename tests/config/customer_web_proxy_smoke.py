"""Test the actual customer web proxy with two local HTTP backends."""

import argparse
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Event, Thread
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
EXECUTION = "6b5426e9-2d83-4925-8e3c-a1c70d92dc9b"
CLAIM = "/api/customer/ai"
COOKIE = "ft_session=synthetic-session"
FIRST_EVENT = b"id: 1\nevent: status\ndata: pending\n\n"
LAST_EVENT = b"id: 2\nevent: complete\ndata: done\n\n"


class Backend(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/api/auth/customer/login":
            self.send_response(302)
            self.send_header("Location", "https://login.example.test/")
            self.send_header("Set-Cookie", "ft_login_flow=synthetic; Path=/api; HttpOnly; Secure; SameSite=Lax")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.server.name == "claim" and self.path.endswith("/events"):
            self.server.stream_headers = (self.headers.get("Last-Event-ID"), self.headers.get("Cookie"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.write_chunk(FIRST_EVENT)
            if self.server.release.wait(timeout=8):
                self.write_chunk(LAST_EVENT)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            return
        self.record()

    def do_POST(self):
        self.record(self.rfile.read(int(self.headers["Content-Length"])))

    def record(self, body=b""):
        self.server.request = (self.path, self.headers.get("Cookie"), self.headers.get("X-CSRF-Token"),
                               self.headers.get("X-Forwarded-For"), body)
        content = self.server.name.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def write_chunk(self, data):
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def log_message(self, fmt, *args):
        pass


@contextmanager
def backend(name):
    with ThreadingHTTPServer(("127.0.0.1", 0), Backend) as server:
        server.name = name
        server.release = Event()
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            worker.join(timeout=5)


def get_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def proxy(options, customer, claim):
    upstreams = {
        "FOODTECH_CUSTOMER_API_UPSTREAM": f"127.0.0.1:{customer.server_port}",
        "FOODTECH_CLAIM_API_UPSTREAM": f"127.0.0.1:{claim.server_port}",
    }
    if options.image:
        port = 8080
        name = f"foodtech-claim-proxy-{uuid4().hex[:12]}"
        command = ["docker", "run", "--rm", "--name", name, "--network", "host", "--read-only",
                   "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges"]
        for key, value in upstreams.items():
            command.extend(["-e", f"{key}={value}"])
        command.append(options.image)
    else:
        port = get_port()
    with tempfile.TemporaryDirectory(prefix="foodtech-proxy-smoke-") as base:
        path = Path(base)
        if not options.image:
            configuration = (ROOT / "infra/containers/customer-web.nginx.conf.template").read_text()
            for key, value in upstreams.items():
                configuration = configuration.replace("${" + key + "}", value)
            configuration = (configuration.replace("listen 8080;", f"listen 127.0.0.1:{port};")
                             .replace("/tmp/customer-", f"{base}/customer-")
                             .replace("/etc/nginx/mime.types", f"{options.nginx_root}/etc/nginx/mime.types")
                             .replace("/usr/share/nginx/html", str(options.dist)))
            config = path / "nginx.conf"
            config.write_text(configuration)
            command = [str(options.nginx_root / "usr/sbin/nginx"), "-p", base, "-e", "stderr", "-c", str(config), "-g", "daemon off;"]
        with (path / "proxy.log").open("w+") as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            try:
                yield port, process
                if options.image:
                    subprocess.run(["docker", "exec", name, "wget", "-q", "-T", "3", "-O", "/dev/null",
                                    "http://127.0.0.1:8080/healthz"], check=True, timeout=8)
            except BaseException:
                log.seek(0)
                print(log.read())
                raise
            finally:
                if options.image:
                    subprocess.run(["docker", "stop", "-t", "2", name], capture_output=True, timeout=10)
                else:
                    process.terminate()
                process.wait(timeout=10)


def request(port, method, path, *, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def wait_for_ready(port, process):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if request(port, "GET", "/healthz")[0] == 204:
                return
        except ConnectionError:
            pass
        time.sleep(0.05)
    raise AssertionError("customer proxy failed to start")


def verify(port, customer, claim):
    status, headers, content = request(port, "GET", "/")
    assert status == 200 and "text/html" in headers["Content-Type"] and b'id="root"' in content
    assert request(port, "GET", "/assets/does-not-exist.js")[0] == 404
    status, headers, _ = request(port, "GET", "/api/auth/customer/login")
    assert status == 302 and headers["Location"] == "https://login.example.test/"
    assert headers["Set-Cookie"] == "ft_login_flow=synthetic; Path=/api; HttpOnly; Secure; SameSite=Lax"
    assert request(port, "GET", "/api/customer/me")[::2] == (200, b"customer")
    assert request(port, "GET", "/api/customer/example", headers={"Cookie": COOKIE})[::2] == (200, b"customer")
    assert customer.request == ("/api/customer/example", COOKIE, None, None, b"")
    meals = f"/api/customer/combi-meals?limit=20&cursor={EXECUTION}"
    assert request(port, "GET", meals, headers={"Cookie": COOKIE})[::2] == (200, b"customer")
    assert customer.request == (meals, COOKIE, None, None, b"")
    preparation = f"/api/customer/combi-meals/{EXECUTION}/rice-preparation"
    response = request(port, "POST", preparation,
                       headers={"Cookie": COOKIE, "X-CSRF-Token": "synthetic-csrf"}, body=b"{}")
    assert response[::2] == (200, b"customer")
    assert customer.request == (preparation, COOKIE, "synthetic-csrf", None, b"{}")
    assert request(port, "GET", "/api/customer/credentials/transfer-key")[::2] == (200, b"customer")
    for path in ("/api/admin/me", "/api/auth/admin/login", "/api/internal/identity",
                 "/api/customer/../admin/me", "/api/customer/%2e%2e/admin/me",
                 f"{CLAIM}/external/quotes/invalid/confirm", f"{CLAIM}/executions/{EXECUTION}/private"):
        assert request(port, "GET", path)[0] == 404, path
    headers = {"Cookie": COOKIE, "X-CSRF-Token": "synthetic-csrf", "X-Forwarded-For": "192.0.2.44"}
    import_path = f"/api/customer/combi-meals/{EXECUTION}/source-observations"
    observation = json.dumps({"provenance": "SYNTHETIC", "fixture": "v" * 1200})
    import_body = json.dumps({"expected_version": 1, "device_id": "synthetic", "records": [observation] * 1000}).encode()
    assert 1_048_576 < len(import_body) < 2_500_000
    url = import_path + "?fixture=synthetic"
    assert request(port, "POST", url, headers=headers | {"Content-Type": "application/json"}, body=import_body)[::2] == (
        200, b"customer",
    )
    assert customer.request == (url, COOKIE, "synthetic-csrf", None, import_body)
    for path, length in (
        (import_path, 5 * 1024 * 1024 + 1),
        (import_path + "/", len(import_body)),
        (import_path.replace(EXECUTION, EXECUTION.upper()), len(import_body)),
        (import_path.replace("source-observations", "source-live"), len(import_body)),
        (f"{CLAIM}/external/preview", len(import_body)),
    ):
        assert request(port, "POST", path, headers={"Content-Length": str(length)})[0] == 413, path
    for path in (f"{CLAIM}/external/preview", f"{CLAIM}/external/quotes/{EXECUTION}/confirm"):
        assert request(port, "POST", path, headers=headers, body=b"{}")[::2] == (200, b"claim")
        assert claim.request == (path, COOKIE, "synthetic-csrf", None, b"{}")
    status_path = f"{CLAIM}/executions/{EXECUTION}/status"
    assert request(port, "GET", status_path + "?view=latest")[::2] == (200, b"claim")
    assert claim.request[0] == status_path + "?view=latest"

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", f"{CLAIM}/executions/{EXECUTION}/events",
                           headers={"Last-Event-ID": "cursor-0", "Cookie": COOKIE, "Accept-Encoding": "gzip"})
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type") == "text/event-stream"
        assert response.getheader("Cache-Control") == "no-store" and response.getheader("Content-Encoding") is None
        assert response.read(len(FIRST_EVENT)) == FIRST_EVENT
        assert claim.stream_headers == ("cursor-0", COOKIE)
        claim.release.set()
        assert response.read() == LAST_EVENT
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--image")
    mode.add_argument("--nginx-root", type=Path)
    parser.add_argument("--dist", type=Path)
    options = parser.parse_args()
    if options.nginx_root and not options.dist:
        parser.error("--nginx-root requires --dist")
    with backend("customer") as customer, backend("claim") as claim, proxy(options, customer, claim) as (port, process):
        wait_for_ready(port, process)
        verify(port, customer, claim)
    print("Customer proxy verified: static UI, session redirect, synthetic example routing, bounded Combi import, "
          "four claim routes, unbuffered SSE, and private path isolation")


if __name__ == "__main__":
    main()
