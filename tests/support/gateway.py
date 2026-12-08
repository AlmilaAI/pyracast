import http.client
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from tests.support.gateway_routes import SITE, backend_route

# RFC 9110 section 7.6.1: these describe one connection; Content-Length is recomputed.
HOP_BY_HOP = frozenset(
    {
        "connection",
        "content-length",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


class Gateway(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, backend: str, frontend: str) -> None:
        super().__init__(("127.0.0.1", 0), Forward)
        self.backend = backend
        self.frontend = frontend
        self.routes_to_backend = backend_route()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def upstream(self, path: str) -> str:
        return self.backend if self.routes_to_backend(SITE, path) else self.frontend


class Forward(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Gateway

    def log_message(self, *_args: object) -> None:
        pass

    def forward(self) -> None:
        upstream = urlsplit(self.server.upstream(urlsplit(self.path).path))
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {
            name: value for name, value in self.headers.items() if name.lower() not in HOP_BY_HOP
        }
        connection = http.client.HTTPConnection(str(upstream.hostname), upstream.port, timeout=120)
        try:
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
            status, reason, payload = response.status, response.reason, response.read()
            fields = [
                (name, value)
                for name, value in response.getheaders()
                if name.lower() not in HOP_BY_HOP
            ]
            if any("\r" in part or "\n" in part for field in fields for part in field):
                status, reason, payload, fields = 502, "Bad Gateway", b"", []
        except OSError:
            status, reason, payload, fields = 502, "Bad Gateway", b"", []
        finally:
            connection.close()
        self.send_response_only(status, reason)
        for name, value in fields:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def do_GET(self) -> None:
        self.forward()

    def do_HEAD(self) -> None:
        self.forward()

    def do_POST(self) -> None:
        self.forward()

    def do_PUT(self) -> None:
        self.forward()

    def do_PATCH(self) -> None:
        self.forward()

    def do_DELETE(self) -> None:
        self.forward()

    def do_OPTIONS(self) -> None:
        self.forward()


@contextmanager
def serving(api: str) -> Iterator[Gateway]:
    gateway = Gateway(api, "http://127.0.0.1:9")
    thread = threading.Thread(target=gateway.serve_forever)
    thread.start()
    try:
        yield gateway
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(10)
