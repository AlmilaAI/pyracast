import json
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from pyracast import epias, outbound
from pyracast.background.deadlines import HTTP_BODY_SECONDS
from pyracast.epias import (
    AUTH_URL,
    BASE_URL,
    EpiasCall,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    EpiasScheduleUnit,
)
from tests.support.epias import PASSWORD, PLANT, TICKET, USERNAME

DAY = date(2025, 12, 2)
UNIT = 841
ORG = 37
EIC = "40W000000000841Z"


@pytest.mark.parametrize(
    ("call", "path", "request_plan_data"),
    [
        ("sign_in", "tickets", lambda client: client.first_kgup(ORG, UNIT, DAY)),
        ("plant_list", "power-plant-list-by-organization-id", lambda c: c.pms_plant_id(EIC, DAY)),
        ("units_by_plant", "uevcb-list-by-power-plant-id", lambda c: c.pms_schedule_units(22, DAY)),
        ("units_by_org", "uevcb-list", lambda client: client.schedule_units(ORG, DAY)),
        ("organization_list", "organization-list", lambda c: c.schedule_organizations(DAY)),
        ("unit_check", "uevcb-list-bulk", lambda client: client.bulk_schedule_units((ORG,), DAY)),
        ("plan", "dpp-first-version", lambda client: client.first_kgup(ORG, UNIT, DAY)),
        ("realtime_directory", "powerplant-list", lambda client: client.list_plants()),
        (
            "settlement_directory",
            "injection-quantity-powerplant-list",
            lambda client: client.list_settlement_plants(),
        ),
        ("realtime_generation", "realtime-generation", lambda client: client.fetch_day(PLANT, DAY)),
        (
            "settlement_injection",
            "injection-quantity",
            lambda client: client.fetch_settlement(PLANT, DAY, DAY),
        ),
    ],
)
def test_refused_http_response_identifies_the_request(
    call: str, path: str, request_plan_data: Callable[[EpiasClient], object]
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL and path != "tickets":
            return httpx.Response(201, text=TICKET)
        assert request.url.path.rsplit("/", 1)[-1] == path
        return httpx.Response(400)

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http,
        pytest.raises(EpiasError, match="epias_request_failed") as error,
    ):
        request_plan_data(EpiasClient(http, username=USERNAME, password=PASSWORD))
    assert error.value.http_status == 400
    assert error.value.call == call
    assert error.value.transport is None


def test_refused_sign_in_identifies_the_request() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == AUTH_URL
        return httpx.Response(401)

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http,
        pytest.raises(EpiasCredentialsError, match="epias_credentials_rejected") as error,
    ):
        EpiasClient(http, username=USERNAME, password=PASSWORD).first_kgup(ORG, UNIT, DAY)
    assert error.value.call == "sign_in"
    assert error.value.http_status == 401


@pytest.mark.parametrize("status", ["timeout", "network", "too_large", "slow_body"])
def test_failed_plan_transport_identifies_the_request(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.url.path.endswith("/dpp-first-version")
        if status == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if status == "network":
            raise httpx.ConnectError("synthetic network failure", request=request)
        if status == "too_large":
            monkeypatch.setattr(epias, "MAX_RESPONSE_BYTES", 32)
            return httpx.Response(200, content=b"x" * 33)
        monkeypatch.setattr(
            outbound,
            "time",
            SimpleNamespace(monotonic=lambda: time.monotonic() + HTTP_BODY_SECONDS + 1),
        )
        return httpx.Response(200, content=b"x")

    code = "epias_response_too_large" if status == "too_large" else "epias_request_failed"
    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http,
        pytest.raises(EpiasError, match=code) as error,
    ):
        EpiasClient(http, username=USERNAME, password=PASSWORD).first_kgup(ORG, UNIT, DAY)
    assert error.value.call == "plan"
    assert error.value.transport == status
    assert error.value.http_status is None


def test_invalid_plan_answer_has_no_refused_request() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json=[])

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http,
        pytest.raises(EpiasError, match="invalid_epias_schema") as error,
    ):
        EpiasClient(http, username=USERNAME, password=PASSWORD).first_kgup(ORG, UNIT, DAY)
    assert error.value.call == "plan"
    assert error.value.http_status is None


def test_plan_http_calls_match_the_job_vocabulary() -> None:
    from pyracast.metering.market_calls import MarketCall
    from pyracast.metering.models import OfficialScheduleCall

    production = {
        "realtime_directory",
        "settlement_directory",
        "realtime_generation",
        "settlement_injection",
        "day_ahead_price",
        "system_marginal",
        "system_direction",
    }
    assert set(epias.EpiasCall) == set(MarketCall.values)
    assert set(MarketCall.values) == set(OfficialScheduleCall.values) | production
    assert production.isdisjoint(OfficialScheduleCall.values)


def kgup_row(hour: int = 0, **changes: object) -> dict[str, object]:
    return {
        "date": f"2025-12-02T{hour:02d}:00:00+03:00",
        "time": f"{hour:02d}:00",
        "gunes": 0 if hour < 8 else 12.125,
        "toplam": 0 if hour < 8 else 12.125,
    } | changes


def test_first_kgup_catalog_and_first_version_keep_explicit_identifier_and_interval() -> None:
    pages: list[int] = []
    new_y = "40W000000000842Z"

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.headers["TGT"] == TICKET
        assert request.method == "POST"
        body = json.loads(request.content)
        if url == f"{BASE_URL}/uevcb-list":
            assert body == {"organizationId": ORG, "startDate": "2025-12-02T00:00:00+03:00"}
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": UNIT, "eic": EIC, "name": "Unit 1"},
                        {"id": 842, "eic": new_y, "name": "Unit 2"},
                        {"id": 843},
                    ]
                },
            )
        assert url == f"{BASE_URL}/dpp-first-version"
        assert body == {
            "startDate": "2025-12-02T00:00:00+03:00",
            "endDate": "2025-12-02T23:00:00+03:00",
            "region": "TR1",
            "organizationId": ORG,
            "uevcbId": UNIT,
            "page": {"number": len(pages) + 1, "size": 10},
        }
        page = body["page"]["number"]
        pages.append(page)
        items = [
            kgup_row(
                hour,
                date=f"2025-12-02T{0 if page == 1 else hour:02d}:00:00+03:00",
                organizationId=ORG,
                uevcbId=UNIT,
            )
            for hour in reversed(range((page - 1) * 10, min(page * 10, 24)))
        ]
        return httpx.Response(
            200,
            json={
                "items": items,
                "page": {"number": page, "size": 10, "total": 24},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD, page_size=10)
        assert client.schedule_units(ORG, DAY) == (
            EpiasScheduleUnit(UNIT, EIC, "Unit 1"),
            EpiasScheduleUnit(842, new_y, "Unit 2"),
            EpiasScheduleUnit(843, None, None),
        )
        result = client.first_kgup(ORG, UNIT, DAY)
    assert (result.organization_id, result.uevcb_id, result.target_date) == (ORG, UNIT, DAY)
    assert result.retrieved_at.tzinfo is UTC
    assert pages == [1, 2, 3]
    start = datetime(2025, 12, 1, 21, tzinfo=UTC)
    assert [hour.interval_start for hour in result.hours] == [
        start + timedelta(hours=i) for i in range(24)
    ]
    assert [hour.planned_mwh for hour in result.hours] == [Decimal(0)] * 8 + [
        Decimal("12.125")
    ] * 16


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"items": []}, None),
        ({"items": [], "page": {"number": 1, "size": 100, "total": None}}, None),
        ([kgup_row()], "epias_official_schedule_partial"),
        ([kgup_row(gunes=None)], "epias_official_schedule_partial"),
        ([kgup_row(toplam=None)], "epias_official_schedule_partial"),
        ([kgup_row(time=None)], "invalid_epias_interval"),
        ([kgup_row(date="2025-12-02T00:00:00")], "invalid_epias_interval"),
        ([kgup_row(date="2025-12-02T08:00:00+03:00")], "invalid_epias_interval"),
        ([kgup_row(date="bad")], "invalid_epias_interval"),
        ([kgup_row(date="2025-12-01T00:00:00+03:00")], "invalid_epias_interval"),
        ([kgup_row(uevcbId=UNIT + 1)], "epias_schedule_identity_mismatch"),
        ([kgup_row(toplam=2)], "epias_schedule_not_solar_only"),
        ([kgup_row(ruzgar=2)], "epias_schedule_not_solar_only"),
        ([kgup_row(gunes=0.0000001, toplam=0.0000001)], "invalid_epias_energy"),
        ([kgup_row(gunes=True)], "invalid_epias_energy"),
        ([kgup_row(gunes=-1, toplam=-1)], "invalid_epias_energy"),
        ([kgup_row(), kgup_row()], "duplicate_epias_timestamps"),
        (
            {"items": [], "page": {"number": 1, "size": 100, "total": 25}},
            "invalid_epias_pagination",
        ),
        ({"items": [], "page": {"number": 2, "size": 100, "total": 0}}, "invalid_epias_pagination"),
        ({"items": [], "page": {"number": 1, "size": 99, "total": 0}}, "invalid_epias_pagination"),
        ({"items": [], "page": {"number": 1, "size": 100, "total": 1}}, "invalid_epias_pagination"),
    ],
)
def test_empty_availability_and_unusable_results_remain_distinct(
    payload: dict[str, object] | list[dict[str, object]],
    code: str | None,
) -> None:
    answer = (
        {
            "items": payload,
            "page": {"number": 1, "size": 100, "total": len(payload)},
        }
        if isinstance(payload, list)
        else payload
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert str(request.url) == f"{BASE_URL}/dpp-first-version"
        return httpx.Response(200, json=answer)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        if code is None:
            assert client.first_kgup(ORG, UNIT, DAY).hours == ()
        else:
            with pytest.raises(EpiasError, match=code):
                client.first_kgup(ORG, UNIT, DAY)


@pytest.mark.parametrize("year", [2027, 2028])
def test_a_range_is_asked_without_pages_and_gives_only_its_whole_solar_days(year: int) -> None:
    first, last = date(year, 2, 1), date(year, 3, 1) - timedelta(days=1)
    mixed, cut = first + timedelta(days=3), first + timedelta(days=5)

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert json.loads(request.content) == {
            "startDate": f"{first}T00:00:00+03:00",
            "endDate": f"{last}T23:00:00+03:00",
            "region": "TR1",
            "organizationId": ORG,
            "uevcbId": UNIT,
        }
        items = [
            kgup_row(hour, date=f"{day}T{hour:02}:00:00+03:00", ruzgar=1 if day == mixed else 0)
            for day in (first + timedelta(days=offset) for offset in range(last.day))
            for hour in range(23 if day == cut else 24)
        ]
        return httpx.Response(200, json={"items": items, "page": None})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        days = client.first_kgup_days(ORG, UNIT, first, last)
    assert set(days) == {first + timedelta(days=offset) for offset in range(last.day)} - {
        mixed,
        cut,
    }
    assert {len(day.hours) for day in days.values()} == {24}
    assert all(answer.target_date == day for day, answer in days.items())
    assert len({answer.page_digests for answer in days.values()}) == 1


@pytest.mark.parametrize(
    ("items", "code"),
    [
        (None, "invalid_epias_schema"),
        ([{"id": UNIT}, {"id": UNIT}], "ambiguous_epias_schedule_identity"),
        (
            [{"id": UNIT, "eic": "40W000000000841Z"}, {"id": UNIT, "eic": None}],
            "ambiguous_epias_schedule_identity",
        ),
        ([{"id": 0}], "invalid_epias_schedule_identity"),
    ],
)
def test_catalog_rejects_invalid_or_ambiguous_identifiers(items: object, code: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json={"items": items})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match=code):
            client.schedule_units(ORG, DAY)
        for org, unit in ((ORG, 0), (0, UNIT)):
            with pytest.raises(EpiasError, match="invalid_epias_schedule_identity"):
                client.first_kgup(org, unit, DAY)
        with pytest.raises(EpiasError, match="epias_deadline_exceeded"):
            client.first_kgup(ORG, UNIT, DAY, deadline=time.monotonic() - 1)


def test_first_version_checks_pagination_totals_stay_stable() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        number = json.loads(request.content)["page"]["number"]
        return httpx.Response(
            200,
            json={
                "items": [kgup_row(number - 1)],
                "page": {"number": number, "size": 1, "total": 24 if number == 1 else 23},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD, page_size=1)
        with pytest.raises(EpiasError, match="invalid_epias_pagination"):
            client.first_kgup(ORG, UNIT, DAY)


def test_discovery_refuses_partial_catalogs_and_unrequested_org_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if url == f"{BASE_URL}/organization-list":
            return httpx.Response(
                200, json={"items": [{"organizationId": 1}, {"organizationId": 2}]}
            )
        if url == f"{BASE_URL}/uevcb-list-bulk":
            return httpx.Response(200, json={"items": [{"id": UNIT, "eic": EIC, "orgId": ORG + 1}]})
        return httpx.Response(200, json={"items": [], "page": {"total": 1}})

    monkeypatch.setattr("pyracast.epias.MAX_SCHEDULE_ORGANIZATIONS", 1)
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match="epias_schedule_discovery_budget_exceeded"):
            client.schedule_organizations(DAY)
        with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
            client.bulk_schedule_units((ORG,), DAY)
        with pytest.raises(EpiasError, match="invalid_epias_schedule_identity"):
            client.bulk_schedule_units((ORG, ORG), DAY)
        with pytest.raises(EpiasError, match="invalid_epias_pagination"):
            client.pms_schedule_units(13, DAY)


@pytest.mark.parametrize(
    ("path", "read_units", "with_org"),
    [
        pytest.param(
            "uevcb-list-by-power-plant-id",
            lambda client: client.pms_schedule_units(22, DAY),
            False,
            id="units_by_plant",
        ),
        pytest.param(
            "uevcb-list",
            lambda client: client.schedule_units(ORG, DAY),
            False,
            id="units_by_org",
        ),
        pytest.param(
            "uevcb-list-bulk",
            lambda client: client.bulk_schedule_units((ORG,), DAY),
            True,
            id="unit_check",
        ),
    ],
)
def test_unit_catalog_treats_blank_eic_and_name_as_missing(
    path: str, read_units: Callable[[EpiasClient], object], with_org: bool
) -> None:
    rows: list[dict[str, object]] = [
        {"id": UNIT, "eic": "", "name": ""},
        {"id": UNIT + 1, "eic": "   ", "name": " \t "},
    ]
    if with_org:
        rows = [{**row, "orgId": ORG} for row in rows]

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.url.path.rsplit("/", 1)[-1] == path
        return httpx.Response(200, json={"items": rows})

    expected_units = (
        EpiasScheduleUnit(UNIT, None, None),
        EpiasScheduleUnit(UNIT + 1, None, None),
    )
    expected: object = tuple((ORG, unit) for unit in expected_units) if with_org else expected_units
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        assert read_units(EpiasClient(http, username=USERNAME, password=PASSWORD)) == expected


@pytest.mark.parametrize(
    ("call", "path", "read_units", "with_org"),
    [
        pytest.param(
            EpiasCall.UNITS_BY_PLANT,
            "uevcb-list-by-power-plant-id",
            lambda client: client.pms_schedule_units(22, DAY),
            False,
            id="units_by_plant",
        ),
        pytest.param(
            EpiasCall.UNITS_BY_ORG,
            "uevcb-list",
            lambda client: client.schedule_units(ORG, DAY),
            False,
            id="units_by_org",
        ),
        pytest.param(
            EpiasCall.UNIT_CHECK,
            "uevcb-list-bulk",
            lambda client: client.bulk_schedule_units((ORG,), DAY),
            True,
            id="unit_check",
        ),
    ],
)
@pytest.mark.parametrize("field", ["eic", "name"])
def test_unit_catalog_rejects_non_string_eic_or_name_as_invalid_schema(
    call: EpiasCall,
    path: str,
    read_units: Callable[[EpiasClient], object],
    with_org: bool,
    field: str,
) -> None:
    row: dict[str, object] = {"id": UNIT, "eic": EIC, "name": "Unit 1", field: 123}
    if with_org:
        row["orgId"] = ORG

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.url.path.rsplit("/", 1)[-1] == path
        return httpx.Response(200, json={"items": [row]})

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http,
        pytest.raises(EpiasError, match="invalid_epias_schema") as error,
    ):
        read_units(EpiasClient(http, username=USERNAME, password=PASSWORD))
    assert error.value.call == call
    assert error.value.received is True


def test_unsafe_response_names_its_call_without_notifying_observer() -> None:
    observed: list[EpiasCall] = []

    class RecordingObserver:
        def signed_in(self) -> None:
            pass

        def answered(self, call: EpiasCall, payload: object) -> None:
            observed.append(call)

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.url.path.rsplit("/", 1)[-1] == "power-plant-list-by-organization-id"
        return httpx.Response(200, json={"items": [{"id": 22, "eic": EIC, "name": USERNAME}]})

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http,
        pytest.raises(EpiasError, match="unsafe_epias_response") as error,
    ):
        EpiasClient(
            http, username=USERNAME, password=PASSWORD, observer=RecordingObserver()
        ).pms_plant_id(EIC, DAY)
    assert error.value.call == EpiasCall.PLANT_LIST
    assert error.value.received is False
    assert observed == []


@pytest.mark.django_db(transaction=True)
def test_multi_page_single_unit_response_retains_page_evidence_and_is_withheld_without_common_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_schedules import (
        OfficialScheduleUnitInput,
        collect_official_schedule,
        configure_official_schedule,
        official_schedule_hours,
    )
    from tests.support.plant_operations import make_plant

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if request.url.path.endswith("/uevcb-list"):
            return httpx.Response(200, json={"items": [{"id": UNIT, "eic": EIC}]})
        page = json.loads(request.content)["page"]
        start = (page["number"] - 1) * page["size"]
        value = 1 if start == 0 else 3
        rows = [
            kgup_row(i, gunes=value, toplam=value)
            for i in range(start, min(start + page["size"], 24))
        ]
        return httpx.Response(
            200, json={"items": rows, "page": page | {"total": 24}, "edition": "undocumented"}
        )

    system, plant = make_plant(monkeypatch)
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD, page_size=12)
        day = client.first_kgup(ORG, UNIT, DAY)
        assert day.page_count == 2
        assert day.provider_revision_token is None
        assert len(day.page_digests) == 2
        assert all(len(digest) == 64 for digest in day.page_digests)
        assert (day.hours[0].planned_mwh, day.hours[12].planned_mwh) == (Decimal(1), Decimal(3))
        mapping = configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=DAY,
            ends_before=None,
            units=(OfficialScheduleUnitInput(ORG, UNIT, EIC),),
            client=client,
        )
        receipt = collect_official_schedule(mapping.pk, DAY, client=client)
        assert receipt is not None
        assert receipt.outcome == "withheld"
        assert receipt.snapshot_id is None
        assert receipt.unit_evidence == [
            {
                "organization_id": ORG,
                "uevcb_id": UNIT,
                "uevcb_eic": EIC,
                "status": "validated",
                "page_count": 2,
                "page_digests": list(day.page_digests),
            }
        ]
        assert receipt.inputs.count() == 1
        assert receipt.inputs.get().edition.page_count == 2
        start, end = epias.kgup_day_bounds(DAY)
        assert official_schedule_hours(plant, start, end) == []
        single = EpiasClient(http, username=USERNAME, password=PASSWORD)
        coherent = collect_official_schedule(mapping.pk, DAY, client=single, refresh=True)
        assert coherent is not None
        assert coherent.proof_kind == "single_response"
        assert coherent.inputs.count() == 1
        assert coherent.inputs.get().edition.page_count == 1
        assert len(official_schedule_hours(plant, start, end)) == 24


@pytest.mark.django_db(transaction=True)
def test_live_adapter_multi_unit_day_yields_no_token_and_withholds_with_input_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import OfficialInput, OfficialScheduleSnapshot
    from pyracast.metering.official_schedules import (
        OfficialScheduleUnitInput,
        collect_official_schedule,
        configure_official_schedule,
        official_schedule_hours,
    )
    from tests.support.plant_operations import make_plant

    second_unit = 842
    second_eic = "40W000000000842Z"

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if request.url.path.endswith("/uevcb-list"):
            return httpx.Response(
                200,
                json={"items": [{"id": UNIT, "eic": EIC}, {"id": second_unit, "eic": second_eic}]},
            )
        body = json.loads(request.content)
        page = body["page"]
        rows = [kgup_row(i, gunes=2, toplam=2) for i in range(24)]
        return httpx.Response(
            200, json={"items": rows, "page": page | {"total": 24}, "edition": "same-undocumented"}
        )

    system, plant = make_plant(monkeypatch)
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        for unit in (UNIT, second_unit):
            day = client.first_kgup(ORG, unit, DAY)
            assert day.provider_revision_token is None
        mapping = configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=DAY,
            ends_before=None,
            units=(
                OfficialScheduleUnitInput(ORG, UNIT, EIC),
                OfficialScheduleUnitInput(ORG, second_unit, second_eic),
            ),
            client=client,
        )
        receipt = collect_official_schedule(mapping.pk, DAY, client=client)
        assert receipt is not None
        assert (receipt.completeness, receipt.outcome, receipt.proof_kind, receipt.snapshot_id) == (
            "complete",
            "withheld",
            "unproven",
            None,
        )
        assert not OfficialScheduleSnapshot.objects.exists()
        assert official_schedule_hours(plant, *epias.kgup_day_bounds(DAY)) == []
        assert all("hours" not in item for item in receipt.unit_evidence)
        assert {item["uevcb_eic"] for item in receipt.unit_evidence} == {EIC, second_eic}
        assert set(
            OfficialInput.objects.filter(receipt=receipt).values_list("uevcb_eic", flat=True)
        ) == {
            EIC,
            second_eic,
        }
