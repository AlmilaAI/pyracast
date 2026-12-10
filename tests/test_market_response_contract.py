import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from pyracast.epias import (
    AUTH_URL,
    TIMEZONE,
    EpiasClient,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    EpiasScheduleUnit,
)
from tests.support.epias import PASSWORD, PLANT, TICKET, USERNAME

DAY = date(2026, 11, 9)
SETTLEMENT = EpiasPlant(5011621, PLANT.eic, PLANT.name, PLANT.short_name)
ORG = 37
UNIT = 841
UNIT_EIC = "40W000000000841Z"
Answer = Callable[[httpx.Request], object]


def meter_rows(call: str, count: int = 24, **changes: object) -> list[dict[str, object]]:
    start = datetime.combine(DAY, datetime.min.time(), TIMEZONE)
    return [
        {
            "date": (start + timedelta(hours=hour)).isoformat(),
            "hour": hour if call == "settlement_injection" else f"{hour:02}:00",
            "total": 1.5,
            **changes,
        }
        for hour in range(count)
    ]


def plan_rows(**changes: object) -> list[dict[str, object]]:
    return [
        {
            "date": f"{DAY.isoformat()}T{hour:02}:00:00+03:00",
            "time": f"{hour:02}:00",
            "gunes": 2.5,
            "toplam": 2.5,
            **changes,
        }
        for hour in range(24)
    ]


def renamed(rows: list[dict[str, object]], old: str, new: str) -> list[dict[str, object]]:
    return [{(new if key == old else key): value for key, value in row.items()} for row in rows]


def paged(rows: list[dict[str, object]], size: int) -> Answer:
    def answer(request: httpx.Request) -> object:
        number = json.loads(request.content)["page"]["number"]
        return {
            "items": rows[(number - 1) * size : number * size],
            "page": {"number": number, "size": size, "total": len(rows)},
        }

    return answer


def client_for(answer: Answer, requests: list[str], *, page_size: int = 100) -> EpiasClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        requests.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json=answer(request))

    return EpiasClient(
        httpx.Client(transport=httpx.MockTransport(handle)),
        username=USERNAME,
        password=PASSWORD,
        page_size=page_size,
    )


def read(call: str, client: EpiasClient) -> object:
    if call == "realtime_generation":
        return client.fetch_day(PLANT, DAY)
    if call == "settlement_injection":
        return client.fetch_settlement(SETTLEMENT, DAY, DAY)
    return client.first_kgup(ORG, UNIT, DAY)


def assert_changed(error: EpiasError, call: str) -> None:
    assert str(error) == "epias_response_changed"
    assert error.retryable is False
    assert error.received is True
    assert error.call == call


@pytest.mark.parametrize("call", ["realtime_generation", "settlement_injection"])
def test_a_meter_answer_whose_energy_key_is_in_no_row_is_a_changed_answer(call: str) -> None:
    requests: list[str] = []
    client = client_for(paged(renamed(meter_rows(call), "total", "toplam"), 100), requests)
    with pytest.raises(EpiasError) as error:
        read(call, client)
    assert_changed(error.value, call)
    assert len(requests) == 1


def test_a_settlement_answer_missing_its_energy_key_on_every_page_is_a_changed_answer() -> None:
    requests: list[str] = []
    rows = renamed(meter_rows("settlement_injection"), "total", "toplam")
    client = client_for(paged(rows, 1), requests, page_size=1)
    with pytest.raises(EpiasError) as error:
        read("settlement_injection", client)
    assert_changed(error.value, "settlement_injection")
    assert len(requests) == 24


def test_a_plan_answer_whose_solar_key_is_in_no_row_is_a_changed_answer() -> None:
    requests: list[str] = []
    client = client_for(paged(renamed(plan_rows(), "gunes", "gunesEnerjisi"), 100), requests)
    with pytest.raises(EpiasError) as error:
        read("plan", client)
    assert_changed(error.value, "plan")


@pytest.mark.parametrize(
    ("call", "answer"),
    [
        pytest.param(
            "realtime_generation",
            {"items": [], "page": {"number": 1, "size": 100, "total": 0}},
            id="realtime-empty",
        ),
        pytest.param(
            "settlement_injection",
            json.loads(
                (
                    Path(__file__).parent / "fixtures" / "epias_settlement_unpublished.json"
                ).read_text()
            ),
            id="settlement-unpublished",
        ),
        pytest.param("plan", {"items": []}, id="plan-empty"),
    ],
)
def test_an_empty_answer_stays_unpublished_rather_than_changed(call: str, answer: object) -> None:
    result = read(call, client_for(lambda _: answer, []))
    assert getattr(result, "readings", getattr(result, "hours", None)) == ()


@pytest.mark.parametrize("call", ["realtime_generation", "settlement_injection"])
def test_a_row_without_its_energy_key_beside_rows_with_it_is_a_missing_hour(call: str) -> None:
    rows = meter_rows(call, 3)
    del rows[1]["total"]
    result = read(call, client_for(paged(rows, 100), []))
    assert isinstance(result, EpiasDay)
    assert [reading.total for reading in result.readings] == [
        Decimal("1.5"),
        None,
        Decimal("1.5"),
    ]


def test_an_energy_key_absent_on_the_first_page_and_present_on_the_second_passes() -> None:
    rows = meter_rows("realtime_generation", 2)
    del rows[0]["total"]
    result = client_for(paged(rows, 1), [], page_size=1).fetch_day(PLANT, DAY)
    assert [reading.total for reading in result.readings] == [None, Decimal("1.5")]


UNIT_ROW = {"id": UNIT, "name": "Unit 1"}


@pytest.mark.parametrize(
    ("answer", "read_catalogue", "expected"),
    [
        pytest.param(
            {"items": [UNIT_ROW]},
            lambda client: client.schedule_units(ORG, DAY),
            (EpiasScheduleUnit(UNIT, None, "Unit 1"),),
            id="units_by_org",
        ),
        pytest.param(
            {"items": [UNIT_ROW]},
            lambda client: client.pms_schedule_units(22, DAY),
            (EpiasScheduleUnit(UNIT, None, "Unit 1"),),
            id="units_by_plant",
        ),
        pytest.param(
            {"items": [{**UNIT_ROW, "orgId": ORG}]},
            lambda client: client.bulk_schedule_units((ORG,), DAY),
            ((ORG, EpiasScheduleUnit(UNIT, None, "Unit 1")),),
            id="unit_check",
        ),
        pytest.param(
            {"items": [{"id": 7, "name": "Plant", "shortName": "P"}]},
            lambda client: client.list_plants(),
            (EpiasPlant(7, None, "Plant", "P"),),
            id="realtime_directory",
        ),
        pytest.param(
            {"items": [{"id": 7, "name": "Plant", "shortName": "P"}]},
            lambda client: client.list_settlement_plants(),
            (EpiasPlant(7, None, "Plant", "P"),),
            id="settlement_directory",
        ),
    ],
)
def test_a_catalogue_row_without_an_eic_stays_a_valid_entry(
    answer: object, read_catalogue: Callable[[EpiasClient], object], expected: object
) -> None:
    assert read_catalogue(client_for(lambda _: answer, [])) == expected


def test_a_plant_list_without_eics_is_an_unmatched_plant_not_a_changed_answer() -> None:
    client = client_for(lambda _: {"items": [{"id": 22}]}, [])
    with pytest.raises(EpiasError, match="epias_schedule_discovery_unmatched") as error:
        client.pms_plant_id(UNIT_EIC, DAY)
    assert error.value.retryable is False


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        pytest.param(
            {
                "items": meter_rows("realtime_generation"),
                "page": {"number": 1, "size": 100, "total": 23},
            },
            "invalid_epias_pagination",
            id="page",
        ),
        pytest.param(
            {
                "items": meter_rows("realtime_generation", total="1.5"),
                "page": {"number": 1, "size": 100, "total": 24},
            },
            "invalid_epias_energy",
            id="energy",
        ),
        pytest.param([], "invalid_epias_schema", id="shape"),
    ],
)
def test_a_received_answer_the_reader_cannot_use_names_its_call(answer: object, code: str) -> None:
    with pytest.raises(EpiasError, match=code) as error:
        client_for(lambda _: answer, []).fetch_day(PLANT, DAY)
    assert error.value.received is True
    assert error.value.call == "realtime_generation"


@pytest.mark.parametrize("text", ["not json", "{"])
def test_a_body_that_is_not_json_stays_a_retryable_failure(text: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, text=text)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match="invalid_epias_json") as error:
            client.fetch_day(PLANT, DAY)
    assert error.value.retryable is True


def test_a_request_side_check_is_not_a_received_answer() -> None:
    requests: list[str] = []
    client = client_for(lambda _: {}, requests)
    with pytest.raises(EpiasError, match="invalid_epias_plant") as error:
        client.fetch_day(EpiasPlant(0, PLANT.eic, PLANT.name, PLANT.short_name), DAY)
    assert error.value.received is False
    assert requests == []
