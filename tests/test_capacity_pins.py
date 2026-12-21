import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from django.conf import LazySettings
from django.urls import reverse
from django.utils import timezone

from pyracast.forecast_method.contract import DatedFacts, MethodInput
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.metering.models import EpiasCollectionJob
from pyracast.method_forecasts.models import (
    RequestStatus,
    RetrospectiveRequest,
    UnitOutcome,
    UnitStatus,
)
from pyracast.method_forecasts.retrospective import (
    computable_period,
    read_selection,
    selection_preview,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.plants.capacity import covering, current_capacity
from pyracast.plants.models import MethodIssue
from tests.support import series_reads
from tests.support.api import verified_admin
from tests.support.method_issues import (
    capacity_of,
    fake_version,
    recorded_access,
    weather_transport,
)
from tests.support.plant_capacity import (
    FIRST,
    FUTURE,
    HISTORY,
    MORNING,
    SECOND,
    STEP,
    TODAY,
    CapacitySite,
    deliver,
    exported_inputs,
    make_capacity_site,
    period,
    record_facts,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)
from tests.support.retrospective import held_run
from tests.support.series_reads import SeriesReads

pytestmark = pytest.mark.django_db(transaction=True)


def test_each_issued_day_uses_the_capacity_list_held_at_the_slot(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    later = period(TODAY + timedelta(days=1), 105, 140)
    site = make_capacity_site(monkeypatch, [FIRST, SECOND, later])
    save_started = MORNING - timedelta(seconds=1)
    recorded = MORNING + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: save_started)
    record_facts(
        site.system,
        site.plant,
        [FIRST, SECOND, period(TODAY + timedelta(days=1), 110, 150)],
        revision=2,
        recorded_at=recorded,
    )
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: recorded)
    saved = deliver(site, MORNING)
    assert [(row.target_date, row.status) for row in saved] == [
        (TODAY + timedelta(days=offset), "issued") for offset in range(3)
    ]
    for row, expected in zip(saved, (SECOND, later, later), strict=True):
        assert row.payloads is not None
        for payload in row.payloads.values():
            assert payload["configuration"]["export_limit_mw"] == payload["limit_mw"]
            assert payload["limit_mw"] == expected["export_limit_mw"]
            assert payload["configuration"]["dc_capacity_mw"] == expected["dc_capacity_mw"]
    assert [row.capacity.revision for row in saved] == [1, 1, 1]


def issued_answers(site: CapacitySite, closest: MethodIssue, automatic: MethodIssue) -> list[bytes]:
    day = closest.target_date.isoformat()
    tomorrow = (TODAY + timedelta(days=1)).isoformat()
    queries = [
        ("forecast", {"date": tomorrow, "resolution_minutes": "15"}),
        ("forecast", {"date": tomorrow, "resolution_minutes": "60"}),
        ("days", {}),
        ("performance", {"start_date": day, "end_date": day}),
        ("forecast", {"date": day, "selection_mode": "best"}),
    ]
    answers = []
    for endpoint, query in queries:
        response = site.client.get(f"{site.plant_url}{endpoint}/", query)
        assert response.status_code == 200, response.content
        answers.append(response.content)
    comparison = json.loads(answers[3])
    [compared] = comparison["days"]
    assert comparison["compared_days"] == 1
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == automatic.slot_at
    assert sum(
        h["actual_energy_mwh"] for h in compared["hours"] if h["actual_energy_mwh"] is not None
    ) == pytest.approx(22)
    assert sum(
        h["forecast_energy_mwh"] for h in compared["hours"] if h["forecast_energy_mwh"] is not None
    ) == pytest.approx(44)
    selected = json.loads(answers[4])
    assert selected["selection"]["forecast_id"] == closest.pk
    assert selected["selection"]["rule"] == "closest_to_production"
    assert selected["result"]["daylight"]["energy_mwh"] == pytest.approx(22)
    saved = next(row for row in json.loads(answers[2])["forecast"] if row["date"] == day)
    assert datetime.fromisoformat(saved["issue"]["slot_at"]) == automatic.slot_at
    assert saved["total_mwh"] == pytest.approx(44)
    assert next(row for row in json.loads(answers[2])["production"] if row["date"] == day)["rows"]
    assert saved["rows"]
    return answers


def test_capacity_correction_preserves_issued_figures_and_recorded_input_digests(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = capacity_site
    monkeypatch.setattr(series_reads, "TODAY", TODAY)
    read = SeriesReads(site.system, site.plant, site.facts, site.client)
    read.meter(-1, energy_mwh=0, by_hour={12: 22})
    previous = MORNING - timedelta(days=2)
    automatic = read.issue(-1, issued_at=previous, power_mw=4)
    read.issue(-1, issued_at=previous + timedelta(hours=1), power_mw=12)
    closest = read.issue(-1, issued_at=previous - timedelta(days=1), power_mw=2)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    issued = deliver(site, MORNING)
    assert len(issued) == 3
    before = issued_answers(site, closest, automatic)
    inputs_before = exported_inputs(site, MORNING)
    response = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert response.status_code == 200, response.content
    after = issued_answers(site, closest, automatic)
    assert after[2:] == before[2:]
    for before_raw, after_raw in zip(before[:2], after[:2], strict=True):
        before_body = json.loads(before_raw)
        after_body = json.loads(after_raw)
        before_update = before_body.pop("forecast_update")
        after_update = after_body.pop("forecast_update")
        assert before_update == {
            "state": "none",
            "updated_at": None,
            "as_issued_available": False,
            "showing_as_issued": False,
        }
        assert after_update == {
            "state": "updating",
            "updated_at": None,
            "as_issued_available": False,
            "showing_as_issued": False,
        }
        assert after_body == before_body
    assert exported_inputs(site, MORNING) == inputs_before


def limits_on(facts: tuple[DatedFacts, ...], day: date) -> tuple[float, float]:
    fact = covering(facts, day)
    return fact.dc_mw, fact.export_limit_mw


def worked_days(inputs: MethodInput) -> set[date]:
    return {run.day for run in (*inputs.history, *inputs.runs)} | set(inputs.target_days)


def held_weather_on(day: date) -> date:
    start = datetime.combine(day, datetime.min.time(), UTC)
    held_run(start, fetched_at=start + timedelta(days=4), fixed=True)
    return day


def history_days(calls: list[MethodInput]) -> set[date]:
    return {run.day for inputs in calls for run in inputs.history}


def test_a_dated_station_count_changes_no_input_of_an_issued_or_a_later_morning(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = capacity_site
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    counted_day = TODAY - timedelta(days=30)
    held = {
        held_weather_on(counted_day - timedelta(days=10)),
        held_weather_on(counted_day + timedelta(days=10)),
    }
    assert all(row.status == "issued" for row in deliver(site, MORNING))
    assert held <= history_days(calls)
    issued = calls[-1].plant.facts_by_date
    inputs_before = exported_inputs(site, MORNING)
    counted = SECOND | {"first_day": counted_day.isoformat()}
    response = site.save("add", **(counted | {"inverter_station_count": 28}))
    assert response.status_code == 200, response.content
    assert exported_inputs(site, MORNING) == inputs_before
    next_slot = MORNING + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: next_slot)
    calls.clear()
    later_issues = deliver(site, next_slot)
    assert all(row.status == "issued" for row in later_issues)
    assert {row.capacity_id for row in later_issues} == {current_capacity(site.plant.pk).pk}
    assert held <= history_days(calls)
    for inputs in calls:
        later = inputs.plant.facts_by_date
        first, last = issued[0].first_day, max(worked_days(inputs))
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            assert limits_on(later, day) == limits_on(issued, day)


def test_a_dated_station_count_adds_no_dated_fact_and_the_issue_digests_the_one_it_read(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    first_day = TODAY - timedelta(days=100)
    site = make_capacity_site(monkeypatch, [period(first_day, 99.85, 130.48)])
    monkeypatch.setattr(timezone, "now", lambda: MORNING - timedelta(minutes=1))
    counted = period(TODAY - timedelta(days=30), 99.85, 130.48, stations=28)
    response = site.save("add", **counted)
    assert response.status_code == 200, response.content
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    weather_transport(monkeypatch)

    issues = deliver(site, MORNING)

    assert {inputs.plant.facts_by_date for inputs in calls} == {
        (DatedFacts(first_day, 130.48, 99.85),)
    }
    fact = {"first_day": first_day.isoformat(), "dc_mw": 130.48, "export_limit_mw": 99.85}
    text = json.dumps([fact], sort_keys=True, separators=(",", ":"))
    assert {row.inputs["facts_sha256"] for row in issues} == {
        hashlib.sha256(text.encode()).hexdigest()
    }
    exported_inputs(site, MORNING)


def test_earlier_capacity_unlocks_already_held_history(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = make_capacity_site(monkeypatch, [SECOND])
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    requests = weather_transport(monkeypatch)
    early_hour = datetime.combine(HISTORY, datetime.min.time(), UTC)
    late_hour = datetime.combine(STEP, datetime.min.time(), UTC)
    held_run(early_hour, fetched_at=early_hour + timedelta(days=4), fixed=True)
    held_run(late_hour, fetched_at=late_hour + timedelta(days=4), fixed=True)
    window = computable_period(site.plant, MORNING)
    assert window is not None
    assert window.first == date(2026, 5, 7)
    assert all(row.status == "issued" for row in deliver(site, MORNING))

    def history_from(inputs: list[MethodInput]) -> date:
        return min(run.day for call in inputs for run in call.history)

    assert history_from(calls) == STEP
    count = EpiasCollectionJob.objects.count()
    requests.clear()
    response = site.save("add", **period(HISTORY, 93.01, 121.08))
    assert response.status_code == 200, response.content
    assert not requests
    assert EpiasCollectionJob.objects.count() == count
    next_slot = MORNING + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: next_slot)
    calls.clear()
    assert all(row.status == "issued" for row in deliver(site, next_slot))
    assert history_from(calls) == HISTORY


def test_retrospective_form_refuses_a_capacity_list_edited_since_it_opened(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    operator, _ = verified_admin()
    url = reverse("admin:workspace_retrospective", args=(site.system.region.pk,))
    page = operator.get(url)
    assert page.status_code == 200, page.content
    assert b'name="expected_capacity"' in page.content
    expected = page.context["form"]["expected_capacity"].value()
    day = date(2026, 11, 24).isoformat()
    saved = site.save("add", **FUTURE)
    assert saved.status_code == 200, saved.content
    response = operator.post(
        url,
        {
            "expected_facts": site.facts.pk,
            "expected_capacity": expected,
            "first_day": day,
            "last_day": day,
        },
    )
    assert response.status_code == 409, response.content
    assert not RetrospectiveRequest.objects.filter(plant=site.plant).exists()


def test_retrospective_preview_counts_refusals_for_the_selected_capacity(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    day = date(2026, 11, 24)
    capacity = capacity_of(site.plant)
    request = start_retrospective(
        site.system.admin,
        site.system.region.pk,
        day,
        day,
        ("08:40",),
        expected_facts=site.facts.pk,
        expected_capacity=capacity.pk,
        now=MORNING,
    )
    request.units.update(
        status=UnitStatus.DONE,
        outcome=UnitOutcome.NOT_COMPUTED,
        reason="method_error",
        finished_at=MORNING,
    )
    request.status = RequestStatus.FINISHED
    request.finished_at = MORNING
    request.save(update_fields=("status", "finished_at"))
    before = read_selection(site.plant, MORNING)
    assert before is not None
    assert selection_preview(before, day, day).refused_before == 1
    saved = site.save("add", **FUTURE)
    assert saved.status_code == 200, saved.content
    after = read_selection(site.plant, MORNING)
    assert after is not None
    assert after.facts.pk == before.facts.pk
    assert after.capacity.revision == before.capacity.revision + 1
    preview = selection_preview(after, day, day)
    assert (preview.to_calculate, preview.saved, preview.refused_before) == (1, 0, 0)


def test_retrospective_uses_its_original_capacity_after_a_correction(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = capacity_site
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    day = date(2026, 11, 24)
    previous = datetime(2026, 11, 22, tzinfo=UTC)
    for offset in range(3):
        held_run(previous + timedelta(days=offset), fetched_at=MORNING)
    capacity = capacity_of(site.plant)
    request = start_retrospective(
        site.system.admin,
        site.system.region.pk,
        day,
        day,
        ("08:40",),
        expected_facts=site.facts.pk,
        expected_capacity=capacity.pk,
        now=MORNING,
    )
    saved = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert saved.status_code == 200, saved.content
    CollectionJob.objects.filter(binding=site.system.binding).update(
        status=CollectionJobStatus.SUCCEEDED
    )
    delivery = MORNING.replace(hour=12, minute=0)
    monkeypatch.setattr(timezone, "now", lambda: delivery)
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == (UnitOutcome.COMPUTED, "")
    issued = MethodIssue.objects.get(plant=site.plant, target_date=day)
    assert issued.capacity_id == request.capacity_id == capacity.pk
    assert calls[0].plant.facts_by_date[-1].dc_mw == 130.48
