import http.client
import re
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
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
OWS = " \t"
# RFC 9110 section 5.6.2: a field name and a Connection option are tokens.
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# RFC 9110 section 5.5: field-content holds only HTAB, SP, VCHAR and obs-text octets.
_FIELD_VALUE = re.compile(r"[\t\x20-\x7e\x80-\xff]*")
_DIGITS = re.compile(r"[0-9]+")


class Field(NamedTuple):
    name: str
    value: str


class MalformedFieldError(ValueError):
    pass


class Reply(NamedTuple):
    status: int
    fields: list[Field]
    payload: bytes


BAD_GATEWAY = Reply(HTTPStatus.BAD_GATEWAY, [], b"")
BAD_REQUEST = Reply(HTTPStatus.BAD_REQUEST, [Field("Connection", "close")], b"")


def relayed_field(name: str, value: str) -> Field:
    value = value.replace("\r", " ").replace("\n", " ").replace("\0", " ").strip(OWS)
    if _TOKEN.fullmatch(name) is None:
        raise MalformedFieldError("A field name is not a token.")
    if _FIELD_VALUE.fullmatch(value) is None:
        raise MalformedFieldError("A field value holds a control character.")
    return Field(name, value)


def _connection_options(value: str) -> set[str]:
    options = set()
    for element in value.split(","):
        option = element.strip(OWS)
        if not option:
            continue
        if _TOKEN.fullmatch(option) is None:
            raise MalformedFieldError("A Connection option is not a token.")
        options.add(option.lower())
    return options


def end_to_end(fields: Iterable[tuple[str, str]]) -> list[Field]:
    relayed = [relayed_field(name, value) for name, value in fields]
    dropped = HOP_BY_HOP.union(
        *(
            _connection_options(field.value)
            for field in relayed
            if field.name.lower() == "connection"
        )
    )
    return [field for field in relayed if field.name.lower() not in dropped]


def request_length(headers: Message) -> int:
    if headers.get_all("Transfer-Encoding"):
        raise MalformedFieldError("The gateway implements no transfer coding.")
    lengths = {str(value).strip(OWS) for value in headers.get_all("Content-Length", [])}
    if not lengths:
        return 0
    if len(lengths) > 1 or any(_DIGITS.fullmatch(length) is None for length in lengths):
        raise MalformedFieldError("Content-Length is not one decimal length.")
    return int(lengths.pop())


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
        try:
            length = request_length(self.headers)
            fields = end_to_end(self.headers.items())
        except MalformedFieldError:
            self._answer(BAD_REQUEST)
            return
        body = self.rfile.read(length) if length else None
        self._answer(self._exchange(body, fields))

    def _exchange(self, body: bytes | None, fields: list[Field]) -> Reply:
        upstream = urlsplit(self.server.upstream(urlsplit(self.path).path))
        connection = http.client.HTTPConnection(str(upstream.hostname), upstream.port, timeout=120)
        try:
            connection.request(self.command, self.path, body=body, headers=dict(fields))
            response = connection.getresponse()
            return Reply(response.status, end_to_end(response.getheaders()), response.read())
        except OSError, MalformedFieldError:
            return BAD_GATEWAY
        finally:
            connection.close()

    def _answer(self, reply: Reply) -> None:
        self.send_response_only(reply.status)
        for name, value in reply.fields:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(reply.payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(reply.payload)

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
    thread = threading.Thread(target=gateway.serve_forever, args=(0.01,))
    thread.start()
    try:
        yield gateway
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(10)
