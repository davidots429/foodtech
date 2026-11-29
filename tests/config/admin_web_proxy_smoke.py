"""Exercise the actual administrator NGINX proxy against a local HTTP recorder."""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
from uuid import uuid4

from customer_web_proxy_smoke import get_port, request, wait_for_ready

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = "FOODTECH_ADMIN_API_UPSTREAM"
COOKIE = "ft_session=synthetic; Path=/api; Secure; HttpOnly; SameSite=Lax"
DECISION = "/api/admin/tier-requests/subject-fixture/6b5426e9-2d83-4925-8e3c-a1c70d92dc9b/decision"
MODEL_TRIAL = "/api/admin/model-reviews/trial"
ROUTES = (
    ("POST", "/api/auth/admin/password"),
    ("POST", "/api/auth/admin/totp"),
    ("GET", "/api/admin/me"),
    ("GET", "/api/admin/session/refresh-context"),
    ("POST", "/api/admin/session/refresh"),
    ("POST", "/api/admin/logout"),
    ("POST", MODEL_TRIAL),
    ("GET", "/api/admin/tier-requests/pending"),
    ("POST", DECISION),
)
FORWARDED = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Port",
             "X-Forwarded-Proto", "X-Forwarded-Prefix", "X-Real-IP")


class Recorder(BaseHTTPRequestHandler):
    def record(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, self.headers, body))
        self.send_response(200)
        self.send_header("Set-Cookie", COOKIE)
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        self.wfile.write(b"synthetic-admin")

    do_GET = record
    do_POST = record

    def log_message(self, *_):
        pass


@contextmanager
def backend():
    with ThreadingHTTPServer(("127.0.0.1", 0), Recorder) as server:
        server.requests = []
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join(timeout=5)


@contextmanager
def proxy(options, upstream):
    port = 8080 if options.image else get_port()
    with tempfile.TemporaryDirectory(prefix="foodtech-admin-proxy-") as directory:
        base = Path(directory)
        if options.image:
            name = f"foodtech-admin-proxy-{uuid4().hex[:12]}"
            command = ["docker", "run", "--rm", "--name", name, "--network", "host", "--read-only",
                       "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                       "-e", f"{UPSTREAM}={upstream}", options.image]
        else:
            with (ROOT / "infra/containers/admin-web.nginx.conf.template").open() as template:
                result = subprocess.run(["envsubst", "${" + UPSTREAM + "}"], stdin=template, capture_output=True,
                                        text=True, check=True, env=os.environ | {UPSTREAM: upstream})
            config = base / "nginx.conf"
            config.write_text(result.stdout.replace("listen 8080;", f"listen 127.0.0.1:{port};")
                              .replace("/tmp/admin-", f"{base}/admin-")
                              .replace("/etc/nginx/mime.types", f"{options.nginx_root}/etc/nginx/mime.types")
                              .replace("/usr/share/nginx/html", str(options.dist.resolve())))
            command = [str(options.nginx_root / "usr/sbin/nginx"), "-p", directory, "-e", "stderr",
                       "-c", str(config), "-g", "daemon off;"]
        with (base / "proxy.log").open("w+") as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            try:
                yield port, process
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


def verify(port, upstream):
    status, headers, html = request(port, "GET", "/")
    assert status == 200 and "text/html" in headers["Content-Type"] and b'id="root"' in html
    assert request(port, "GET", "/assets/missing.js")[0] == 404
    assert request(port, "GET", "/50x.html")[0] == 404
    assert request(port, "POST", "/healthz")[0] == 404

    headers = {"Cookie": "ft_session=synthetic", "Origin": "https://admin.example.test",
               "X-CSRF-Token": "fixture", "Content-Type": "application/json",
               "Idempotency-Key": "4bea0b64-ea50-44ab-9a2b-2dbf6a7a3f04",
               **dict.fromkeys(FORWARDED, "192.0.2.44")}
    for method, path in ROUTES:
        body = b"{}" if method == "POST" else None
        status, response_headers, payload = request(port, method, path, headers=headers, body=body)
        assert (status, payload) == (200, b"synthetic-admin")
        assert response_headers["Cache-Control"] == "no-store" and response_headers["Set-Cookie"] == COOKIE
        forwarded_method, forwarded_path, forwarded_headers, forwarded_body = upstream.requests[-1]
        assert (forwarded_method, forwarded_path, forwarded_body) == (method, path, body or b"")
        assert all(forwarded_headers[name] == headers[name] for name in ("Cookie", "Origin", "X-CSRF-Token", "Idempotency-Key"))
        assert all(forwarded_headers[name] is None for name in FORWARDED)
    assert len(upstream.requests) == len(ROUTES)

    for method, path in (
        ("GET", "/api/customer/me"), ("POST", "/api/auth/customer/signup"), ("GET", "/api/auth/admin/login"),
        ("GET", "/api/auth/admin/callback"), ("POST", "/api/admin/users/example/suspend"),
        ("POST", "/api/admin/users/example/revoke-admin"), ("GET", "/api/internal/identity"),
        ("GET", "/api/auth/admin/password"), ("OPTIONS", "/api/admin/me"), ("GET", DECISION),
        ("GET", "/api/Admin/me"), ("GET", "/api/admin/me/"), ("GET", "/api//admin/me"),
        ("GET", "/api/admin/%6de"), ("GET", "/api/customer/../admin/me"),
        ("GET", "/api/customer/%2e%2e/admin/me"), ("GET", "/api/admin/me?x=1"),
        ("POST", DECISION.replace("subject-fixture", "%73ubject-fixture")),
        ("POST", DECISION.replace("6b5426e9", "not-uuid")),
        ("GET", MODEL_TRIAL), ("POST", MODEL_TRIAL + "?x=1"), ("POST", MODEL_TRIAL + "/"),
        ("POST", MODEL_TRIAL.replace("trial", "%74rial")), ("POST", MODEL_TRIAL.replace("trial", "approval")),
    ):
        assert request(port, method, path)[0] == 404, (method, path)
    assert request(port, "POST", "/api/auth/admin/password", headers={"Content-Length": "16385"})[0] == 413
    assert len(upstream.requests) == len(ROUTES)


def verify_invalid_upstreams(image):
    script = ROOT / "infra/containers/admin-web-entrypoint.sh"
    for value in ("", "https://host:8080", "host:0", "host:65536", "host:8080/path", "host:8080;"):
        if image:
            command = ["docker", "run", "--rm", "--network", "none", "-e", f"{UPSTREAM}={value}", image]
        else:
            command = ["sh", str(script)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10,
                                env=os.environ | {UPSTREAM: value})
        assert result.returncode == 2 and "upstream must be configured" in result.stderr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--image")
    mode.add_argument("--nginx-root", type=Path)
    parser.add_argument("--dist", type=Path)
    options = parser.parse_args()
    if options.nginx_root and not options.dist:
        parser.error("--nginx-root requires --dist")
    verify_invalid_upstreams(options.image)
    with backend() as server, proxy(options, f"127.0.0.1:{server.server_port}") as (port, process):
        wait_for_ready(port, process)
        verify(port, server)
    print(f"Admin proxy verified: static UI, {len(ROUTES)} routes, session/CSRF forwarding, body limit and route isolation")


if __name__ == "__main__":
    main()
