import http.client
import json
import shutil
import socket
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.support import browser
from tests.support.gateway import Gateway, serving


class Upstream(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, name: str) -> None:
        super().__init__(("127.0.0.1", 0), Answer)
        self.name = name
        self.requests: list[tuple[str, str, str, bytes]] = []
        self.fields: list[list[tuple[str, str]]] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


def raw_answer(head: bytes) -> bytes:
    return head + b"\r\nContent-Length: 0\r\n\r\n"


RAW_ANSWERS = {
    "/folded/": raw_answer(b"HTTP/1.1 200 OK\r\nX-Test: first\r\n Injected: yes"),
    "/reason/": raw_answer(b"HTTP/1.1 200 OK\rInjected: yes"),
    "/nul/": raw_answer(b"HTTP/1.1 200 OK\r\nX-Nul: a\x00b"),
    "/name/": raw_answer(b"HTTP/1.1 200 OK\r\nX(Test): 1"),
    "/private/": raw_answer(b"HTTP/1.1 200 OK\r\nConnection: X-Private\r\nX-Private: 1"),
    "/control/": raw_answer(b"HTTP/1.1 200 OK\r\nX-Ctl: a\x01b"),
    "/delete/": raw_answer(b"HTTP/1.1 200 OK\r\nX-Ctl: a\x7fb"),
    "/option/": raw_answer(b"HTTP/1.1 200 OK\r\nConnection: X(Bad)"),
    "/latin/": raw_answer(b"HTTP/1.1 200 OK\r\nX-Latin: caf\xe9"),
}


class Answer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Upstream

    def log_message(self, *_args: object) -> None:
        pass

    def answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append((self.command, self.path, str(self.headers["Host"]), body))
        self.server.fields.append(self.headers.items())
        if self.path in RAW_ANSWERS:
            self.wfile.write(RAW_ANSWERS[self.path])
            return
        payload = self.server.name.encode()
        if self.path == "/redirect/":
            self.send_response(302)
            self.send_header("Location", "/app/")
        else:
            self.send_response(200)
        self.send_header("Set-Cookie", "first=1; Path=/")
        self.send_header("Set-Cookie", "second=2; Path=/")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self.answer()

    def do_POST(self) -> None:
        self.answer()


@contextmanager
def running(server: ThreadingHTTPServer) -> Iterator[None]:
    thread = threading.Thread(target=server.serve_forever, args=(0.01,))
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)


@pytest.fixture
def upstreams() -> Iterator[tuple[Upstream, Upstream, Gateway]]:
    backend, frontend = Upstream("backend"), Upstream("frontend")
    gateway = Gateway(backend.url, frontend.url)
    with running(backend), running(frontend), running(gateway):
        yield backend, frontend, gateway


def request(
    gateway: Gateway, method: str, path: str, body: bytes | None = None
) -> http.client.HTTPResponse:
    connection = http.client.HTTPConnection("127.0.0.1", gateway.server_port, timeout=10)
    connection.request(method, path, body=body)
    response = connection.getresponse()
    response.read()
    connection.close()
    return response


@pytest.mark.parametrize(
    ("path", "service"),
    [
        ("/api/session/", "backend"),
        ("/api", "backend"),
        ("/api/auth/browser/v1/config", "backend"),
        ("/admin/", "backend"),
        ("/static/admin/site.css", "backend"),
        ("/health/ready/", "backend"),
        ("/app/", "frontend"),
        ("/", "frontend"),
        ("/administration/", "frontend"),
        ("/_next/static/chunk.js", "frontend"),
    ],
)
def test_the_browser_gateway_routes_each_path_as_production_does(
    upstreams: tuple[Upstream, Upstream, Gateway], path: str, service: str
) -> None:
    backend, frontend, gateway = upstreams

    response = request(gateway, "GET", path)

    assert response.status == 200
    assert [*backend.requests, *frontend.requests] == [
        ("GET", path, f"127.0.0.1:{gateway.server_port}", b"")
    ]
    assert {"backend": backend, "frontend": frontend}[service].requests


def test_the_browser_gateway_forwards_bodies_cookies_and_redirects_unchanged(
    upstreams: tuple[Upstream, Upstream, Gateway],
) -> None:
    backend, frontend, gateway = upstreams

    posted = request(gateway, "POST", "/api/auth/browser/v1/auth/login", b'{"email": "x"}')
    redirected = request(gateway, "GET", "/redirect/")

    assert posted.headers.get_all("Set-Cookie") == ["first=1; Path=/", "second=2; Path=/"]
    assert backend.requests[0][::3] == ("POST", b'{"email": "x"}')
    assert (redirected.status, redirected.headers["Location"]) == (302, "/app/")
    assert frontend.requests[0][:2] == ("GET", "/redirect/")
    assert gateway.origin == f"http://127.0.0.1:{gateway.server_port}"


def test_the_browser_gateway_sends_the_standard_reason_phrase_only(
    upstreams: tuple[Upstream, Upstream, Gateway],
) -> None:
    _, _, gateway = upstreams

    response = request(gateway, "GET", "/reason/")

    assert (response.status, response.reason) == (200, "OK")
    assert "Injected" not in response.headers


@pytest.mark.parametrize(
    ("path", "name", "value"),
    [
        ("/folded/", "X-Test", "first   Injected: yes"),
        ("/nul/", "X-Nul", "a b"),
        ("/latin/", "X-Latin", "caf\xe9"),
    ],
)
def test_the_browser_gateway_relays_an_upstream_value_with_its_line_breaks_and_nul_as_spaces(
    upstreams: tuple[Upstream, Upstream, Gateway], path: str, name: str, value: str
) -> None:
    _, frontend, gateway = upstreams

    response = request(gateway, "GET", path)

    assert response.status == 200
    assert response.headers.get_all(name) == [value]
    assert "Injected" not in response.headers
    assert [requested for _, requested, _, _ in frontend.requests] == [path]


@pytest.mark.parametrize("path", ["/name/", "/control/", "/delete/", "/option/"])
def test_the_browser_gateway_answers_bad_gateway_for_a_malformed_upstream_field(
    upstreams: tuple[Upstream, Upstream, Gateway], path: str
) -> None:
    _, _, gateway = upstreams

    response = request(gateway, "GET", path)

    assert response.status == 502
    assert {"X(Test)", "X-Ctl"}.isdisjoint(response.headers.keys())


def test_the_browser_gateway_drops_the_fields_an_upstream_connection_field_names(
    upstreams: tuple[Upstream, Upstream, Gateway],
) -> None:
    _, _, gateway = upstreams

    response = request(gateway, "GET", "/private/")

    assert response.status == 200
    assert "X-Private" not in response.headers


def raw_request(gateway: Gateway, message: bytes) -> tuple[bytes, list[bytes], bool]:
    received = b""
    with socket.create_connection(("127.0.0.1", gateway.server_port), timeout=10) as client:
        client.sendall(message)
        try:
            while chunk := client.recv(65536):
                received += chunk
            closed = True
        except TimeoutError:
            closed = False
    status, *fields = received.partition(b"\r\n\r\n")[0].split(b"\r\n")
    return status, fields, closed


def test_the_browser_gateway_forwards_a_folded_request_value_unfolded(
    upstreams: tuple[Upstream, Upstream, Gateway],
) -> None:
    _, frontend, gateway = upstreams

    status, _, _ = raw_request(
        gateway,
        b"GET /app/ HTTP/1.1\r\nHost: gateway\r\nX-Test: first\r\n second\r\n"
        b"Connection: close\r\n\r\n",
    )

    assert status == b"HTTP/1.1 200 OK"
    assert [value for name, value in frontend.fields[0] if name == "X-Test"] == ["first   second"]


@pytest.mark.parametrize(
    "fields",
    [
        b"X(Test): 1",
        b"Content-Length: abc",
        b"Content-Length: 1\r\nContent-Length: 2",
        b"X-Ctl: a\x01b",
        b"Transfer-Encoding: chunked",
    ],
)
def test_the_browser_gateway_refuses_a_malformed_request_before_its_body_or_any_upstream(
    upstreams: tuple[Upstream, Upstream, Gateway], fields: bytes
) -> None:
    backend, frontend, gateway = upstreams

    status, answered, closed = raw_request(
        gateway, b"POST /api/session/ HTTP/1.1\r\nHost: gateway\r\n" + fields + b"\r\n\r\n"
    )

    assert status == b"HTTP/1.1 400 Bad Request"
    assert b"Connection: close" in answered
    assert closed
    assert backend.requests == frontend.requests == []


@pytest.mark.parametrize("name", ["X-Test\r\nInjected", "X-Test\rInjected", "X-Test\nInjected"])
def test_the_browser_gateway_answers_bad_gateway_for_a_line_break_in_an_upstream_header_name(
    upstreams: tuple[Upstream, Upstream, Gateway], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _, _, gateway = upstreams
    getheaders = http.client.HTTPResponse.getheaders

    def with_broken_name(response: http.client.HTTPResponse) -> list[tuple[str, str]]:
        return [*getheaders(response), (name, "yes")]

    monkeypatch.setattr(http.client.HTTPResponse, "getheaders", with_broken_name)

    response = request(gateway, "GET", "/app/")

    assert response.status == 502
    assert "Injected" not in response.headers
    assert "Set-Cookie" not in response.headers


def test_the_browser_gateway_answers_bad_gateway_while_an_upstream_is_down() -> None:
    backend = Upstream("backend")
    stopped = backend.url
    backend.server_close()
    frontend = Upstream("frontend")
    gateway = Gateway(stopped, frontend.url)
    with running(frontend), running(gateway):
        response = request(gateway, "GET", "/api/session/")

    assert response.status == 502
    assert frontend.requests == []


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_the_browser_gateway_authenticates_against_the_live_database(live_server: Any) -> None:
    accounts = browser.seed_accounts()
    with serving(live_server.url) as gateway, browser.live_settings(gateway.origin):
        connection = http.client.HTTPConnection("127.0.0.1", gateway.server_port, timeout=5)
        try:
            connection.request("GET", "/api/session/")
            session = connection.getresponse()
            token = json.loads(session.read())["csrf_token"]
            cookies = SimpleCookie()
            cookies.load(session.headers["Set-Cookie"])
            connection.request(
                "POST",
                "/api/auth/browser/v1/auth/login",
                json.dumps({"email": accounts.system.member.email, "password": accounts.password}),
                {
                    "Content-Type": "application/json",
                    "Cookie": cookies.output(header="", sep=";"),
                    "X-CSRFToken": token,
                },
            )
            response = connection.getresponse()
            payload = json.loads(response.read())
            assert response.status == 200, payload
            assert payload["meta"]["is_authenticated"] is True
        finally:
            connection.close()


def test_the_browser_backend_listens_on_the_gateway_ipv4_loopback(live_server: Any) -> None:
    assert urlsplit(live_server.url).hostname == "127.0.0.1"


def test_repeated_browser_scenarios_keep_an_earlier_failure_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directories: list[Path] = []
    scenario = (
        "tests/e2e/test_language_spec.py::"
        "test_the_account_language_follows_the_member_to_another_browser"
    )

    def run(
        command: list[str], *, cwd: Path, env: dict[str, str], check: bool, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        assert command[1:] == [
            "run",
            "test:integration",
            "--prefix",
            "web",
            "--",
            "integration/language.spec.ts",
        ]
        assert cwd == tmp_path
        assert check
        assert timeout == 300
        assert env["PYTEST_CURRENT_TEST"] == f"{scenario} (call)"
        assert env["GITHUB_RUN_ATTEMPT"] == "3"
        output = Path(env["BROWSER_OUTPUT_DIR"])
        assert output.parent == tmp_path / "web" / "integration-results"
        if output.exists():
            shutil.rmtree(output)
        output.mkdir(parents=True)
        directories.append(output)
        if len(directories) == 1:
            (output / "trace.zip").write_bytes(b"first invocation")
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(browser, "ROOT", tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(browser, "free_port", lambda: 3456)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", f"{scenario} (call)")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")

    with Gateway("http://127.0.0.1:1111", "") as gateway:
        with pytest.raises(subprocess.CalledProcessError):
            browser.run_spec("language.spec.ts", gateway)
        browser.run_spec("language.spec.ts", gateway)

    first, second = directories
    assert first != second
    assert (first / "trace.zip").read_bytes() == b"first invocation"
