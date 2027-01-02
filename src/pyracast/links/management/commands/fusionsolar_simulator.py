from argparse import ArgumentParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx
from django.core.management.base import BaseCommand

from pyracast.links.simulator import Simulator


class Handler(BaseHTTPRequestHandler):
    simulator: Simulator

    def do_POST(self) -> None:
        response = self.simulator(
            httpx.Request(
                "POST",
                httpx.URL(path=self.path),
                headers={"xsrf-token": self.headers.get("xsrf-token", "")},
                content=self.rfile.read(
                    min(65536, max(0, int(self.headers.get("content-length", "0"))))
                ),
            )
        )
        self.send_response(response.status_code)
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(response.content)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep request details out of local logs."""


class Command(BaseCommand):
    help = "Serve synthetic Northbound reads locally on 127.0.0.1:8765."
    requires_system_checks = ()

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--setup", action="store_true")
        parser.add_argument("--sites", type=int, default=3)
        parser.add_argument("--legacy", action="store_true")
        parser.add_argument("--stuck", action="store_true")
        parser.add_argument("--late", type=int, default=20)
        parser.add_argument("--refuse", nargs=2, action="append", default=[])

    def handle(self, *args: Any, **options: Any) -> None:
        Handler.simulator = Simulator(
            setup=options["setup"],
            sites=options["sites"],
            legacy=options["legacy"],
            stuck=options["stuck"],
            late=options["late"],
            refuse={op: int(code) for op, code in options["refuse"]},
        )
        with HTTPServer(("127.0.0.1", 8765), Handler) as server:
            server.serve_forever()
