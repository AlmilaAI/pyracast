import json
from datetime import date

import httpx
import pytest
from django.contrib.auth.models import User
from django.utils.translation import override

from pyracast.epias import AUTH_URL, BASE_URL, EpiasClient, EpiasError
from pyracast.errors import ForbiddenError
from pyracast.metering.models import MarketAccount
from pyracast.platform_admin.official_schedule_catalog import (
    MAX_CATALOG_OPTIONS,
    ScheduleCatalogForm,
)
from tests.support.epias import PASSWORD, TICKET, USERNAME

DAY = date(2025, 12, 2)
ORG = 31


def unit(identifier: int, *, eic: str | None = "", name: str | None = None) -> dict[str, object]:
    return {
        "id": identifier,
        "eic": f"40W{identifier:012d}X" if eic == "" else eic,
        "name": name,
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("selector", "visible"),
    [
        ("", [31, 32]),
        ("32", [32]),
        ("40w000000000031x", [31]),
        ("99", []),
    ],
)
def test_catalog_lists_only_verified_options_and_optional_exact_match(
    selector: str, visible: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    visited = []
    ambiguous = "40W000000000034X"

    def respond(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url))
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert str(request.url) == f"{BASE_URL}/uevcb-list"
        assert request.method == "POST"
        assert request.headers["TGT"] == TICKET
        assert json.loads(request.content) == {
            "organizationId": ORG,
            "startDate": "2025-12-02T00:00:00+03:00",
        }
        return httpx.Response(
            200,
            json={
                "items": [
                    unit(32, name="Second unit"),
                    unit(31),
                    unit(33, eic=None),
                    unit(34, eic=ambiguous),
                    unit(35, eic=ambiguous),
                    unit(36, eic="invalid"),
                    unit(37, name="a" * 301),
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(
            "pyracast.platform_admin.official_schedule_catalog.get_epias_client", lambda: provider
        )
        form = ScheduleCatalogForm(
            {"organization_id": ORG, "effective_date": DAY, "unit": selector}
        )
        assert form.is_valid()
        operator = User.objects.create(username="operator", is_staff=True, is_superuser=True)
        catalog = form.lookup(actor=operator)
    assert (catalog.organization_id, catalog.effective_date) == (ORG, DAY)
    assert [choice.id for choice in catalog.units] == visible
    assert [(choice.id, choice.name) for choice in catalog.units] == [
        (identifier, "Second unit" if identifier == 32 else None) for identifier in visible
    ]
    assert not catalog.has_more
    assert visited == [AUTH_URL, f"{BASE_URL}/uevcb-list"]


@pytest.mark.django_db(transaction=True)
def test_catalog_caps_list_without_hiding_an_exact_match() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(
            200,
            json={
                "items": [unit(index) for index in reversed(range(1, MAX_CATALOG_OPTIONS + 2))],
            },
        )

    actor = User.objects.create(username="operator", is_staff=True, is_superuser=True)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        form = ScheduleCatalogForm({"organization_id": ORG, "effective_date": DAY})
        catalog = form.lookup(actor=actor, client=provider)
        exact = ScheduleCatalogForm(
            {
                "organization_id": ORG,
                "effective_date": DAY,
                "unit": str(MAX_CATALOG_OPTIONS + 1),
            }
        ).lookup(actor=actor, client=provider)
    assert [choice.id for choice in catalog.units] == list(range(1, MAX_CATALOG_OPTIONS + 1))
    assert catalog.has_more
    assert [choice.id for choice in exact.units] == [MAX_CATALOG_OPTIONS + 1]
    assert not exact.has_more


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"organization_id": 0}, "organization_id"),
        ({"organization_id": 2**63}, "organization_id"),
        ({"effective_date": date.max}, "effective_date"),
        ({"unit": "40W000"}, "unit"),
        ({"unit": "0"}, "unit"),
        ({"unit": str(2**63)}, "unit"),
    ],
)
def test_invalid_catalog_request_never_queries_provider(
    changes: dict[str, object], field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "pyracast.platform_admin.official_schedule_catalog.get_epias_client",
        lambda: pytest.fail("Malformed catalog request must not create a client"),
    )
    form = ScheduleCatalogForm({"organization_id": ORG, "effective_date": DAY} | changes)
    assert not form.is_valid()
    assert field in form.errors
    with pytest.raises(ValueError, match="valid market catalog request"):
        form.lookup(actor=User(is_staff=True, is_superuser=True))


def test_catalog_requires_platform_user_before_provider_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "pyracast.platform_admin.official_schedule_catalog.get_epias_client",
        lambda: pytest.fail("Nonplatform user must not create a client"),
    )
    form = ScheduleCatalogForm({"organization_id": ORG, "effective_date": DAY})
    assert form.is_valid()
    with pytest.raises(ForbiddenError):
        form.lookup(actor=User())


def test_native_date_input_keeps_iso_values_in_turkish() -> None:
    with override("tr"):
        display = ScheduleCatalogForm(initial={"effective_date": DAY})
        assert 'value="2025-12-02"' in str(display["effective_date"])
        entered = ScheduleCatalogForm({"organization_id": ORG, "effective_date": "2025-12-02"})
        assert entered.is_valid()
        assert entered.cleaned_data["effective_date"] == DAY


@pytest.mark.django_db(transaction=True)
def test_catalog_refuses_the_result_when_authority_changes_during_the_read() -> None:
    operator = User.objects.create(username="operator", is_staff=True, is_superuser=True)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        User.objects.filter(pk=operator.pk).update(is_superuser=False)
        return httpx.Response(200, json={"items": [unit(31)]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        form = ScheduleCatalogForm({"organization_id": ORG, "effective_date": DAY})
        with pytest.raises(EpiasError, match="market_account_unavailable"):
            form.lookup(actor=operator, client=client)
    assert requests == [AUTH_URL, f"{BASE_URL}/uevcb-list"]
    assert MarketAccount.objects.get().lease_token is None
