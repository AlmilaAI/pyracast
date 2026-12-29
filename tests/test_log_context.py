import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from django.core.signals import request_finished
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory
from dramatiq.broker import MessageProxy
from dramatiq.brokers.stub import StubBroker
from dramatiq.message import Message

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.api.request_context import RequestContextMiddleware
from pyracast.background.broker import make_broker
from pyracast.background.failures import PhaseOutcome
from pyracast.background.log_middleware import LogContextMiddleware
from pyracast.log_context import (
    bind_context,
    clear_context,
    copy_context_run,
    get_context,
    get_request_id,
    scoped_context,
    unbind_context,
)
from pyracast.orchestration import dispatcher

HEADER_BODY = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} "
    r"[A-Z]+ ([A-Za-z0-9_.-]+) (\{.*\})$"
)
ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_context_helpers_bind_unbind_clear_scope_and_copy_across_threads() -> None:
    clear_context()
    assert get_context() == {}
    assert get_request_id() is None

    bind_context(request_id="req-1", tenant_id=7, ignored=None)
    bind_context(only_none=None)
    assert get_context() == {"request_id": "req-1", "tenant_id": 7}
    assert get_request_id() == "req-1"

    unbind_context("tenant_id")
    unbind_context()
    assert get_context() == {"request_id": "req-1"}

    with scoped_context(only_none=None):
        assert get_context() == {"request_id": "req-1"}

    seen_nested: dict[str, Any] = {}

    def run_nested() -> None:
        with scoped_context(phase="method", request_id="req-nested"):
            seen_nested.update(get_context())
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_nested()
    assert seen_nested == {"request_id": "req-nested", "phase": "method"}
    assert get_context() == {"request_id": "req-1"}

    def read_in_worker(mutate: str | None = None) -> dict[str, Any]:
        seen = dict(get_context())
        if mutate is not None:
            bind_context(leaked=mutate)
        return seen

    wrapped = copy_context_run(read_in_worker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(wrapped, "one").result()
        second = pool.submit(wrapped, "two").result()
        concurrent = list(pool.map(wrapped, ["a", "b"]))
    assert first == {"request_id": "req-1"}
    assert second == {"request_id": "req-1"}
    assert concurrent == [{"request_id": "req-1"}, {"request_id": "req-1"}]

    def fail_after_mutating() -> None:
        bind_context(leaked="boom")
        raise ValueError("worker fail")

    wrapped_fail = copy_context_run(fail_after_mutating)
    with pytest.raises(ValueError, match="worker fail"):
        wrapped_fail()
    assert get_context() == {"request_id": "req-1"}

    clear_context()
    assert get_context() == {}


def test_request_middleware_clears_stale_binds_id_and_clears_on_request_finished() -> None:
    bind_context(request_id="stale", tenant_id=999)
    seen_inside: dict[str, Any] = {}

    def view(request: HttpRequest) -> HttpResponse:
        seen_inside["attr"] = getattr(request, "request_id", None)
        seen_inside["ctx"] = dict(get_context())
        return HttpResponse("ok")

    middleware = RequestContextMiddleware(view)
    response = middleware(RequestFactory().get("/api/ping/"))

    assert response.status_code == 200
    assert isinstance(seen_inside["attr"], str)
    assert re.fullmatch(r"[0-9a-f]{32}", seen_inside["attr"])
    assert seen_inside["ctx"] == {"request_id": seen_inside["attr"]}
    # Not cleared in middleware finally: post-middleware loggers still see request_id.
    assert get_request_id() == seen_inside["attr"]

    request_finished.send(sender=RequestContextMiddleware)
    assert get_context() == {}

    # An exception escaping get_response clears context immediately.
    def exploding_view(_request: HttpRequest) -> HttpResponse:
        bind_context(tenant_id=55)
        raise RuntimeError("escaped")

    with pytest.raises(RuntimeError, match="escaped"):
        RequestContextMiddleware(exploding_view)(RequestFactory().get("/api/boom/"))
    assert get_context() == {}


def test_gunicorn_post_request_clears_context() -> None:
    import runpy

    conf = runpy.run_path(str(ROOT / "deploy" / "gunicorn_conf.py"))
    bind_context(request_id="req-gunicorn", tenant_id=1)
    conf["post_request"](None, None, {}, None)
    assert get_context() == {}


def test_concurrent_requests_never_bleed_context_with_barrier() -> None:
    barrier = threading.Barrier(2, timeout=5)
    results: dict[str, dict[str, Any]] = {}

    def run_request(name: str, tenant_id: int) -> None:
        def view(request: HttpRequest) -> HttpResponse:
            bind_context(tenant_id=tenant_id)
            barrier.wait()
            results[name] = {
                "attr": request.request_id,  # type: ignore[attr-defined]
                "ctx": dict(get_context()),
            }
            return HttpResponse("ok")

        middleware = RequestContextMiddleware(view)
        middleware(RequestFactory().get(f"/{name}/"))
        request_finished.send(sender=RequestContextMiddleware)
        assert get_context() == {}

    t1 = threading.Thread(target=run_request, args=("one", 101))
    t2 = threading.Thread(target=run_request, args=("two", 202))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert results["one"]["attr"] != results["two"]["attr"]
    assert results["one"]["ctx"] == {"request_id": results["one"]["attr"], "tenant_id": 101}
    assert results["two"]["ctx"] == {"request_id": results["two"]["attr"], "tenant_id": 202}


@pytest.mark.django_db
def test_route_policy_binds_authorized_tenant_only_after_auth_succeeds(
    django_user_model: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = django_user_model.objects.create_user(username="ctx-member")
    tenant = Tenant.objects.create(name="Ctx Solar")
    other_tenant = Tenant.objects.create(name="Other Solar")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.VIEWER)

    client = Client()
    client.force_login(member)

    clear_context()
    captured: list[dict[str, Any]] = []
    from pyracast.api import request_context

    def capture_and_clear() -> None:
        snapshot = dict(get_context())
        if snapshot:
            captured.append(snapshot)
        clear_context()

    monkeypatch.setattr(request_context, "clear_context", capture_and_clear)
    try:
        resp_ok = client.get(f"/api/tenants/{tenant.pk}/sites/")
        assert resp_ok.status_code == 200
        assert captured[-1]["tenant_id"] == tenant.pk
        assert captured[-1]["request_id"]
        assert "plant_id" not in captured[-1]

        # Forbidden tenant must NOT bind tenant_id.
        resp_denied = client.get(f"/api/tenants/{other_tenant.pk}/sites/")
        assert resp_denied.status_code == 403
        assert "tenant_id" not in captured[-1]
    finally:
        clear_context()


def test_dramatiq_log_context_middleware_lifecycle_and_broker_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = StubBroker()
    middleware = LogContextMiddleware()
    msg_int: MessageProxy = MessageProxy(
        Message(queue_name="epias", actor_name="fetch_plan", args=(42,), kwargs={}, options={})
    )
    msg_bool: MessageProxy = MessageProxy(
        Message(queue_name="epias", actor_name="fetch_plan", args=(True,), kwargs={}, options={})
    )
    msg_str: MessageProxy = MessageProxy(
        Message(
            queue_name="epias", actor_name="fetch_plan", args=("not-int",), kwargs={}, options={}
        )
    )

    bind_context(stale="yes")
    middleware.before_process_message(broker, msg_int)
    assert get_context() == {
        "actor": "fetch_plan",
        "queue": "epias",
        "message_id": msg_int.message_id,
        "job_id": 42,
    }
    middleware.after_process_message(broker, msg_int, exception=RuntimeError("boom"))
    assert get_context() == {}

    middleware.before_process_message(broker, msg_bool)
    assert "job_id" not in get_context()
    middleware.after_skip_message(broker, msg_bool)
    assert get_context() == {}

    middleware.before_process_message(broker, msg_str)
    assert "job_id" not in get_context()
    middleware.after_process_message(broker, msg_str)
    assert get_context() == {}

    # Verify make_broker registers LogContextMiddleware.
    monkeypatch.setattr(
        "pyracast.background.broker.broker_url", lambda: "amqp://u:p@127.0.0.1:5672/%2F"
    )
    real_broker = make_broker()
    try:
        assert any(isinstance(mw, LogContextMiddleware) for mw in real_broker.middleware)
    finally:
        real_broker.close()


def test_dispatcher_binds_cycle_and_phase_without_bleed_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[dict[str, Any]] = []

    def failing_phase() -> PhaseOutcome:
        observed.append(dict(get_context()))
        raise RuntimeError("phase boom")

    def next_phase() -> PhaseOutcome:
        observed.append(dict(get_context()))
        return PhaseOutcome(published=1)

    monkeypatch.setattr(dispatcher, "close_old_connections", lambda: None)
    monkeypatch.setattr(dispatcher, "record_dispatch_phase", lambda *a, **kw: None)
    monkeypatch.setattr(
        dispatcher,
        "phases",
        lambda _actors, _now, sweep_turn=None: (
            ("first", failing_phase),
            ("second", next_phase),
        ),
    )

    clear_context()
    failures = dispatcher.dispatch_cycle({}, datetime.now(tz=UTC))
    assert failures == ["first"]
    assert get_context() == {}
    assert observed[0]["phase"] == "first"
    assert observed[1]["phase"] == "second"
    assert observed[0]["cycle_id"] == observed[1]["cycle_id"]
    assert re.fullmatch(r"[0-9a-f]{12}", observed[0]["cycle_id"])


def test_gunicorn_gthread_emits_same_request_id_across_api_django_access_and_body() -> None:
    port = _free_port()
    boot = f"""
import os, sys, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
django.setup()
from django.core.wsgi import get_wsgi_application
from django.urls import path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
import pyracast.urls as project_urls

@api_view(["GET"])
@permission_classes([AllowAny])
def boom_view(request):
    raise RuntimeError("CANARY_GUNICORN_500")

@api_view(["GET"])
@permission_classes([AllowAny])
def ok_view(request):
    return Response({{"ok": True}})

project_urls.urlpatterns = [
    path("probe/boom/", boom_view),
    path("probe/ok/", ok_view),
    *project_urls.urlpatterns,
]
application = get_wsgi_application()

from gunicorn.app.base import BaseApplication
import runpy

class ProbeApp(BaseApplication):
    def load_config(self):
        conf = runpy.run_path("deploy/gunicorn_conf.py")
        conf["bind"] = "127.0.0.1:{port}"
        conf["workers"] = 1
        conf["worker_class"] = "gthread"
        conf["threads"] = 1
        for k, v in conf.items():
            if k in self.cfg.settings:
                self.cfg.set(k, v)
    def load(self):
        return application

ProbeApp().run()
"""
    env = {
        key: value for key, value in os.environ.items() if key != "PYRACAST_SECURITY_LOG_PATH"
    } | {
        "DJANGO_SETTINGS_MODULE": "tests.settings",
        "PYRACAST_LOG_LEVEL": "INFO",
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.Popen(  # noqa: S603 -- runs this interpreter with a static probe.
        [sys.executable, "-c", boot],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                assert proc.poll() is None, proc.stderr.read() if proc.stderr else "exited"
                assert time.monotonic() < deadline, "gunicorn failed to listen"
                time.sleep(0.1)

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/probe/boom/", timeout=5)
        try:
            assert exc_info.value.code == 500
            body = json.loads(exc_info.value.read().decode("utf-8"))
        finally:
            exc_info.value.close()
        request_id = body["request_id"]
        assert re.fullmatch(r"[0-9a-f]{32}", request_id)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/probe/ok/", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True}

        long_path = "/probe/ok/" + "a" * 600
        with pytest.raises(urllib.error.HTTPError) as long_exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}{long_path}", timeout=5)
        long_exc.value.close()

        signed_tok = "12345678-1234-5678-1234-567812345678:CANARY_ONECLICK_SIG"
        with pytest.raises(urllib.error.HTTPError) as tok_exc:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/forecast-email/one-click/{signed_tok}/", timeout=5
            )
        tok_exc.value.close()
    finally:
        proc.terminate()
        stdout, stderr = proc.communicate(timeout=10)

    def parse_stream(text: str) -> list[tuple[str, dict[str, Any]]]:
        parsed: list[tuple[str, dict[str, Any]]] = []
        for line in text.splitlines():
            match = HEADER_BODY.fullmatch(line)
            if match is not None:
                parsed.append((match.group(1), json.loads(match.group(2))))
        return parsed

    out_records = parse_stream(stdout)
    err_records = parse_stream(stderr)

    api_500 = [
        body
        for name, body in err_records
        if name == "pyracast.api" and body.get("event") == "api_server_error"
    ]
    django_500 = [
        body
        for name, body in err_records
        if name == "django.request"
        and str(body.get("message", "")).startswith("Internal Server Error")
    ]
    access_500 = [
        body
        for name, body in out_records
        if name == "gunicorn.access" and "/probe/boom/" in str(body.get("message", ""))
    ]
    access_ok = [
        body
        for name, body in out_records
        if name == "gunicorn.access" and str(body.get("message", "")).endswith(" GET /probe/ok/")
    ]

    assert len(api_500) == 1
    assert len(django_500) == 1
    assert len(access_500) == 1
    assert len(access_ok) == 1
    assert api_500[0]["request_id"] == request_id
    assert django_500[0]["request_id"] == request_id
    assert access_500[0]["request_id"] == request_id
    assert access_ok[0]["request_id"] != request_id
    access_long = [
        body
        for name, body in out_records
        if name == "gunicorn.access" and "/probe/ok/aaa" in str(body.get("message", ""))
    ]
    assert len(access_long) == 1
    assert str(access_long[0]["message"]).startswith("404 ")
    assert access_long[0]["truncated"] is True
    assert "CANARY_GUNICORN_500" not in stdout
    assert "CANARY_GUNICORN_500" not in stderr
    assert "CANARY_ONECLICK_SIG" not in stdout
    assert "CANARY_ONECLICK_SIG" not in stderr
