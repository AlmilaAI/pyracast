from typing import Any, cast

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client, override_settings

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.eic import EIC_ALPHABET, AcceptedEic, check_eic
from pyracast.metering.directory_models import DirectoryHead, DirectoryRefresh, DirectoryScope
from tests.support.domain import System, make_system
from tests.support.market_directory import hold_directory

pytestmark = pytest.mark.django_db(transaction=True)

NOT_HELD = {"plants": [], "more": False, "list_held": False}


def code(number: int) -> str:
    identifier = f"40W{number:012d}"
    return next(
        identifier + last
        for last in EIC_ALPHABET
        if check_eic(identifier + last) == AcceptedEic(identifier + last)
    )


def signed_in(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def search(system: System, name: str, client: Client | None = None) -> Any:
    return (client or signed_in(system.member)).get(
        f"/api/tenants/{system.tenant.pk}/registered-plants/", {"name": name}
    )


def names(response: Any) -> list[str]:
    assert response.status_code == 200, response.content
    return [plant["name"] for plant in response.json()["plants"]]


@pytest.mark.parametrize(
    ("registered", "typed"),
    [
        ("Iş\u0131k GES", "ISIK"),
        ("ISIK GES", "\u0131ş\u0131k"),
        ("IŞIK GES", "isik ges"),
        ("İNCİRLİ GES", "incirli"),
        ("Incirli GES", "İNCİR"),
        ("ÇAĞLAYAN GÜNEŞ ÖZÜ", "caglayan gunes ozu"),
        ("Caglayan Gunes Ozu", "ÇAĞLAYAN GÜNEŞ ÖZÜ"),
        ("Güneş", "Gu\u0308nes\u0327"),
        ("IŞIK-1 ENERJİ GES", " \u0131ş\u0131k  ges "),
    ],
)
def test_a_plant_is_found_however_its_turkish_letters_are_typed(
    registered: str, typed: str
) -> None:
    hold_directory([(registered, "S1", code(1)), ("Unrelated", "S2", code(2))])
    response = search(make_system(), typed)
    assert response.json() == {
        "plants": [{"name": registered, "code": code(1), "known_facts": None}],
        "more": False,
        "list_held": True,
    }


def test_the_short_name_finds_a_plant_and_stands_in_for_a_blank_name() -> None:
    hold_directory(
        [(" ", "Sar\u0131tepe", code(1)), ("Sar\u0131 Tepe Enerji", "SARITEPE 2", code(2))]
    )
    assert names(search(make_system(), "saritepe")) == ["Sar\u0131 Tepe Enerji", "Sar\u0131tepe"]


def test_the_closest_names_come_first_and_a_further_one_is_told() -> None:
    system = make_system()
    close = [(f"Ova {number}", "S", code(number)) for number in range(1, 7)]
    inside, words = ("Büyük Ova 1", "S", code(20)), ("Ovac\u0131k Güneş 1", "S", code(21))
    hold_directory([words, inside, *reversed(close)])
    exact = search(system, "ova")
    assert names(exact) == [*(name for name, _, _ in close), "Ovac\u0131k Güneş 1", "Büyük Ova 1"]
    assert exact.json()["more"] is False
    assert names(search(system, "ova 1")) == ["Ova 1", "Büyük Ova 1", "Ovac\u0131k Güneş 1"]

    hold_directory([words, inside, *close, ("Yeni Ova", "S", code(22))])
    capped = search(system, "ova")
    assert len(names(capped)) == 8
    assert capped.json()["more"] is True


def test_wildcard_characters_are_plain_characters() -> None:
    system = make_system()
    hold_directory([("Ova_1 %50", "S", code(1)), ("Ovax1 950", "S", code(2))])
    assert names(search(system, "ova_1")) == ["Ova_1 %50"]
    assert names(search(system, "%50")) == ["Ova_1 %50"]
    assert names(search(system, "%%%")) == []


def test_only_the_current_real_time_list_answers() -> None:
    system = make_system()
    assert search(system, "ova").json() == NOT_HELD
    hold_directory([("Ova Settlement", "S", code(1))], DirectoryScope.SETTLEMENT)
    DirectoryHead.objects.create(scope=DirectoryScope.REALTIME)
    assert search(system, "ova").json() == NOT_HELD
    hold_directory([("Ova Old", "S", code(2))])
    hold_directory([("Ova New", "S", code(2))])
    assert names(search(system, "ova")) == ["Ova New"]
    assert names(search(system, "old")) == []


def test_a_plant_whose_code_would_be_refused_is_left_out() -> None:
    good = code(1)
    mistyped = good[:-1] + ("A" if good[-1] != "A" else "B")
    hold_directory(
        [
            ("Ova Mistyped", "S", mistyped),
            ("Ova Short", "S", good[:15]),
            ("Ova Without", "S", ""),
            ("Ova Spaced", "S", f"{good[:5]} {good[5:]}"),
            ("Ova Good", "S", f" {good.lower()} "),
        ]
    )
    assert search(make_system(), "ova").json()["plants"] == [
        {"name": "Ova Good", "code": good, "known_facts": None}
    ]


@pytest.mark.parametrize("name", ["", "ov", "  ov  ", "o\u0308z", "\u0300\u0301\u0302", "o" * 101])
def test_a_name_of_under_three_letters_or_an_overlong_one_is_refused(name: str) -> None:
    hold_directory([("Ova", "S", code(1))])
    response = search(make_system(), name)
    assert response.status_code == 400
    assert list(response.json()["fields"]) == ["name"]


def test_only_the_workspace_administrator_may_search() -> None:
    hold_directory([("Ova", "S", code(1))])
    system, other = make_system(), make_system(label="other")
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    answers = {
        "viewer": search(system, "ova", signed_in(viewer)),
        "stranger": search(system, "ova", signed_in(User.objects.create_user(username="x"))),
        "other": search(system, "ova", signed_in(other.member)),
        "signed out": search(system, "ova", Client()),
    }
    assert {who: answer.status_code for who, answer in answers.items()} == {
        "viewer": 403,
        "stranger": 403,
        "other": 403,
        "signed out": 401,
    }


def test_a_search_reads_only_the_held_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_: object, **__: object) -> None:
        pytest.fail("a search asked the market")

    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", refused)
    monkeypatch.setattr("pyracast.metering.client.get_epias_client", refused)
    system = make_system()
    assert search(system, "ova").json() == NOT_HELD
    assert not DirectoryHead.objects.exists()
    hold_directory([("Ova", "S", code(1))])
    assert names(search(system, "ova")) == ["Ova"]
    assert not DirectoryRefresh.objects.exists()


def test_searching_has_a_budget_of_its_own() -> None:
    system = make_system()
    client = signed_in(system.member)
    rates = cast(dict[str, str], settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
    with override_settings(
        REST_FRAMEWORK={
            **settings.REST_FRAMEWORK,
            "DEFAULT_THROTTLE_RATES": {**rates, "plant_search": "1/min"},
        }
    ):
        assert search(system, "ova", client).status_code == 200
        throttled = search(system, "ova", client)
        sites = client.get(f"/api/tenants/{system.tenant.pk}/sites/")
    assert (throttled.status_code, throttled.json()["code"]) == (429, "throttled")
    assert sites.status_code == 200


def test_a_plant_is_found_by_eic_code_and_returns_known_public_facts() -> None:
    hamal_eic = "40W0000000123055"
    other_eic = code(5)
    hold_directory([("HAMAL GES", "HAMAL", hamal_eic), ("Other Solar", "OTH", other_eic)])
    system = make_system()

    for query in (
        hamal_eic,
        hamal_eic.lower(),
        "40W0 0000 0012 3055",
        "40W0000000123",
        "123055",
    ):
        response = search(system, query)
        assert response.status_code == 200, response.content
        [hit] = response.json()["plants"]
        assert hit["code"] == hamal_eic
        assert hit["name"] == "HAMAL GES"
        assert hit["known_facts"]["name"] == "Hamal GES"
        assert hit["known_facts"]["province"] == "Sivas"
        assert hit["known_facts"]["mount_card"] == "ground_fixed"
        assert hit["known_facts"]["direction"] == "south"
        assert hit["known_facts"]["dc_capacity_mw"] == 10.9
        assert hit["known_facts"]["permitted_power_mw"] == 9.0
        assert hit["known_facts"]["seller"] == "aggregator"
        assert hit["known_facts"]["scheme"] == "yekdem"
        assert hit["known_facts"]["scheme_ends_on"] == "2028-12-31"

    other_hit = search(system, other_eic).json()["plants"][0]
    assert other_hit == {"name": "Other Solar", "code": other_eic, "known_facts": None}
