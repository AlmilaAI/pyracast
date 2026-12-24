import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from tests.support.admin_setup import form_fields, submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import make_system

pytestmark = pytest.mark.django_db
ROOT = Path(__file__).resolve().parents[1]
ARTWORK = json.loads(
    (ROOT / "web" / "tests" / "support" / "brand-artwork.json").read_text(encoding="utf-8")
)
DEEP_LINK = "/admin/plants/7/?tab=review"
HOSTILE = [
    "https://elsewhere.example/admin/",
    "//elsewhere.example/admin/",
    "/\\elsewhere.example/admin/",
    "\\\\elsewhere.example/admin/",
    "/%5celsewhere.example/admin/",
    "http://testserver@elsewhere.example/admin/",
    "http://elsewhere.example@testserver/admin/",
    "javascript:alert(1)//admin/",
    "/admin/../app/",
    "/admin/%2e%2e/app/",
    "/admin/%2E%2E%2Fapp/",
    "/admin/.%2e/app/",
    "/admin//elsewhere.example/",
    "/admin/%2F%2Felsewhere.example/",
    "/admin/\r\nSet-Cookie: x=1",
    "/admin/%0d%0aLocation:%20https://elsewhere.example/",
    "/admin/\x00",
    " /admin/plants/7/",
    "/admin/plants/7/ ",
    "/admin/plants/7/\x85Set-Cookie: x=1",
    "/admin/plants/7/%C2%85",
    "/admin/plants/7/\u2028",
    "/admin/plants/7/\u202e",
    "/app/w/",
    "",
]


def login(client: Client, target: str) -> str:
    response = client.get(reverse("admin:login"), {"next": target})
    assert response.status_code == 302
    return str(response["Location"])


def handoff_target(location: str) -> str:
    parts = urlsplit(location)
    assert parts.path == "/app/"
    (target,) = parse_qs(parts.query)["next"]
    return target


def test_a_deep_link_into_the_console_survives_sign_in() -> None:
    anonymous = Client()

    redirected = anonymous.get(DEEP_LINK)
    assert redirected.status_code == 302
    handoff = anonymous.get(redirected["Location"])

    assert handoff_target(handoff["Location"]) == DEEP_LINK
    signed_in, _ = verified_admin()
    assert login(signed_in, DEEP_LINK) == DEEP_LINK


@pytest.mark.parametrize("target", HOSTILE)
def test_a_return_address_outside_the_console_is_replaced_by_the_overview(target: str) -> None:
    signed_in, _ = verified_admin()

    assert handoff_target(login(Client(), target)) == "/admin/"
    assert login(signed_in, target) == "/admin/"
    language = signed_in.post(
        reverse("admin:workspace_language"), {"language": "tr", "next": target}
    )
    assert language["Location"] == "/admin/"


def test_the_console_sign_in_is_never_cached() -> None:
    response = Client().get(reverse("admin:login"), {"next": DEEP_LINK})

    assert "no-store" in response["Cache-Control"]


def test_an_account_without_console_access_is_recorded_and_sent_to_the_application(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = Client()
    client.force_login(User.objects.create_user(username="customer", email="c@example.com"))

    with caplog.at_level("INFO", logger="pyracast.security"):
        response = client.get(reverse("admin:login"), {"next": DEEP_LINK})

    assert response["Location"] == "/app/"
    (refusal,) = [
        json.loads(record.getMessage())
        for record in caplog.records
        if '"event": "authorization_denied"' in record.getMessage()
    ]
    assert (refusal["reason"], refusal["view"]) == ("platform_admin_required", "admin/login/")


@pytest.mark.parametrize("identity", ["demoted", "factor_removed", "customer", "anonymous"])
def test_signing_out_ends_any_session(identity: str) -> None:
    if identity == "anonymous":
        client = Client()
    elif identity == "customer":
        client = Client()
        client.force_login(User.objects.create_user(username="customer"))
    else:
        client, user = verified_admin()
        if identity == "demoted":
            User.objects.filter(pk=user.pk).update(is_superuser=False)
        else:
            Authenticator.objects.filter(user=user).delete()

    response = client.post(reverse("admin:logout"))

    assert (response.status_code, response["Location"]) == (302, "/app/")
    assert client.get("/api/session/").json()["user"] is None


def test_signing_out_needs_a_post_with_its_form_token() -> None:
    client, _ = verified_admin(enforce_csrf_checks=True)

    assert client.get(reverse("admin:logout")).status_code == 405
    assert client.post(reverse("admin:logout")).status_code == 403
    assert client.get("/api/session/").json()["user"] is not None


@pytest.mark.parametrize(
    "name", ["admin:index", "admin:workspace_plants", "admin:workspace_operations"]
)
def test_read_pages_refuse_writes(name: str) -> None:
    client, _ = verified_admin()

    assert client.post(reverse(name)).status_code == 405


def test_the_console_rail_draws_the_brand_mark_beside_its_name() -> None:
    client, _ = verified_admin()

    page = client.get(reverse("admin:index")).content.decode()

    rail = page.split('<a class="brand"', 1)[1].split("</a>", 1)[0]
    mark = ARTWORK["mark"]
    elements = re.findall(r"<(\w+)([^>]*)>", rail)
    assert [tag for tag, _ in elements] == ["svg", "path", "path", "span"]
    assert elements[1:] == [
        ("path", f' class="brand-mark-sun" d="{mark["sun"]}"/'),
        ("path", f' class="brand-mark-bar" d="{mark["bar"]}"/'),
        ("span", ""),
    ]
    root = elements[0][1]
    assert re.fullmatch(r'(\s[\w-]+="[^"]*")*', root)
    assert dict(re.findall(r'\s([\w-]+)="([^"]*)"', root)) == {
        "class": "brand-mark",
        "viewBox": mark["viewBox"],
        "width": "25",
        "height": "28",
        "aria-hidden": "true",
        "focusable": "false",
    }
    stylesheet = (ROOT / "src/pyracast/regions/static/pyracast/admin-workspace.css").read_text(
        encoding="utf-8"
    )
    tokens = dict(re.findall(r"^\s*(--[\w-]+): (#\w+);$", stylesheet, re.MULTILINE))
    fills = dict(
        re.findall(r"^\.brand-mark-(\w+) \{\n    fill: var\((--[\w-]+)\);", stylesheet, re.M)
    )
    assert {part: tokens[token] for part, token in fills.items()} == {
        "sun": ARTWORK["colours"]["sun"],
        "bar": ARTWORK["colours"]["light"],
    }
    assert 'aria-hidden="true"' in rail
    assert "Pyracast console" in rail


@pytest.mark.django_db(transaction=True)
def test_a_successful_plant_approval_reports_success() -> None:
    system = make_system()
    submitted_plant(system)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))

    saved = client.post(
        url, {**form_fields(client.get(url).content, "approve"), "action": "approve"}
    )

    assert saved.status_code == 302
    assert 'class="notice notice--success"' in client.get(url).content.decode()
