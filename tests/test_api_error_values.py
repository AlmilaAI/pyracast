import json
import re
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path

import pytest

from pyracast.accounts import middleware

OPENAPI = Path(__file__).resolve().parents[1] / "web" / "openapi.json"


@pytest.mark.parametrize("path", ["//outside.example/admin/", "///outside.example/admin/"])
def test_busy_navigation_reloads_on_the_same_origin(path: str) -> None:
    from django.test import RequestFactory

    request = RequestFactory().get("/admin/?q=solar")
    request.path = path
    response = middleware._busy_page(request)
    assert response["Refresh"] == "1; url=/outside.example/admin/?q=solar&session_retry=1"


def test_every_openapi_operation_declares_the_shared_error_body() -> None:
    from pyracast.api.schema import error_components

    result = error_components(
        {
            "paths": {
                "/api/example/": {
                    "summary": "Example API",
                    "parameters": [],
                    "get": {"responses": {"200": {"description": "OK"}}},
                }
            }
        }
    )
    responses = result["paths"]["/api/example/"]["get"]["responses"]
    assert responses["200"] == {"description": "OK"}
    assert responses["default"] == {
        "description": "API failure.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
    }

    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    schema["paths"]["/api/example/"] = result["paths"]["/api/example/"]
    for path in schema["paths"].values():
        for method in ("get", "post", "put", "patch", "delete", "head", "options", "trace"):
            if method in path:
                assert path[method]["responses"]["default"] == responses["default"]
    assert result["paths"]["/api/example/"]["summary"] == "Example API"
    assert result["paths"]["/api/example/"]["parameters"] == []


def test_validation_errors_identify_each_item_in_a_list() -> None:
    from rest_framework.exceptions import ValidationError

    from pyracast.api.errors import api_error

    error = api_error(
        ValidationError({"plants": [{"name": ["Required."]}, {"name": ["Too long."]}]}),
        None,
        "-",
    )
    assert error.body() == {
        "code": "invalid_request",
        "message": "Check the highlighted values and try again.",
        "fields": {"plants.0.name": "Required.", "plants.1.name": "Too long."},
    }


@pytest.mark.parametrize("content", [b"{", b"[]", b"null", b'"private detail"'])
@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("en", "Something went wrong. Try again."),
        ("tr", "Bir sorun oluştu. Tekrar deneyin."),
    ],
)
def test_non_object_error_responses_receive_the_localized_contract(
    content: bytes, language: str, message: str
) -> None:
    from django.http import HttpResponse
    from django.test import RequestFactory

    from pyracast.api.errors import with_error_contract

    response = HttpResponse(content, status=502, content_type="application/json")
    request = RequestFactory().get("/api/example/", HTTP_ACCEPT_LANGUAGE=language)
    result = with_error_contract(request, response)
    assert result is response
    assert result.status_code == 502
    body = json.loads(result.content)
    assert re.fullmatch(r"[a-f0-9]{32}", body["request_id"])
    assert body == {
        "code": "server_error",
        "message": message,
        "request_id": body["request_id"],
    }


def test_unmapped_client_status_has_a_localized_contract_without_a_length_header() -> None:
    from django.http import HttpResponse
    from django.test import RequestFactory

    from pyracast.api.errors import with_error_contract

    request = RequestFactory().get("/api/example/", HTTP_ACCEPT_LANGUAGE="en")
    response = HttpResponse('{"status": 418}', status=418, content_type="application/json")
    result = with_error_contract(request, response)
    assert result.status_code == 418
    assert "Content-Length" not in result
    assert json.loads(result.content) == {
        "status": 418,
        "code": "bad_request",
        "message": "Something went wrong. Try again.",
    }


def test_error_bodies_beyond_the_parse_bound_are_left_alone() -> None:
    from django.http import HttpResponse
    from django.test import RequestFactory

    from pyracast.api.errors import with_error_contract

    content = json.dumps({"status": 400, "padding": "x" * 1_000_000}).encode()
    response = HttpResponse(content, status=400, content_type="application/json")
    response["ETag"] = '"original"'
    response.set_cookie("example", "original")
    result = with_error_contract(RequestFactory().get("/api/example/"), response)
    assert result is response
    assert result.content == content
    assert result["ETag"] == '"original"'
    assert result.cookies["example"].value == "original"


def test_rewritten_error_bodies_drop_the_stale_entity_tag() -> None:
    from django.http import HttpResponse, HttpResponseNotAllowed
    from django.test import RequestFactory

    from pyracast.api.errors import refuse_in_place, with_error_contract
    from pyracast.errors import ErrorCode

    request = RequestFactory().get("/api/example/")
    rewritten = HttpResponse('{"status": 400}', status=400, content_type="application/json")
    rewritten["ETag"] = '"before"'
    assert "ETag" not in with_error_contract(request, rewritten)
    refused = HttpResponseNotAllowed(["GET"])
    refused["ETag"] = '"before"'
    assert "ETag" not in refuse_in_place(request, refused, ErrorCode.METHOD_NOT_ALLOWED)


@pytest.mark.parametrize("header", ["Content-Encoding", "Content-MD5"])
def test_rewritten_error_bodies_drop_stale_representation_headers(header: str) -> None:
    from django.http import HttpResponse, HttpResponseNotAllowed
    from django.test import RequestFactory

    from pyracast.api.errors import refuse_in_place, with_error_contract
    from pyracast.errors import ErrorCode

    request = RequestFactory().get("/api/example/")
    rewritten = HttpResponse('{"status": 400}', status=400, content_type="application/json")
    rewritten[header] = "before"
    assert header not in with_error_contract(request, rewritten)
    refused = HttpResponseNotAllowed(["GET"])
    refused[header] = "before"
    assert header not in refuse_in_place(request, refused, ErrorCode.METHOD_NOT_ALLOWED)


def test_framework_refusals_preserve_existing_transport_headers() -> None:
    from django.http import HttpResponseNotAllowed
    from django.test import RequestFactory

    from pyracast.api.errors import refuse_in_place
    from pyracast.errors import ErrorCode

    response = HttpResponseNotAllowed(["GET"])
    response["Retry-After"] = "3"
    response["WWW-Authenticate"] = "Session"
    result = refuse_in_place(
        RequestFactory().get("/api/example/", HTTP_ACCEPT_LANGUAGE="en"),
        response,
        ErrorCode.METHOD_NOT_ALLOWED,
    )
    assert result is response
    assert result.status_code == 405
    assert result["Allow"] == "GET"
    assert result["Retry-After"] == "3"
    assert result["WWW-Authenticate"] == "Session"
    assert json.loads(result.content) == {
        "code": "method_not_allowed",
        "message": "Something went wrong. Try again.",
    }


@pytest.mark.parametrize(
    ("raw_body", "expected_cause"),
    [
        (b'{"energy": ', json.JSONDecodeError),
        (b'{"energy": 1e99999999999999999999}', InvalidOperation),
        (b'{"energy": NaN}', ValueError),
        (b"\xff", UnicodeDecodeError),
    ],
    ids=["malformed", "exponent-overflow", "bare-nan", "invalid-utf8"],
)
def test_decimal_json_parser_raises_fixed_parse_error_with_chained_cause(
    raw_body: bytes,
    expected_cause: type[Exception],
) -> None:
    from rest_framework.exceptions import ParseError

    from pyracast.api.parsers import DecimalJSONParser

    parser = DecimalJSONParser()
    assert parser.parse(BytesIO(b'{"energy": 1.25}')) == {"energy": Decimal("1.25")}

    with pytest.raises(ParseError) as exc_info:
        parser.parse(BytesIO(raw_body))

    detail = str(exc_info.value.detail)
    assert detail == "Malformed JSON."
    assert isinstance(exc_info.value.__cause__, expected_cause)
    assert str(exc_info.value.__cause__) not in detail
    for leaked in (
        "JSON parse error",
        "line ",
        "column ",
        "char ",
        "NaN",
        "1e99999999999999999999",
        "InvalidOperation",
        "DecimalException",
        "JSONDecodeError",
        "UnicodeDecodeError",
        "ValueError",
    ):
        assert leaked not in detail


@pytest.mark.parametrize("name", ["JSONParser", "DecimalJSONParser"])
def test_a_body_nested_beyond_the_stack_is_malformed(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rest_framework.exceptions import ParseError

    from pyracast.api import parsers

    # How deep the decoder gets depends on the stack of the machine.
    def too_deep(*_args: object, **_kwargs: object) -> None:
        raise RecursionError

    monkeypatch.setattr(json, "load", too_deep)

    with pytest.raises(ParseError, match="Malformed JSON"):
        getattr(parsers, name)().parse(BytesIO(b"[]"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["preview/", ""])
def test_deeply_nested_json_bodies_return_400_without_server_error(
    path: str, caplog: pytest.LogCaptureFixture
) -> None:
    from django.test import Client

    client = Client(raise_request_exception=False)
    caplog.clear()
    answer = client.post(
        "/api/email-refusals/" + path,
        b"[" * 100_000,
        content_type="application/json",
    )
    assert answer.status_code == 400
    assert answer.json()["code"] == "bad_request"
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.django_db(transaction=True)
def test_deeply_nested_json_body_on_decimal_route_returns_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test import Client

    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    client = Client(raise_request_exception=False)
    client.force_login(system.member)
    answer = client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production/changes/",
        b"[" * 100_000,
        content_type="application/json",
    )
    assert answer.status_code == 400
    assert answer.json()["code"] == "bad_request"
