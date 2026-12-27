import json
from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from uuid import uuid4

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db.models import F

from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient
from pyracast.metering import market_admission, market_checks, official_schedules
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MarketAccount,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
)
from pyracast.metering.official_schedules import OfficialScheduleUnitInput
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.meter_periods import seed_revision
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_jobs import manual_mapping
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
TODAY = NOW.astimezone(TIMEZONE).date()
REALTIME_DAY = TODAY - timedelta(days=1)
SETTLEMENT_MONTH = date(2026, 10, 1)
PROVIDER_ID = 918273
SETTLEMENT_ID = 918274
PMS_ID = 918275
UNIT = OfficialScheduleUnitInput(31, 841, "40W000000000841Z")
PLANT_EIC = "40W000000000788C"
PLANT_NAME = "Kirazli Station"
PROVIDER_NAME = "Kirazli Solar Field"
UNIT_NAME = "Kirazli Unit Seven"
PRIVATE_KEY = "kirazliPrivateKey"
UNEXPECTED = "Kirazli unexpected failure"
VALUE = "7.125"
SENTINELS = (
    "Kirazli",
    PLANT_EIC,
    UNIT.uevcb_eic,
    str(PROVIDER_ID),
    str(SETTLEMENT_ID),
    str(PMS_ID),
    VALUE,
    PRIVATE_KEY,
    PASSWORD,
    USERNAME,
    TICKET,
)
Answer = Callable[[httpx.Request], httpx.Response]
PRODUCTION_CLIENT = market_checks.observed_epias_client


def month_days(first: date) -> list[date]:
    return [first + timedelta(days=day) for day in range(monthrange(first.year, first.month)[1])]


def day_hours(day: date) -> list[datetime]:
    start = datetime.combine(day, time.min, TIMEZONE)
    return [start + timedelta(hours=hour) for hour in range(24)]


def page_of(rows: Sequence[object], request: httpx.Request) -> httpx.Response:
    page = json.loads(request.content)["page"]
    number, size = page["number"], page["size"]
    return httpx.Response(
        200,
        json={
            "items": rows[(number - 1) * size : number * size],
            "page": {"number": number, "size": size, "total": len(rows)},
        },
    )


def requested_days(request: httpx.Request) -> list[date]:
    body = json.loads(request.content)
    first = datetime.fromisoformat(body["startDate"]).date()
    last = datetime.fromisoformat(body["endDate"]).date()
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


@dataclass
class Market:
    value: float = 7.125
    unit_id: int = UNIT.uevcb_id
    organization_id: int = UNIT.organization_id
    overrides: dict[str, Answer] = field(default_factory=dict)
    after: dict[str, Callable[[], object]] = field(default_factory=dict)
    requests: list[tuple[str, dict[str, object] | None]] = field(default_factory=list)
    sign_in: Callable[[], httpx.Response] = lambda: httpx.Response(201, text=TICKET)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return self.sign_in()
        path = request.url.path.rsplit("/", 1)[-1]
        self.requests.append((path, json.loads(request.content) if request.content else None))
        answer = self.overrides.get(path, self.default)(request)
        self.after.get(path, lambda: None)()
        return answer

    def default(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        plant = {"eic": PLANT_EIC, "name": PROVIDER_NAME, "shortName": "KSF"}
        unit = {"id": self.unit_id, "eic": UNIT.uevcb_eic, "name": UNIT_NAME}
        if path == "powerplant-list":
            return httpx.Response(200, json={"items": [{"id": PROVIDER_ID, **plant}]})
        if path == "injection-quantity-powerplant-list":
            return httpx.Response(200, json={"items": [{"id": SETTLEMENT_ID, **plant}]})
        if path == "power-plant-list-by-organization-id":
            return httpx.Response(200, json={"items": [{"id": PMS_ID, "eic": PLANT_EIC}]})
        if path in ("uevcb-list-by-power-plant-id", "uevcb-list"):
            return httpx.Response(200, json={"items": [unit]})
        if path == "organization-list":
            return httpx.Response(200, json={"items": [{"organizationId": self.organization_id}]})
        if path == "uevcb-list-bulk":
            return httpx.Response(200, json={"items": [{**unit, "orgId": self.organization_id}]})
        if path == "realtime-generation":
            return page_of(self.meter_rows(request, settlement=False), request)
        if path == "injection-quantity":
            return page_of(self.meter_rows(request, settlement=True), request)
        assert path == "dpp-first-version"
        return page_of(
            [
                {
                    "date": stamp.isoformat(),
                    "time": f"{stamp.hour:02}:00",
                    "gunes": self.value,
                    "toplam": self.value,
                    "organizationId": self.organization_id,
                    "uevcbId": self.unit_id,
                }
                for day in requested_days(request)
                for stamp in day_hours(day)
            ],
            request,
        )

    def meter_rows(self, request: httpx.Request, *, settlement: bool) -> list[dict[str, object]]:
        return [
            {
                "date": stamp.isoformat(),
                "hour": stamp.hour if settlement else f"{stamp.hour:02}:00",
                "total": self.value,
                "sun": self.value,
                ("powerplantId" if settlement else "powerPlantId"): (
                    SETTLEMENT_ID if settlement else PROVIDER_ID
                ),
            }
            for day in requested_days(request)
            for stamp in day_hours(day)
        ]

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]


@dataclass
class Site:
    system: System
    plant: Plant
    connection: EpiasConnection
    mapping: OfficialScheduleMapping
    market: Market


class Clock:
    def __init__(self) -> None:
        self.seconds = 0.0
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.seconds += seconds


def pauses_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        market_checks,
        "sleep",
        lambda _: MarketAccount.objects.update(provider_pause_until=None),
    )


def stored_readings(day: date, values: list[str | None]) -> list[dict[str, object]]:
    return [
        {
            "provider_timestamp": stamp.isoformat(),
            "hour": f"{stamp.hour:02}:00",
            "period_start": stamp.isoformat(),
            "period_end": (stamp + timedelta(hours=1)).isoformat(),
            "total_mwh": value,
            "sun_mwh": value,
        }
        for stamp, value in zip(day_hours(day), values, strict=True)
    ]


def meter_job(
    connection: EpiasConnection, kind: str, first: date, last: date | None = None
) -> EpiasCollectionJob:
    settlement = kind == "settlement_injection"
    configuration = connection.plant.current_configuration
    assert configuration is not None
    return EpiasCollectionJob.objects.create(
        plant_id=connection.plant_id,
        connection=connection,
        configuration=configuration,
        connection_revision=connection.revision,
        provider_plant={
            "id": SETTLEMENT_ID if settlement else PROVIDER_ID,
            "eic": PLANT_EIC,
            "name": PROVIDER_NAME,
            "short_name": "",
        },
        source_kind=kind,
        target_date=first,
        period_end_day=last,
        scheduled_for=NOW,
        available_at=NOW,
        status="succeeded",
    )


def store_read(
    job: EpiasCollectionJob,
    attempt: int,
    collected_at: datetime,
    values: Callable[[date], list[str | None]],
    reshape: Callable[[list[dict[str, object]]], list[dict[str, object]]] = list,
) -> None:
    last = job.period_end_day or job.target_date
    for offset in range((last - job.target_date).days + 1):
        day = job.target_date + timedelta(days=offset)
        readings = reshape(stored_readings(day, values(day)))
        EpiasSnapshot.objects.create(
            job=job,
            attempt=attempt,
            connection=job.connection,
            configuration=job.configuration,
            target_date=day,
            source_kind=job.source_kind,
            provider_plant=job.provider_plant,
            collected_at=collected_at,
            available_at=collected_at,
            raw_payload={},
            readings=readings,
            content_sha256=uuid4().hex * 2,
            complete=all(row["total_mwh"] is not None for row in readings),
        )


def store_realtime_day(connection: EpiasConnection, day: date, value: str = VALUE) -> None:
    job = meter_job(connection, "realtime_generation", day)
    store_read(job, 1, NOW - timedelta(hours=1), lambda _: [value] * 24)


def store_plan_day(mapping: OfficialScheduleMapping, day: date) -> None:
    snapshot = stored_snapshot(mapping, day, NOW, digest="0" * 64)
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(snapshot=snapshot, interval_start=stamp, planned_mwh=Decimal(VALUE))
        for stamp in day_hours(day)
    )


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    system, plant = make_plant(monkeypatch)
    Plant.objects.filter(pk=plant.pk).update(name=PLANT_NAME)
    mapping = automatic_mapping(
        system,
        plant,
        date(2026, 10, 1),
        NOW,
        provider_plant_id=PROVIDER_ID,
        settlement_plant_id=SETTLEMENT_ID,
        unit=UNIT,
    )
    EpiasConnection.objects.filter(plant=plant).update(name=PROVIDER_NAME)
    connection = EpiasConnection.objects.select_related("plant").get(plant=plant)
    market = Market()

    def client(observer: market_checks.AnswerRecorder) -> EpiasClient:
        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(market.handle)),
            username=USERNAME,
            password=PASSWORD,
            observer=observer,
        )

    monkeypatch.setattr(market_checks, "observed_epias_client", client)
    return Site(system, plant, connection, mapping, market)


def stored(site: Site) -> None:
    store_realtime_day(site.connection, REALTIME_DAY)
    month = meter_job(
        site.connection,
        "settlement_injection",
        SETTLEMENT_MONTH,
        month_days(SETTLEMENT_MONTH)[-1],
    )
    store_read(month, 1, NOW - timedelta(days=2), lambda _: [VALUE] * 24)
    store_plan_day(site.mapping, TODAY)


@dataclass(frozen=True)
class Run:
    output: str
    errors: str
    returncode: int
    message: str

    def lines(self) -> dict[str, str]:
        return dict(line.split(": ", 1) for line in self.output.splitlines())

    def outcomes(self) -> dict[str, str]:
        return {call: line.split(" | ")[0] for call, line in self.lines().items()}

    def text(self) -> str:
        return self.output + self.errors + self.message


def check_responses(site: Site, *arguments: str, username: str | None = None) -> Run:
    return run_command(
        "check_market_responses",
        "--username",
        username or site.system.admin.username,
        "--plant-id",
        str(site.plant.pk),
        *arguments,
    )


def run_command(*arguments: str) -> Run:
    output, errors = StringIO(), StringIO()
    try:
        call_command(*arguments, stdout=output, stderr=errors)
    except CommandError as error:
        return Run(output.getvalue(), errors.getvalue(), error.returncode, str(error))
    return Run(output.getvalue(), errors.getvalue(), 0, "")


ALL_PERIODS = (
    "--realtime-day",
    REALTIME_DAY.isoformat(),
    "--plan-day",
    TODAY.isoformat(),
    "--settlement-month",
    SETTLEMENT_MONTH.strftime("%Y-%m"),
)


@pytest.fixture(autouse=True)
def read_only_archive() -> Iterator[None]:
    from pyracast.metering.models import (
        MeterEdition,
        MeterPublication,
        MeterReceipt,
        MeterRequest,
        MeterSend,
        MeterWithdrawal,
    )

    yield
    for model in (
        MeterRequest,
        MeterSend,
        MeterReceipt,
        MeterEdition,
        MeterPublication,
        MeterWithdrawal,
    ):
        assert not model.objects.exists()


def test_every_call_through_the_production_path_matches_what_is_stored(site: Site) -> None:
    stored(site)
    jobs, snapshots = EpiasCollectionJob.objects.count(), EpiasSnapshot.objects.count()
    result = check_responses(site, *ALL_PERIODS)
    assert result.returncode == 0
    assert result.outcomes() == {
        "sign_in": "matches",
        "realtime_directory": "matches",
        "settlement_directory": "matches",
        "realtime_generation": "matches",
        "settlement_injection": "matches",
        "plant_list": "matches",
        "units_by_plant": "matches",
        "organization_list": "matches",
        "unit_check": "matches",
        "plan": "matches",
        "units_by_org (shape only)": "matches",
    }
    lines = result.lines()
    assert lines["realtime_generation"] == (
        "matches | rows 24 | hours compared 24, differing 0 | date: string 24 | "
        "hour: string 24 | total: number 24 | sun: number 24 | "
        "powerplantId: absent in 24 of 24 rows | powerPlantId: number 24 | unknown keys in 0 rows"
    )
    assert "rows 744 | hours compared 744, differing 0" in lines["settlement_injection"]
    assert "rows 24 | hours compared 24, differing 0" in lines["plan"]
    assert (EpiasCollectionJob.objects.count(), EpiasSnapshot.objects.count()) == (
        jobs,
        snapshots,
    )
    assert OfficialScheduleSnapshot.objects.count() == 1
    assert OfficialScheduleJob.objects.count() == 0
    account = MarketAccount.objects.get(pk=1)
    assert (account.lease_token, account.lease_expires_at) == (None, None)


def test_a_renamed_energy_key_is_named_with_its_absence_and_unknown_keys_counted(
    site: Site,
) -> None:
    stored(site)

    def renamed(request: httpx.Request) -> httpx.Response:
        rows = [
            {("toplam" if key == "total" else key): value for key, value in row.items()}
            for row in site.market.meter_rows(request, settlement=False)
        ]
        return page_of(rows, request)

    site.market.overrides["realtime-generation"] = renamed
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    line = result.lines()["realtime_generation"]
    assert line.startswith("changed epias_response_changed | rows 24 | ")
    assert "total: absent in 24 of 24 rows" in line
    assert line.endswith("unknown keys in 24 rows")
    assert "toplam" not in line
    assert result.returncode == 1


def test_a_refused_plan_request_is_named_with_its_status(site: Site) -> None:
    stored(site)
    site.market.overrides["dpp-first-version"] = lambda _: httpx.Response(404)
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    assert result.outcomes()["plan"] == "refused 404"
    assert result.outcomes()["unit_check"] == "matches"
    assert result.returncode == 1


def test_a_stored_day_reread_a_thousand_times_larger_is_rescaled(site: Site) -> None:
    store_realtime_day(site.connection, REALTIME_DAY, "0.001")
    site.market.value = 1.0
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["realtime_generation"] == "rescaled"
    assert result.returncode == 1


def test_a_stored_complete_day_answered_empty_is_lost(site: Site) -> None:
    stored(site)
    site.market.overrides["realtime-generation"] = lambda request: page_of([], request)
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["realtime_generation"] == "lost 24"
    assert result.returncode == 1


def test_a_valid_day_without_a_stored_complete_copy_is_not_compared(site: Site) -> None:
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["realtime_generation"] == "not compared"
    assert result.returncode == 1


def test_an_empty_answer_without_a_stored_copy_is_unpublished(site: Site) -> None:
    site.market.overrides["injection-quantity"] = lambda request: page_of([], request)
    result = check_responses(site, "--settlement-month", SETTLEMENT_MONTH.strftime("%Y-%m"))
    assert result.outcomes()["settlement_injection"] == "unpublished"
    assert result.returncode == 0


def test_calls_without_a_period_or_a_fresh_sign_in_are_never_counted_as_matching(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored(site)

    def warm_client(observer: market_checks.AnswerRecorder) -> EpiasClient:
        warmed = EpiasClient(
            httpx.Client(transport=httpx.MockTransport(site.market.handle)),
            username=USERNAME,
            password=PASSWORD,
            observer=observer,
        )
        warmed.list_plants()
        return warmed

    monkeypatch.setattr(market_checks, "observed_epias_client", warm_client)
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    outcomes = result.outcomes()
    assert outcomes["sign_in"] == "not exercised cached ticket"
    assert outcomes["settlement_injection"] == "not exercised no period"
    assert outcomes["plan"] == "not exercised no period"
    assert outcomes["realtime_generation"] == "matches"
    assert result.returncode == 0


def test_a_plan_without_a_link_or_a_month_without_a_settlement_plant_is_not_exercised(
    site: Site,
) -> None:
    OfficialScheduleMapping.objects.update(revoked_at=NOW)
    EpiasConnection.objects.update(settlement_plant_id=None)
    result = check_responses(
        site,
        "--plan-day",
        TODAY.isoformat(),
        "--settlement-month",
        SETTLEMENT_MONTH.strftime("%Y-%m"),
    )
    outcomes = result.outcomes()
    assert outcomes["plan"] == "not exercised no plan link"
    assert outcomes["settlement_injection"] == "not exercised no settlement plant"
    assert "dpp-first-version" not in site.market.paths()
    assert result.returncode == 0


def test_an_automatic_link_reads_the_plan_with_renumbered_units(site: Site) -> None:
    stored(site)
    site.market.unit_id, site.market.organization_id = 999, 32
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    [plan] = [body for path, body in site.market.requests if path == "dpp-first-version"]
    assert plan is not None
    assert (plan["organizationId"], plan["uevcbId"]) == (32, 999)
    assert result.outcomes()["plan"] == "matches"


def link_by_hand(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    verifier = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(site.market.handle)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: verifier)
    manual_mapping(site.system, site.plant)


def test_a_manual_link_reads_its_plan_by_organization_and_the_catalogue_by_plant(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    link_by_hand(site, monkeypatch)
    site.market.requests.clear()
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    outcomes = result.outcomes()
    assert (
        outcomes["plant_list"],
        outcomes["units_by_plant"],
        outcomes["units_by_org"],
        outcomes["plan"],
    ) == ("matches", "matches", "matches", "not compared")
    assert [outcomes[f"{call} (shape only)"] for call in ("organization_list", "unit_check")] == [
        "matches"
    ] * 2
    assert not {"plant_list (shape only)", "units_by_plant (shape only)"} & outcomes.keys()
    paths = site.market.paths()
    assert paths.count("power-plant-list-by-organization-id") == 1
    assert paths.count("uevcb-list-by-power-plant-id") == 1
    assert result.returncode == 1


def test_a_refused_catalogue_plant_lookup_skips_its_unit_lookup(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    link_by_hand(site, monkeypatch)
    site.market.requests.clear()
    site.market.overrides["power-plant-list-by-organization-id"] = lambda _: httpx.Response(404)
    outcomes = check_responses(site, "--plan-day", TODAY.isoformat()).outcomes()
    assert outcomes["plant_list"] == "refused 404"
    assert "units_by_plant" not in outcomes
    assert not {"plant_list (shape only)", "units_by_plant (shape only)"} & outcomes.keys()
    assert outcomes["unit_check (shape only)"] == "matches"
    assert site.market.paths().count("power-plant-list-by-organization-id") == 1


@pytest.mark.parametrize("refused", [False, True], ids=["matches", "refused"])
def test_a_manual_link_without_a_stored_plant_code_runs_catalogue_lookups_as_shape_only(
    site: Site, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    EpiasConnection.objects.filter(pk=site.connection.pk).update(enabled=False)
    link_by_hand(site, monkeypatch)
    EpiasConnection.objects.filter(pk=site.connection.pk).update(enabled=True)
    site.market.requests.clear()
    if refused:
        site.market.overrides["power-plant-list-by-organization-id"] = lambda _: httpx.Response(404)
    outcomes = check_responses(site, "--plan-day", TODAY.isoformat()).outcomes()
    assert (outcomes["units_by_org"], outcomes["plan"]) == ("matches", "not compared")
    if refused:
        assert outcomes["plant_list (shape only)"] == "refused 404"
        assert "units_by_plant (shape only)" not in outcomes
    else:
        assert (
            outcomes["plant_list (shape only)"],
            outcomes["units_by_plant (shape only)"],
        ) == ("matches", "matches")
    assert outcomes["organization_list (shape only)"] == "matches"
    assert outcomes["unit_check (shape only)"] == "matches"


def test_an_automatic_link_refused_at_plant_list_checks_unreached_calls_as_shape_only(
    site: Site,
) -> None:
    stored(site)
    site.market.overrides["power-plant-list-by-organization-id"] = lambda _: httpx.Response(404)
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    outcomes = result.outcomes()
    assert result.returncode == 1
    assert len(result.output.splitlines()) == len(outcomes)
    assert outcomes == {
        "sign_in": "matches",
        "realtime_directory": "matches",
        "settlement_directory": "matches",
        "realtime_generation": "not exercised no period",
        "settlement_injection": "not exercised no period",
        "plant_list": "refused 404",
        "units_by_org (shape only)": "matches",
        "organization_list (shape only)": "matches",
        "unit_check (shape only)": "matches",
    }
    assert Counter(site.market.paths()) == {
        "powerplant-list": 1,
        "injection-quantity-powerplant-list": 1,
        "power-plant-list-by-organization-id": 1,
        "uevcb-list": 1,
        "organization-list": 1,
        "uevcb-list-bulk": 1,
    }


def test_an_unsafe_plant_list_answer_reports_plant_list_once_without_units_lookup(
    site: Site,
) -> None:
    stored(site)
    site.market.overrides["power-plant-list-by-organization-id"] = lambda _: httpx.Response(
        200,
        json={"items": [{"id": PMS_ID, "eic": PLANT_EIC, "name": USERNAME}]},
    )
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    lines = result.lines()
    outcomes = result.outcomes()
    assert result.returncode == 1
    assert len(result.output.splitlines()) == len(outcomes)
    assert outcomes == {
        "sign_in": "matches",
        "realtime_directory": "matches",
        "settlement_directory": "matches",
        "realtime_generation": "not exercised no period",
        "settlement_injection": "not exercised no period",
        "plant_list": "failed unsafe_epias_response",
        "units_by_org (shape only)": "matches",
        "organization_list (shape only)": "matches",
        "unit_check (shape only)": "matches",
    }
    assert lines["plant_list"] == "failed unsafe_epias_response"
    assert Counter(site.market.paths()) == {
        "powerplant-list": 1,
        "injection-quantity-powerplant-list": 1,
        "power-plant-list-by-organization-id": 1,
        "uevcb-list": 1,
        "organization-list": 1,
        "uevcb-list-bulk": 1,
    }
    assert all(sentinel not in result.text() for sentinel in SENTINELS)


def test_an_automatic_link_whose_plant_lists_no_unit_is_reported_as_unmatched(
    site: Site,
) -> None:
    stored(site)
    site.market.overrides["uevcb-list-by-power-plant-id"] = lambda _: httpx.Response(
        200, json={"items": []}
    )
    outcomes = check_responses(site, "--plan-day", TODAY.isoformat()).outcomes()
    assert outcomes["plan"] == "failed epias_schedule_discovery_unmatched"


def test_an_automatic_link_failing_plan_identity_checks_unreached_calls_as_shape_only(
    site: Site,
) -> None:
    stored(site)
    site.market.overrides["uevcb-list-by-power-plant-id"] = lambda _: httpx.Response(
        200,
        json={"items": [{"id": 842, "eic": "40W000000000842X", "name": UNIT_NAME}]},
    )
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    outcomes = result.outcomes()
    assert result.returncode == 1
    assert len(result.output.splitlines()) == len(outcomes)
    assert outcomes == {
        "sign_in": "matches",
        "realtime_directory": "matches",
        "settlement_directory": "matches",
        "realtime_generation": "not exercised no period",
        "settlement_injection": "not exercised no period",
        "plant_list": "matches",
        "units_by_plant": "matches",
        "plan": "failed epias_schedule_identity_mismatch",
        "units_by_org (shape only)": "matches",
        "organization_list (shape only)": "matches",
        "unit_check (shape only)": "matches",
    }
    assert Counter(site.market.paths()) == {
        "powerplant-list": 1,
        "injection-quantity-powerplant-list": 1,
        "power-plant-list-by-organization-id": 1,
        "uevcb-list-by-power-plant-id": 1,
        "uevcb-list": 1,
        "organization-list": 1,
        "uevcb-list-bulk": 1,
    }


@pytest.mark.parametrize(
    ("refused_path", "direct_outcomes", "direct_paths"),
    [
        pytest.param(
            "power-plant-list-by-organization-id",
            {"plant_list": "refused 404"},
            {"power-plant-list-by-organization-id": 1},
            id="plant-list-refused",
        ),
        pytest.param(
            "uevcb-list-by-power-plant-id",
            {"plant_list": "matches", "units_by_plant": "refused 404"},
            {"power-plant-list-by-organization-id": 1, "uevcb-list-by-power-plant-id": 1},
            id="units-by-plant-refused",
        ),
    ],
)
def test_a_manual_link_failing_before_schedule_units_checks_unreached_calls_as_shape_only(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
    refused_path: str,
    direct_outcomes: dict[str, str],
    direct_paths: dict[str, int],
) -> None:
    link_by_hand(site, monkeypatch)
    site.market.requests.clear()
    site.market.overrides[refused_path] = lambda _: httpx.Response(404)
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    outcomes = result.outcomes()
    assert result.returncode == 1
    assert len(result.output.splitlines()) == len(outcomes)
    assert outcomes == {
        "sign_in": "matches",
        "realtime_directory": "matches",
        "settlement_directory": "matches",
        "realtime_generation": "not exercised no period",
        "settlement_injection": "not exercised no period",
        **direct_outcomes,
        "units_by_org (shape only)": "matches",
        "organization_list (shape only)": "matches",
        "unit_check (shape only)": "matches",
    }
    assert Counter(site.market.paths()) == {
        "powerplant-list": 1,
        "injection-quantity-powerplant-list": 1,
        **direct_paths,
        "uevcb-list": 1,
        "organization-list": 1,
        "uevcb-list-bulk": 1,
    }


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
def test_a_succeeding_plan_read_never_repeats_an_exercised_call(
    site: Site, monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    if manual:
        link_by_hand(site, monkeypatch)
        store_plan_day(
            OfficialScheduleMapping.objects.get(plant=site.plant, source="manual"), TODAY
        )
        site.market.requests.clear()
        expected_plan_outcomes = {
            "plant_list": "matches",
            "units_by_plant": "matches",
            "units_by_org": "matches",
            "plan": "matches",
            "organization_list (shape only)": "matches",
            "unit_check (shape only)": "matches",
        }
    else:
        stored(site)
        expected_plan_outcomes = {
            "plant_list": "matches",
            "units_by_plant": "matches",
            "organization_list": "matches",
            "unit_check": "matches",
            "plan": "matches",
            "units_by_org (shape only)": "matches",
        }
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    outcomes = result.outcomes()
    assert result.returncode == 0
    assert len(result.output.splitlines()) == len(outcomes)
    assert outcomes == {
        "sign_in": "matches",
        "realtime_directory": "matches",
        "settlement_directory": "matches",
        "realtime_generation": "not exercised no period",
        "settlement_injection": "not exercised no period",
        **expected_plan_outcomes,
    }
    assert Counter(site.market.paths()) == {
        "powerplant-list": 1,
        "injection-quantity-powerplant-list": 1,
        "power-plant-list-by-organization-id": 1,
        "uevcb-list-by-power-plant-id": 1,
        "uevcb-list": 1,
        "organization-list": 1,
        "uevcb-list-bulk": 1,
        "dpp-first-version": 1,
    }


def test_an_answer_without_its_item_list_is_a_changed_answer_with_no_rows(site: Site) -> None:
    site.market.overrides["realtime-generation"] = lambda _: httpx.Response(
        200, json={"content": []}
    )
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.lines()["realtime_generation"] == "changed invalid_epias_schema | rows 0"
    assert result.returncode == 1


def test_a_transport_failure_is_named_as_a_refusal(site: Site) -> None:
    stored(site)

    def timed_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(UNEXPECTED, request=request)

    site.market.overrides["realtime-generation"] = timed_out
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["realtime_generation"] == "refused timeout"
    assert all(sentinel not in result.text() for sentinel in SENTINELS)


def test_an_account_taken_between_the_wait_and_the_permit_stops_the_check(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored(site)
    monkeypatch.setattr(market_admission, "may_claim", lambda *_: False)
    result = check_responses(site, *ALL_PERIODS)
    assert (result.returncode, result.message) == (2, "market account busy")
    assert (result.output, site.market.requests) == ("", [])


def test_a_plant_without_a_current_configuration_is_read_without_the_power_bound(
    site: Site,
) -> None:
    Plant.objects.filter(pk=site.plant.pk).update(current_configuration=None)
    site.market.value = 46_000
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["realtime_generation"] == "not compared"


@pytest.mark.parametrize("command", ["check_market_responses", "check_settlement_corrections"])
def test_a_check_without_market_credentials_is_refused_before_any_request(
    site: Site, monkeypatch: pytest.MonkeyPatch, settings: LazySettings, command: str
) -> None:
    monkeypatch.setattr(market_checks, "observed_epias_client", PRODUCTION_CLIENT)
    settings.PYRACAST_EPIAS_USERNAME = ""
    result = run_command(
        command, "--username", site.system.admin.username, "--plant-id", str(site.plant.pk)
    )
    assert (result.returncode, result.message) == (2, "Market credentials are not configured.")


def test_each_json_type_of_a_known_key_is_counted(site: Site) -> None:
    def mixed(request: httpx.Request) -> httpx.Response:
        rows = site.market.meter_rows(request, settlement=False)
        odd_values: tuple[object, ...] = (None, True, [], {})
        for row, value in zip(rows, odd_values, strict=False):
            row["sun"] = value
        return page_of([*rows[:4], "row", *rows[5:]], request)

    site.market.overrides["realtime-generation"] = mixed
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    segments = result.lines()["realtime_generation"].split(" | ")
    assert segments[0].startswith("changed ")
    assert "sun: null 1, boolean 1, number 19, array 1, object 1" in segments
    assert segments[-1] == "unknown keys in 1 rows"


def test_a_rate_limit_on_a_later_page_pauses_the_account_and_stops_the_check(site: Site) -> None:
    stored(site)

    def limited(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["page"]["number"] == 2:
            return httpx.Response(429, headers={"Retry-After": "600"})
        return site.market.default(request)

    site.market.overrides["injection-quantity"] = limited
    result = check_responses(site, *ALL_PERIODS)
    assert result.outcomes()["settlement_injection"] == "refused 429"
    assert result.returncode == 2
    assert result.message == "market account busy"
    assert site.market.paths()[-1] == "injection-quantity"
    account = MarketAccount.objects.get(pk=1)
    assert account.provider_pause_until is not None
    assert account.provider_pause_until >= NOW + timedelta(seconds=600)
    assert account.lease_token is None


def test_work_becoming_due_makes_the_check_wait_then_give_up(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored(site)
    clock = Clock()
    monkeypatch.setattr(market_checks, "monotonic", clock.monotonic)
    monkeypatch.setattr(market_checks, "sleep", clock.sleep)
    site.market.after["realtime-generation"] = lambda: OfficialScheduleJob.objects.create(
        mapping=site.mapping, target_date=TODAY - timedelta(days=2), available_at=NOW
    )
    result = check_responses(site, *ALL_PERIODS)
    assert (result.returncode, result.message) == (2, "market account busy")
    assert site.market.paths()[-1] == "realtime-generation"
    assert clock.seconds >= 600
    assert clock.sleeps == 20


@pytest.mark.parametrize("change", ["reconnect", "revoked"])
def test_a_reconnect_or_revoked_administrator_cancels_the_check_without_another_request(
    site: Site, change: str
) -> None:
    stored(site)

    def interrupt() -> None:
        if change == "reconnect":
            EpiasConnection.objects.update(revision=F("revision") + 1)
        else:
            User.objects.filter(pk=site.system.admin.pk).update(is_superuser=False)

    site.market.after["realtime-generation"] = interrupt
    result = check_responses(site, *ALL_PERIODS)
    outcomes = result.outcomes()
    assert outcomes["realtime_generation"] == "cancelled"
    assert outcomes["settlement_injection"] == "cancelled"
    assert outcomes["plan"] == "cancelled"
    assert site.market.paths()[-1] == "realtime-generation"
    assert result.returncode == 1


def test_the_check_reveals_no_provider_or_customer_data(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    stored(site)

    def private_rows(request: httpx.Request) -> httpx.Response:
        rows = [
            {**row, PRIVATE_KEY: UNIT_NAME}
            for row in site.market.meter_rows(request, settlement=False)
        ]
        return page_of(rows, request)

    def unexpected(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(UNEXPECTED)

    site.market.overrides["realtime-generation"] = private_rows
    site.market.overrides["injection-quantity-powerplant-list"] = lambda _: httpx.Response(
        200, json={"items": [{"id": SETTLEMENT_ID, "name": PASSWORD, "shortName": "x"}]}
    )
    site.market.overrides["uevcb-list"] = unexpected
    with caplog.at_level("DEBUG"):
        result = check_responses(site, *ALL_PERIODS)
    outcomes = result.outcomes()
    assert outcomes["settlement_directory"] == "failed unsafe_epias_response"
    assert outcomes["units_by_org (shape only)"] == "failed unexpected"
    assert result.lines()["realtime_generation"].endswith("unknown keys in 24 rows")
    for sentinel in SENTINELS:
        assert sentinel not in result.text()
        assert sentinel not in caplog.text
    assert result.returncode == 1


def test_a_refused_check_stops_before_any_request(site: Site) -> None:
    for arguments, username in (
        (("--plant-id", str(site.plant.pk)), site.system.member.username),
        (("--plant-id", "987654"), site.system.admin.username),
    ):
        result = run_command(
            "check_market_responses", "--username", username, *arguments, *ALL_PERIODS
        )
        assert result.returncode == 2
        assert all(sentinel not in result.text() for sentinel in SENTINELS)
    EpiasConnection.objects.update(enabled=False)
    assert check_responses(site, *ALL_PERIODS).returncode == 2
    EpiasConnection.objects.update(enabled=True)
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": "collect_epias",
            "work_id": 1,
            "lease_token": uuid4(),
            "lease_expires_at": NOW + timedelta(minutes=10),
        },
    )
    result = check_responses(site, *ALL_PERIODS)
    assert (result.returncode, result.message) == (2, "market account busy")
    assert site.market.requests == []
    assert result.output == ""


def test_a_baseline_stored_before_a_given_day_reveals_a_reread_already_stored_rescaled(
    site: Site,
) -> None:
    last = month_days(SETTLEMENT_MONTH)[-1]
    before = meter_job(site.connection, "settlement_injection", SETTLEMENT_MONTH, last)
    store_read(before, 1, NOW - timedelta(days=2), lambda _: [VALUE] * 24)
    EpiasCollectionJob.objects.filter(pk=before.pk).update(scheduled_for=NOW - timedelta(days=2))
    nightly = meter_job(site.connection, "settlement_injection", SETTLEMENT_MONTH, last)
    store_read(nightly, 1, NOW - timedelta(hours=1), lambda _: ["0.007125"] * 24)
    site.market.value = 0.007125
    month = ("--settlement-month", SETTLEMENT_MONTH.strftime("%Y-%m"))
    assert check_responses(site, *month).outcomes()["settlement_injection"] == "matches"
    result = check_responses(site, *month, "--stored-before", TODAY.isoformat())
    assert result.outcomes()["settlement_injection"] == "rescaled"
    assert result.returncode == 1


@pytest.mark.parametrize(
    ("same_meter", "outcome"),
    [pytest.param(True, "matches", id="same-meter"), pytest.param(False, "not compared", id="new")],
)
def test_only_readings_of_the_current_meter_period_are_compared(
    site: Site, same_meter: bool, outcome: str
) -> None:
    stored(site)
    first = site.connection.revision
    if not same_meter:
        site.connection.settlement_plant_id = SETTLEMENT_ID + 1
    site.connection.revision = first + 1
    site.connection.save(update_fields=("revision", "settlement_plant_id"))
    seed_revision(
        connection=site.connection,
        revision=first + 1,
        meter_period_start=first if same_meter else first + 1,
        code_run_start=first,
        provider_plant_id=PROVIDER_ID,
        eic=PLANT_EIC,
        connected_at=NOW,
    )
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["realtime_generation"] == outcome


def test_stored_hours_follow_the_collection_reading_rules_and_reveal_nothing(site: Site) -> None:
    def unusable(rows: list[dict[str, object]]) -> list[dict[str, object]]:
        half_hour = timedelta(minutes=30)
        rows[0] = {**rows[0], "reported": False, "total_mwh": "90"}
        rows[1] = {**rows[1], "period_start": "Kirazli unreadable"}
        rows[2] = {**rows[2], "period_start": (day_hours(REALTIME_DAY)[2] + half_hour).isoformat()}
        rows[3] = {**rows[3], "period_end": (day_hours(REALTIME_DAY)[3] + half_hour).isoformat()}
        return rows

    job = meter_job(site.connection, "realtime_generation", REALTIME_DAY)
    store_read(job, 1, NOW - timedelta(hours=1), lambda _: [VALUE] * 24, unusable)
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.lines()["realtime_generation"].startswith(
        "matches | rows 24 | hours compared 20, differing 0"
    )
    assert all(sentinel not in result.text() for sentinel in SENTINELS)


def test_a_rate_limited_plan_is_reported_before_the_paused_account_stops_the_check(
    site: Site,
) -> None:
    stored(site)
    site.market.overrides["dpp-first-version"] = lambda _: httpx.Response(
        429, headers={"Retry-After": "600"}
    )
    result = check_responses(site, "--plan-day", TODAY.isoformat())
    assert result.outcomes()["plan"] == "refused 429"
    assert (result.returncode, result.message) == (2, "market account busy")
    assert site.market.paths()[-1] == "dpp-first-version"


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        pytest.param(lambda: httpx.Response(500), "refused 500", id="refused"),
        pytest.param(lambda: httpx.Response(401), "refused 401", id="credentials-rejected"),
    ],
)
def test_a_failed_sign_in_is_named_once_and_no_call_is_counted(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[], httpx.Response],
    outcome: str,
) -> None:
    pauses_pass(monkeypatch)
    stored(site)
    site.market.sign_in = answer
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert [line for line in result.output.splitlines() if line.startswith("sign_in")] == [
        f"sign_in: {outcome}"
    ]
    outcomes = result.outcomes()
    for call in ("realtime_directory", "settlement_directory", "realtime_generation"):
        assert outcomes[call] == "not exercised sign-in failed"
    assert site.market.requests == []
    assert result.returncode == 1


def test_another_page_in_place_of_the_ticket_ends_the_check(site: Site) -> None:
    stored(site)
    site.market.sign_in = lambda: httpx.Response(201, text="not a ticket")
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    assert result.outcomes()["sign_in"] == "failed invalid_epias_ticket"
    assert (result.returncode, result.message) == (2, "market account busy")
    assert site.market.requests == []


def test_a_check_cancelled_before_its_first_request_names_no_sign_in(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored(site)
    sign_ins: list[httpx.Response] = []

    def sign_in() -> httpx.Response:
        sign_ins.append(httpx.Response(201, text=TICKET))
        return sign_ins[-1]

    site.market.sign_in = sign_in
    permit = market_admission.manual_request

    @contextmanager
    def revoked_inside_the_permit(
        actor_id: int, *, current: Callable[[], bool] | None = None
    ) -> Iterator[None]:
        with permit(actor_id, current=current):
            User.objects.filter(pk=actor_id).update(is_superuser=False)
            yield

    monkeypatch.setattr(market_checks, "manual_request", revoked_inside_the_permit)
    result = check_responses(site, "--realtime-day", REALTIME_DAY.isoformat())
    outcomes = result.outcomes()
    assert "sign_in" not in outcomes
    assert outcomes["realtime_directory"] == "cancelled"
    assert (sign_ins, site.market.requests) == ([], [])
    assert result.returncode == 1


def month_end(first: date) -> date:
    return month_days(first)[-1]


def months_before(count: int) -> date:
    first = TODAY.replace(day=1)
    for _ in range(count):
        first = (first - timedelta(days=1)).replace(day=1)
    return first


def read_at(first: date, days_after: int) -> datetime:
    return datetime.combine(month_end(first) + timedelta(days=days_after), time(12), TIMEZONE)


def settlement_month(site: Site, first: date) -> EpiasCollectionJob:
    return meter_job(site.connection, "settlement_injection", first, month_end(first))


def uniform(_: date) -> list[str | None]:
    return [VALUE] * 24


def stored_settlement_history(site: Site, *, months: int = 6) -> None:
    october = settlement_month(site, months_before(1))
    store_read(october, 1, read_at(months_before(1), 3), lambda day: [None] + [VALUE] * 23)
    store_read(october, 2, read_at(months_before(1), 8), uniform)
    september = settlement_month(site, months_before(2))
    changed_day = months_before(2) + timedelta(days=9)
    store_read(september, 1, read_at(months_before(2), 5), uniform)
    store_read(september, 2, read_at(months_before(2), 25), uniform)

    def corrected(day: date) -> list[str | None]:
        values = uniform(day)
        if day == changed_day:
            values[10:12] = ["9.5", "9.5"]
        return values

    store_read(september, 3, read_at(months_before(2), 40), corrected)
    august = settlement_month(site, months_before(3))
    store_read(august, 1, read_at(months_before(3), 5), lambda _: ["7.1"] * 24)
    store_read(
        august,
        2,
        read_at(months_before(3), 30),
        lambda _: ["7.10"] * 24,
        lambda rows: [{**row, "sun_mwh": "1.0"} for row in reversed(rows)],
    )
    for count in range(4, months + 1):
        first = months_before(count)
        store_read(settlement_month(site, first), 1, read_at(first, 10), uniform)


def corrections(site: Site, username: str | None = None) -> Run:
    return run_command(
        "check_settlement_corrections",
        "--username",
        username or site.system.admin.username,
        "--plant-id",
        str(site.plant.pk),
    )


def changed_hours(first: date) -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        rows = site_rows(request)
        if requested_days(request)[0] == first:
            for row in rows[30:33]:
                row["total"] = 9.5
        return page_of(rows, request)

    return answer


def site_rows(request: httpx.Request) -> list[dict[str, object]]:
    return Market().meter_rows(request, settlement=True)


def test_corrections_are_measured_from_stored_reads_and_three_old_months(site: Site) -> None:
    stored_settlement_history(site)
    site.market.overrides["injection-quantity"] = changed_hours(months_before(4))
    jobs, snapshots = EpiasCollectionJob.objects.count(), EpiasSnapshot.objects.count()
    result = corrections(site)
    lines = result.lines()
    month = {count: months_before(count).strftime("%Y-%m") for count in range(1, 7)}
    assert lines[f"stored {month[1]}"] == (
        "reads 2, incomplete 1 | hours compared 0, changed 0, never covered 0"
    )
    assert lines[f"stored {month[2]}"] == (
        "reads 3, incomplete 0 | hours compared 720, changed 2, never covered 0 | "
        "changes between day 25 and day 40: 2"
    )
    assert lines[f"stored {month[3]}"] == (
        "reads 2, incomplete 0 | hours compared 744, changed 0, never covered 0"
    )
    for count in (4, 5, 6):
        hours = 24 * len(month_days(months_before(count)))
        assert lines[f"stored {month[count]}"] == (
            "reads 1, incomplete 0 | hours compared 0, changed 0, never covered 0"
        )
        age = (TODAY - month_end(months_before(count))).days
        changes = f" | changes between day 10 and day {age}: 3" if count == 4 else ""
        assert lines[f"re-read {month[count]}"] == (
            f"hours compared {hours}, changed {3 if count == 4 else 0}, missing 0 | "
            f"newest stored read day 10, today day {age}{changes}"
        )
    assert site.market.paths() == ["injection-quantity"] * 24
    assert len(lines) == 9
    assert result.returncode == 0
    assert (EpiasCollectionJob.objects.count(), EpiasSnapshot.objects.count()) == (
        jobs,
        snapshots,
    )
    assert all(sentinel not in result.text() for sentinel in SENTINELS)


def test_a_month_without_a_stored_read_or_with_a_refused_reread_is_reported_apart(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses_pass(monkeypatch)
    stored_settlement_history(site, months=5)

    def refused_june(request: httpx.Request) -> httpx.Response:
        if requested_days(request)[0] == months_before(5):
            return httpx.Response(500)
        return site.market.default(request)

    site.market.overrides["injection-quantity"] = refused_june
    result = corrections(site)
    lines = result.lines()
    assert lines[f"re-read {months_before(6).strftime('%Y-%m')}"] == "no baseline"
    assert lines[f"re-read {months_before(5).strftime('%Y-%m')}"] == "refused 500"
    assert result.returncode == 1


def with_hour(index: int, value: str | None) -> Callable[[date], list[str | None]]:
    def values(day: date) -> list[str | None]:
        hours = uniform(day)
        if day.day == 1:
            hours[index] = value
        return hours

    return values


def test_every_later_correction_of_an_hour_is_bounded_by_its_own_reads(site: Site) -> None:
    september = months_before(2)
    job = settlement_month(site, september)
    for attempt, (day, value) in enumerate(
        [(10, VALUE), (25, "8"), (40, None), (70, "9"), (80, "8")], start=1
    ):
        store_read(job, attempt, read_at(september, day), with_hour(5, value))
    lines = corrections(site).lines()
    assert lines[f"stored {september:%Y-%m}"] == (
        f"reads 5, incomplete 1 | hours compared {24 * 30}, changed 1, never covered 0 | "
        "changes between day 10 and day 25: 1 | "
        "changes between day 25 and day 70: 1 | "
        "changes between day 70 and day 80: 1"
    )


def test_changes_of_one_hour_between_the_same_days_are_counted_as_changes(site: Site) -> None:
    september = months_before(2)
    job = settlement_month(site, september)
    for attempt, value in enumerate([VALUE, "8", "9"], start=1):
        collected = read_at(september, 10) + timedelta(hours=attempt)
        store_read(job, attempt, collected, with_hour(5, value))
    assert corrections(site).lines()[f"stored {september:%Y-%m}"] == (
        f"reads 3, incomplete 0 | hours compared {24 * 30}, changed 1, never covered 0 | "
        "changes between day 10 and day 10: 2"
    )


def test_a_reread_change_is_bounded_by_the_last_read_that_carried_the_hour(site: Site) -> None:
    july = months_before(4)
    job = settlement_month(site, july)
    store_read(job, 1, read_at(july, 10), uniform)
    store_read(job, 2, read_at(july, 70), with_hour(5, None))

    def changed(request: httpx.Request) -> httpx.Response:
        rows = site_rows(request)
        if requested_days(request)[0] == july:
            rows[5]["total"] = 9.5
        return page_of(rows, request)

    site.market.overrides["injection-quantity"] = changed
    age = (TODAY - month_end(july)).days
    assert corrections(site).lines()[f"re-read {july:%Y-%m}"] == (
        f"hours compared {24 * 31}, changed 1, missing 0 | "
        f"newest stored read day 70, today day {age} | "
        f"changes between day 10 and day {age}: 1"
    )


def test_a_month_without_stored_hours_is_not_reread_and_leaves_the_measurement_incomplete(
    site: Site,
) -> None:
    stored_settlement_history(site, months=5)
    may = months_before(6)
    store_read(settlement_month(site, may), 1, read_at(may, 10), uniform, lambda _: [])
    result = corrections(site)
    assert result.lines()[f"re-read {may:%Y-%m}"] == "no baseline"
    assert may not in {
        datetime.fromisoformat(str(body["startDate"])).date()
        for _, body in site.market.requests
        if body is not None
    }
    assert result.returncode == 1


def test_an_implausible_reread_is_a_changed_answer_not_a_correction(site: Site) -> None:
    stored_settlement_history(site)

    def implausible(request: httpx.Request) -> httpx.Response:
        rows = site_rows(request)
        rows[5]["total"] = 46_000
        return page_of(rows, request)

    site.market.overrides["injection-quantity"] = implausible
    result = corrections(site)
    assert result.lines()[f"re-read {months_before(4):%Y-%m}"] == (
        "changed epias_energy_implausible"
    )
    assert result.returncode == 1


def test_corrections_refuse_before_any_request(site: Site) -> None:
    assert corrections(site, site.system.member.username).returncode == 2
    EpiasConnection.objects.update(settlement_plant_id=None)
    assert corrections(site).returncode == 2
    EpiasConnection.objects.update(settlement_plant_id=SETTLEMENT_ID)
    stored_settlement_history(site)
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"provider_pause_until": NOW + timedelta(minutes=10)}
    )
    result = corrections(site)
    assert (result.returncode, result.message) == (2, "market account busy")
    assert site.market.requests == []


def test_corrections_distinguish_a_paused_meter_from_a_missing_id(site: Site) -> None:
    from pyracast.metering.models import EpiasConnectionRevision, EpiasMeterEvidence

    revision = EpiasConnectionRevision.objects.get(connection=site.connection)
    EpiasMeterEvidence.objects.create(
        connection=site.connection,
        connection_revision=revision,
        entry_kind="update",
        source="scheduled_settlement",
        outcome="absent",
        settlement_plant_id=SETTLEMENT_ID,
        observed_at=NOW,
        effective_at=NOW,
        known_at=NOW,
    )
    result = corrections(site)
    assert (result.returncode, result.message) == (
        2,
        f"Plant {site.plant.pk} settlement collection is paused.",
    )
    assert site.market.requests == []


def test_read_plan_reports_withheld_and_ignores_withheld_or_superseded_stored_snapshots(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored(site)

    def split(observer: market_checks.AnswerRecorder) -> EpiasClient:
        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(site.market.handle)),
            username=USERNAME,
            password=PASSWORD,
            observer=observer,
            page_size=12,
        )

    with monkeypatch.context() as patch:
        patch.setattr(market_checks, "observed_epias_client", split)
        result = check_responses(site, *ALL_PERIODS)
        assert result.outcomes()["plan"] == "withheld"
        assert result.returncode == 1
        line = result.lines()["plan"]
        assert "rows 24" in line
        assert "gunes: number 24" in line
        assert "hours compared" not in line
    from pyracast.metering.models import OfficialEdition, OfficialRequest

    assert not site.mapping.receipts.filter(outcome="withheld").exists()
    assert not OfficialEdition.objects.exists()
    assert not OfficialRequest.objects.exists()
    with httpx.Client(transport=httpx.MockTransport(site.market.handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD, page_size=12)
        receipt = official_schedules.collect_official_schedule(
            site.mapping.pk, TODAY, client=client
        )
        assert receipt is not None
        assert receipt.outcome == "withheld"
    assert market_checks.stored_plan_hours(site.mapping.pk, TODAY, None) == {}
    assert check_responses(site, *ALL_PERIODS).outcomes()["plan"] == "not compared"
